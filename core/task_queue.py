"""Очередь задач с приоритетами, воркерами, отменой, прогрессом и автовосстановлением."""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
from pathlib import Path
from typing import Protocol

from config import Settings, Tariff
from core.cancel import TaskCancelled
from core.pipeline import Pipeline, TaskRuntime
from core.progress import Progress
from core.utils import UserFacingError, esc, fmt_time, human_size, plural
from database import Database, now

log = logging.getLogger(__name__)


class Notifier(Protocol):
    async def send_status(self, chat_id: int, text: str, task_id: int | None = None, final: bool = False) -> int: ...
    async def edit_status(self, chat_id: int, message_id: int, text: str, task_id: int | None = None,
                          final: bool = False) -> bool: ...
    async def send_video(self, chat_id: int, path: Path, thumb: Path | None, caption: str, duration: float) -> None: ...
    async def notify_admins(self, text: str) -> None: ...
    async def delete_message(self, chat_id: int, message_id: int) -> None: ...


class LimitError(UserFacingError):
    pass


class TaskManager:
    def __init__(self, settings: Settings, db: Database, pipeline: Pipeline, notifier: Notifier) -> None:
        self.s = settings
        self.db = db
        self.pipeline = pipeline
        self.notifier = notifier
        self._queue: asyncio.PriorityQueue[tuple[int, int, int]] = asyncio.PriorityQueue()
        self._queued: dict[int, tuple[int, int]] = {}      # task_id -> (−priority, seq)
        self.running: dict[int, TaskRuntime] = {}
        self._workers: list[asyncio.Task] = []
        self._supervisor: asyncio.Task | None = None
        self._seq = itertools.count()
        self._stopping = False
        self.started_at = time.time()
        self.requeue_delay = 5.0

    # ---------- жизненный цикл ----------
    async def start(self) -> None:
        self._stopping = False
        await self.recover()
        for n in range(self.s.max_parallel_tasks):
            self._workers.append(asyncio.create_task(self._worker(n), name=f"worker-{n}"))
        self._supervisor = asyncio.create_task(self._supervise(), name="queue-supervisor")
        log.info("Очередь запущена: %d воркер(ов)", len(self._workers))

    async def stop(self) -> None:
        self._stopping = True
        for rt in list(self.running.values()):
            rt.token.cancel("shutdown")
        # даём задачам корректно сохранить состояние «в очереди»
        for _ in range(50):
            if not self.running:
                break
            await asyncio.sleep(0.1)
        tasks = self._workers + ([self._supervisor] if self._supervisor else [])
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._supervisor = None

    async def _supervise(self) -> None:
        """Перезапускает упавшие воркеры (автовосстановление)."""
        while not self._stopping:
            await asyncio.sleep(5)
            for i, w in enumerate(self._workers):
                if w.done() and not self._stopping:
                    exc = None if w.cancelled() else w.exception()
                    log.error("Воркер %d остановился (%r) — перезапуск", i, exc)
                    self._workers[i] = asyncio.create_task(self._worker(i), name=f"worker-{i}")

    async def recover(self) -> None:
        """После перезапуска бота возвращает незавершённые задачи в очередь."""
        for t in await self.db.unfinished_tasks():
            if t["id"] in self._queued or t["id"] in self.running:
                continue
            if t["attempts"] >= self.s.task_max_attempts:
                await self.db.update_task(t["id"], status="failed", error="Превышено число попыток",
                                          finished_at=now())
                await self.notifier.send_status(
                    t["chat_id"], f"❌ Задача #{t['id']} не выполнена после {t['attempts']} попыток. "
                    "Лимит за неё не списан.", final=True)
                continue
            await self.db.update_task(t["id"], status="queued")
            self._enqueue(t["id"], t["priority"])
            text = (f"♻️ Бот был перезапущен — задача #{t['id']} «{esc(t['title'])}» автоматически "
                    f"возвращена в очередь (позиция {self.position(t['id'])}).")
            mid = await self.notifier.send_status(t["chat_id"], text, task_id=t["id"])
            if mid:
                await self.db.update_task(t["id"], message_id=mid)
        if self._queued:
            log.info("Восстановлено задач: %d", len(self._queued))

    # ---------- очередь ----------
    def _enqueue(self, task_id: int, priority: int) -> None:
        key = (-priority, next(self._seq))
        self._queued[task_id] = key
        self._queue.put_nowait((key[0], key[1], task_id))

    def position(self, task_id: int) -> int:
        if task_id not in self._queued:
            return 0
        key = self._queued[task_id]
        return 1 + sum(1 for k in self._queued.values() if k < key)

    @property
    def queue_size(self) -> int:
        return len(self._queued)

    async def check_limits(self, user: dict, tariff: Tariff) -> None:
        if user["user_id"] in self.s.admin_ids:
            return
        if await self.db.count_active_tasks(user["user_id"]) >= tariff.parallel:
            raise LimitError(f"У вас уже {tariff.parallel} {plural(tariff.parallel, 'активная задача', 'активные задачи', 'активных задач')}. "
                             "Дождитесь завершения или отмените её.")
        if tariff.unlimited:
            return
        used = await self.db.count_today_tasks(user["user_id"])
        if used >= tariff.daily_videos:
            raise LimitError(f"Дневной лимит тарифа {tariff.emoji} {tariff.title} исчерпан "
                             f"({used}/{tariff.daily_videos}). Лимит обновится в полночь — или возьмите ♾ безлимит всего за 50 ⭐")

    async def submit(self, user: dict, tariff: Tariff, chat_id: int, url: str, info: dict, clip_len: int,
                     options: dict, message_id: int = 0) -> int:
        await self.check_limits(user, tariff)
        if info.get("is_live"):
            raise LimitError("Прямые трансляции не поддерживаются — дождитесь окончания стрима.")
        if info.get("duration", 0) > tariff.max_source_minutes * 60 and user["user_id"] not in self.s.admin_ids:
            raise LimitError(f"Видео длиннее {tariff.max_source_minutes} мин — это ограничение тарифа "
                             f"{tariff.emoji} {tariff.title}. Повысьте тариф 💎")
        priority = tariff.priority + (10 if user["user_id"] in self.s.admin_ids else 0)
        task_id = await self.db.create_task(user["user_id"], chat_id, url, info["id"], info["title"],
                                            info.get("duration", 0), clip_len, options, priority)
        if message_id:
            await self.db.update_task(task_id, message_id=message_id)
        self._enqueue(task_id, priority)
        return task_id

    async def cancel(self, task_id: int, user_id: int, is_admin: bool = False) -> str:
        task = await self.db.get_task(task_id)
        if not task:
            return "not_found"
        if task["user_id"] != user_id and not is_admin:
            return "forbidden"
        if task["status"] not in ("queued", "running"):
            return "finished"
        rt = self.running.get(task_id)
        if rt is not None:
            rt.token.cancel("admin" if is_admin and task["user_id"] != user_id else "user")
            return "cancelling"
        self._queued.pop(task_id, None)
        await self.db.update_task(task_id, status="cancelled", finished_at=now(), error="Отменено")
        if task["message_id"]:
            await self.notifier.edit_status(task["chat_id"], task["message_id"],
                                            f"🚫 Задача #{task_id} отменена. Лимит не списан.", final=True)
        return "cancelled"

    async def cancel_user_tasks(self, user_id: int) -> int:
        n = 0
        for t in await self.db.active_tasks(user_id):
            if await self.cancel(t["id"], user_id) in ("cancelled", "cancelling"):
                n += 1
        return n

    # ---------- воркеры ----------
    async def _worker(self, n: int) -> None:
        while not self._stopping:
            _, _, task_id = await self._queue.get()
            try:
                if task_id not in self._queued:
                    continue  # отменена, пока стояла в очереди
                self._queued.pop(task_id, None)
                await self._run(task_id)
                await self._refresh_positions()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — воркер не должен умирать
                log.exception("Воркер %d: необработанная ошибка задачи #%s", n, task_id)
            finally:
                self._queue.task_done()

    async def _refresh_positions(self) -> None:
        items = sorted(self._queued.items(), key=lambda kv: kv[1])[:15]
        for pos, (task_id, _) in enumerate(items, 1):
            t = await self.db.get_task(task_id)
            if t and t["message_id"] and t["status"] == "queued":
                await self.notifier.edit_status(
                    t["chat_id"], t["message_id"],
                    f"⏳ Задача #{task_id} «{esc(t['title'])}» в очереди.\nПозиция: <b>{pos}</b>", task_id=task_id)

    async def _report_loop(self, rt: TaskRuntime) -> None:
        last = -1
        while True:
            if rt.progress.version != last:
                last = rt.progress.version
                ok = await self.notifier.edit_status(rt.chat_id, rt.message_id, rt.progress.render(),
                                                     task_id=rt.task_id)
                if not ok:  # сообщение удалено пользователем — создаём новое
                    mid = await self.notifier.send_status(rt.chat_id, rt.progress.render(), task_id=rt.task_id)
                    if mid:
                        rt.message_id = mid
                        await self.db.update_task(rt.task_id, message_id=mid)
            await asyncio.sleep(self.s.progress_interval)

    async def _run(self, task_id: int) -> None:
        task = await self.db.get_task(task_id)
        if not task or task["status"] != "queued":
            return
        user = await self.db.get_user(task["user_id"]) or {"user_id": task["user_id"], "own_music": ""}
        tariff = self.db.effective_tariff(user)
        rt = TaskRuntime(task_id=task_id, user_id=task["user_id"], chat_id=task["chat_id"],
                         progress=Progress(task_id, task["title"], task["duration"]), message_id=task["message_id"])
        if not rt.message_id:
            rt.message_id = await self.notifier.send_status(rt.chat_id, rt.progress.render(), task_id=task_id)
        attempts = task["attempts"] + 1
        self.running[task_id] = rt
        await self.db.update_task(task_id, status="running", started_at=now(), attempts=attempts,
                                  message_id=rt.message_id)
        reporter = asyncio.create_task(self._report_loop(rt))

        async def send_clip(path: Path, thumb: Path | None, caption: str, duration: float) -> None:
            await self.notifier.send_video(rt.chat_id, path, thumb, caption, duration)

        final_text = ""
        try:
            result = await self.pipeline.run(rt, task, user, tariff, send_clip)
            await self.db.update_task(task_id, status="done", stage="done", finished_at=now(), error="")
            took = fmt_time(time.monotonic() - rt.progress.started)
            final_text = (f"✅ <b>Готово!</b> Задача #{task_id}\n🎬 {esc(task['title'])}\n"
                          f"✂️ Отправлено Shorts: <b>{result.sent}</b> из {result.total}\n⏱ Время обработки: {took}")
            if result.mode == "segments" and result.downloaded_bytes:
                final_text += (f"\n⚡ Видео целиком не скачивалось — загружены только фрагменты "
                               f"({human_size(result.downloaded_bytes)})")
            if result.failed:
                final_text += f"\n⚠️ Не удалось собрать роликов: {result.failed}"
        except TaskCancelled:
            fresh = await self.db.get_task(task_id) or task
            if rt.token.reason == "shutdown":
                await self.db.update_task(task_id, status="queued", attempts=max(0, attempts - 1))
                final_text = ""
            else:
                await self.db.update_task(task_id, status="cancelled", finished_at=now(), error="Отменено")
                who = "администратором" if rt.token.reason == "admin" else "по вашему запросу"
                final_text = f"🚫 Задача #{task_id} отменена {who}."
                if fresh["clips_sent"]:
                    final_text += f"\nУже отправлено Shorts: {fresh['clips_sent']}."
                else:
                    final_text += " Лимит не списан."
        except UserFacingError as exc:
            await self.db.update_task(task_id, status="failed", finished_at=now(), error=str(exc)[:500])
            final_text = f"❌ Задача #{task_id} не выполнена: {esc(exc)}\nЛимит не списан."
        except Exception as exc:  # noqa: BLE001
            log.exception("Задача #%s упала (попытка %d)", task_id, attempts)
            if attempts < self.s.task_max_attempts and not self._stopping:
                await self.db.update_task(task_id, status="queued", error=str(exc)[:500])
                final_text = ""
                await self.notifier.edit_status(
                    rt.chat_id, rt.message_id, f"⚠️ Временная ошибка в задаче #{task_id}. "
                    f"Автоматический перезапуск (попытка {attempts + 1} из {self.s.task_max_attempts})…",
                    task_id=task_id)
                asyncio.get_running_loop().call_later(self.requeue_delay, self._requeue_if_queued, task_id, task["priority"])
            else:
                await self.db.update_task(task_id, status="failed", finished_at=now(), error=str(exc)[:500])
                final_text = (f"❌ Задача #{task_id} не выполнена из-за технической ошибки. "
                              "Лимит не списан. Мы уже получили уведомление.")
                await self.notifier.notify_admins(
                    f"🛑 Задача #{task_id} (user {task['user_id']}) упала после {attempts} попыток:\n"
                    f"<code>{esc(repr(exc))[:1500]}</code>")
        finally:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
            self.running.pop(task_id, None)
        if final_text:
            # Итог — новым сообщением внизу чата (со звуковым уведомлением), старый прогресс удаляем
            if rt.message_id:
                await self.notifier.delete_message(rt.chat_id, rt.message_id)
            await self.notifier.send_status(rt.chat_id, final_text, final=True)

    def _requeue_if_queued(self, task_id: int, priority: int) -> None:
        if not self._stopping and task_id not in self._queued and task_id not in self.running:
            self._enqueue(task_id, priority)
