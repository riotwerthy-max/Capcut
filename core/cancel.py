"""Токен отмены задачи: останавливает yt-dlp, whisper и все процессы ffmpeg задачи."""
from __future__ import annotations

import asyncio
import threading


class TaskCancelled(Exception):
    """Задача отменена пользователем, администратором или при остановке бота."""


class CancelToken:
    def __init__(self) -> None:
        self._flag = threading.Event()  # потокобезопасно: проверяется из хука yt-dlp
        self.reason = ""
        self._procs: set[asyncio.subprocess.Process] = set()

    @property
    def cancelled(self) -> bool:
        return self._flag.is_set()

    def cancel(self, reason: str = "user") -> None:
        if not self._flag.is_set():
            self.reason = reason
            self._flag.set()
        for proc in list(self._procs):
            self._kill(proc)

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def register(self, proc: asyncio.subprocess.Process) -> None:
        self._procs.add(proc)
        if self.cancelled:
            self._kill(proc)

    def unregister(self, proc: asyncio.subprocess.Process) -> None:
        self._procs.discard(proc)

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise TaskCancelled(self.reason)
