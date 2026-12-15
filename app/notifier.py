"""Отправка сообщений и видео с повторами, обработкой flood-лимитов и блокировок."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.types import FSInputFile

from app.keyboards import cancel_task_kb, final_kb
from config import Settings

log = logging.getLogger(__name__)


class BotNotifier:
    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.s = settings
        self._admin_last = 0.0

    async def _call(self, factory: Callable[[], Awaitable[Any]], attempts: int = 4, raise_on_fail: bool = False) -> Any:
        for attempt in range(1, attempts + 1):
            try:
                return await factory()
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (TelegramNetworkError, TelegramServerError) as e:
                if attempt >= attempts:
                    if raise_on_fail:
                        raise
                    log.warning("Telegram недоступен: %s", e)
                    return None
                await asyncio.sleep(2 * attempt)
            except TelegramForbiddenError:
                if raise_on_fail:
                    raise
                return None  # пользователь заблокировал бота
        if raise_on_fail:
            raise RuntimeError("Telegram: превышено число попыток")
        return None

    def _kb(self, task_id: int | None, final: bool):
        if final:
            return final_kb()
        if task_id:
            return cancel_task_kb(task_id)
        return None

    async def send_status(self, chat_id: int, text: str, task_id: int | None = None, final: bool = False) -> int:
        try:
            msg = await self._call(lambda: self.bot.send_message(chat_id, text, reply_markup=self._kb(task_id, final)))
        except TelegramBadRequest as e:
            log.warning("send_status: %s", e)
            return 0
        return msg.message_id if msg else 0

    async def edit_status(self, chat_id: int, message_id: int, text: str, task_id: int | None = None,
                          final: bool = False) -> bool:
        if not message_id:
            return False
        try:
            res = await self._call(lambda: self.bot.edit_message_text(
                text=text, chat_id=chat_id, message_id=message_id, reply_markup=self._kb(task_id, final)))
            return res is not None
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return True
            return False

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        try:
            await self._call(lambda: self.bot.delete_message(chat_id, message_id), attempts=2)
        except TelegramBadRequest:
            pass

    async def send_video(self, chat_id: int, path: Path, thumb: Path | None, caption: str, duration: float) -> None:
        async def do() -> Any:
            return await self.bot.send_video(
                chat_id, video=FSInputFile(path), caption=caption, duration=int(round(duration)),
                width=720, height=1280, supports_streaming=True,
                thumbnail=FSInputFile(thumb) if thumb else None,
                request_timeout=self.s.upload_timeout)
        try:
            await self._call(do, attempts=4, raise_on_fail=True)
        except TelegramBadRequest as e:
            # например, проблема с миниатюрой — пробуем отправить без неё, затем документом
            log.warning("send_video: %s — повтор без миниатюры", e)
            try:
                await self._call(lambda: self.bot.send_video(
                    chat_id, video=FSInputFile(path), caption=caption, supports_streaming=True,
                    request_timeout=self.s.upload_timeout), raise_on_fail=True)
            except TelegramBadRequest:
                await self._call(lambda: self.bot.send_document(
                    chat_id, document=FSInputFile(path), caption=caption,
                    request_timeout=self.s.upload_timeout), raise_on_fail=True)

    async def send_text(self, chat_id: int, text: str) -> None:
        try:
            await self._call(lambda: self.bot.send_message(chat_id, text))
        except TelegramBadRequest as e:
            log.warning("send_text: %s", e)

    async def notify_admins(self, text: str) -> None:
        # не спамим админов: не чаще раза в 10 секунд
        if time.monotonic() - self._admin_last < 10:
            return
        self._admin_last = time.monotonic()
        for admin_id in self.s.admin_ids:
            await self.send_text(admin_id, text)
