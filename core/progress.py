"""Состояние прогресса задачи и его текстовое представление."""
from __future__ import annotations

import time

from core.utils import esc, fmt_time, progress_bar

STAGES = {
    "queued": "⏳ В очереди",
    "download": "⬇️ Скачивание видео",
    "analyze": "🧠 Поиск лучших моментов",
    "clips": "✂️ Нарезка, субтитры и монтаж",
    "done": "✅ Готово",
}
# Доли общего прогресса по этапам
W_DOWNLOAD, W_ANALYZE, W_CLIPS = 0.25, 0.10, 0.65


class Progress:
    """Обновляется из разных корутин и из потока yt-dlp (простые присваивания — безопасно под GIL)."""

    def __init__(self, task_id: int, title: str = "", duration: float = 0.0) -> None:
        self.task_id = task_id
        self.title = title
        self.duration = duration
        self.stage = "queued"
        self.detail = ""
        self.download = 0.0
        self.analyze = 0.0
        self.clips_total = 0
        self.clips_done = 0
        self.clip_fracs: dict[int, float] = {}
        self.version = 0
        self.started = time.monotonic()

    def touch(self) -> None:
        self.version += 1

    def set_stage(self, stage: str, detail: str = "") -> None:
        self.stage = stage
        self.detail = detail
        self.touch()

    def set_download(self, frac: float, detail: str = "") -> None:
        self.download = min(1.0, max(self.download, frac))
        if detail:
            self.detail = detail
        self.touch()

    def set_analyze(self, frac: float) -> None:
        self.analyze = min(1.0, max(0.0, frac))
        self.touch()

    def set_clip(self, idx: int, frac: float) -> None:
        self.clip_fracs[idx] = min(1.0, max(self.clip_fracs.get(idx, 0.0), frac))
        self.touch()

    def clip_done(self, idx: int) -> None:
        self.clip_fracs[idx] = 1.0
        self.clips_done += 1
        self.touch()

    def overall(self) -> float:
        if self.stage == "done":
            return 1.0
        clips = 0.0
        if self.clips_total:
            clips = sum(self.clip_fracs.values()) / self.clips_total
        if self.stage in ("clips",):
            return W_DOWNLOAD + W_ANALYZE + W_CLIPS * min(1.0, clips)
        if self.stage == "analyze":
            return W_DOWNLOAD + W_ANALYZE * self.analyze
        if self.stage == "download":
            return W_DOWNLOAD * self.download
        return 0.0

    def render(self) -> str:
        frac = self.overall()
        lines = [f"🎬 <b>{esc(self.title or 'Видео')}</b>"]
        if self.duration:
            lines[0] += f"  <i>({fmt_time(self.duration)})</i>"
        lines.append("")
        lines.append(f"Этап: <b>{STAGES.get(self.stage, self.stage)}</b>")
        lines.append(f"{progress_bar(frac)} <b>{int(frac * 100)}%</b>")
        if self.detail:
            lines.append(f"<i>{esc(self.detail)}</i>")
        if self.clips_total:
            lines.append(f"✂️ Готово Shorts: <b>{self.clips_done}/{self.clips_total}</b>")
        lines.append(f"⏱ Прошло: {fmt_time(time.monotonic() - self.started)}")
        return "\n".join(lines)
