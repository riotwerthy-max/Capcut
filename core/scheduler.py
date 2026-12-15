"""Фоновые уведомления: окончание тарифа (за сутки и в момент истечения)."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from config import TARIFFS
from database import Database

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, db: Database, send: Callable[[int, str], Awaitable[None]]) -> None:
        self.db = db
        self.send = send
        self._task: asyncio.Task | None = None

    async def tick(self) -> None:
        for u in await self.db.users_expiring(86400):
            t = TARIFFS.get(u["tariff"])
            if u["notify"] and t:
                left_h = max(1, int((u["tariff_until"] - time.time()) / 3600))
                await self.send(u["user_id"], f"⏰ Тариф {t.emoji} <b>{t.title}</b> закончится примерно через "
                                              f"{left_h} ч. Продлите его в разделе «💎 Тарифы», чтобы не потерять лимиты.")
            await self.db.update_user(u["user_id"], expiry_notified=1)
        for u in await self.db.expire_tariffs():
            t = TARIFFS.get(u["tariff"])
            if u["notify"] and t:
                await self.send(u["user_id"], f"⌛ Тариф {t.emoji} <b>{t.title}</b> закончился, включён 🆓 Free. "
                                              "Продлить можно в разделе «💎 Тарифы».")

    async def _loop(self, interval: float) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка планировщика")
            await asyncio.sleep(interval)

    def start(self, interval: float = 1800) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(interval), name="scheduler")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
