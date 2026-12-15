"""Middleware: регистрация пользователя, бан, антифлуд."""
from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, Message, TelegramObject, User

from config import Settings
from database import Database, now


class UserMiddleware(BaseMiddleware):
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        tg_user: User | None = data.get("event_from_user")
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)
        user = await self.db.get_user(tg_user.id)
        if (user is None or now() - int(user["last_seen"] or 0) > 60
                or (user["username"] or "") != (tg_user.username or "")):
            user = await self.db.ensure_user(tg_user.id, tg_user.username or "", tg_user.full_name or "")
        is_admin = tg_user.id in self.settings.admin_ids
        if user["banned"] and not is_admin:
            if isinstance(event, CallbackQuery):
                await event.answer("⛔ Доступ к боту ограничен", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("⛔ Доступ к боту ограничен администратором.")
            return None
        data["db_user"] = user
        data["is_admin"] = is_admin
        return await handler(event, data)


class ThrottlingMiddleware(BaseMiddleware):
    """Отсекает слишком частые нажатия/сообщения одного пользователя."""

    def __init__(self, rate: float) -> None:
        self.rate = rate
        self._last: dict[int, float] = {}

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        tg_user: User | None = data.get("event_from_user")
        if tg_user is None or self.rate <= 0:
            return await handler(event, data)
        if isinstance(event, Message) and event.successful_payment:
            return await handler(event, data)  # платежи никогда не отбрасываем
        t = time.monotonic()
        if t - self._last.get(tg_user.id, 0.0) < self.rate:
            if isinstance(event, CallbackQuery):
                await event.answer("Не так быстро 🙂")
            return None
        self._last[tg_user.id] = t
        if len(self._last) > 50_000:  # не даём словарю расти бесконечно
            cutoff = t - 60
            self._last = {k: v for k, v in self._last.items() if v > cutoff}
        return await handler(event, data)


class AdminFilter(BaseFilter):
    async def __call__(self, event: TelegramObject, is_admin: bool = False) -> bool:
        return is_admin
