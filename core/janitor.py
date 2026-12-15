"""Очистка временных файлов и кэша загрузок + контроль свободного места."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _remove(path: Path) -> int:
    try:
        size = _size(path)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return size
    except OSError:
        return 0


class Janitor:
    def __init__(self, tmp_dir: Path, cache_dir: Path, tmp_ttl_hours: float, cache_ttl_hours: float,
                 min_free_gb: float, active_task_ids: Callable[[], set[int]],
                 active_video_ids: Callable[[], set[str]]) -> None:
        self.tmp_dir = tmp_dir
        self.cache_dir = cache_dir
        self.tmp_ttl = tmp_ttl_hours * 3600
        self.cache_ttl = cache_ttl_hours * 3600
        self.min_free = min_free_gb * 1024 ** 3
        self.active_task_ids = active_task_ids
        self.active_video_ids = active_video_ids
        self._task: asyncio.Task | None = None
        self.freed_total = 0

    def clean_once(self, force: bool = False) -> int:
        now = time.time()
        freed = 0
        active_tasks = self.active_task_ids()
        active_videos = self.active_video_ids()
        if self.tmp_dir.exists():
            for p in self.tmp_dir.iterdir():
                tid = p.name.removeprefix("task_")
                if tid.isdigit() and int(tid) in active_tasks:
                    continue
                if force or now - p.stat().st_mtime > self.tmp_ttl:
                    freed += _remove(p)
        if self.cache_dir.exists():
            files = sorted((p for p in self.cache_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
            for p in files:
                vid = p.name.split(".", 1)[0]
                if vid in active_videos:
                    continue
                if now - p.stat().st_mtime > self.cache_ttl or ".dl." in p.name and now - p.stat().st_mtime > 3600:
                    freed += _remove(p)
            # мало места — удаляем кэш от старых к новым
            if self.free_bytes() < self.min_free:
                for p in files:
                    if not p.exists() or p.name.split(".", 1)[0] in active_videos:
                        continue
                    freed += _remove(p)
                    if self.free_bytes() >= self.min_free:
                        break
        self.freed_total += freed
        if freed:
            log.info("Очистка: освобождено %.1f МБ", freed / 1024 ** 2)
        return freed

    def free_bytes(self) -> int:
        try:
            return shutil.disk_usage(self.cache_dir if self.cache_dir.exists() else Path(".")).free
        except OSError:
            return 1 << 62

    def usage(self) -> dict:
        return {"tmp": _size(self.tmp_dir) if self.tmp_dir.exists() else 0,
                "cache": _size(self.cache_dir) if self.cache_dir.exists() else 0,
                "free": self.free_bytes(), "freed_total": self.freed_total}

    async def _loop(self, interval: float) -> None:
        while True:
            try:
                await asyncio.to_thread(self.clean_once)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка очистки")
            await asyncio.sleep(interval)

    def start(self, interval: float = 900) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(interval), name="janitor")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
