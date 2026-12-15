"""Глобальный обработчик ошибок: бот не падает, админы получают уведомление."""
from __future__ import annotations

import logging

from aiogram import Router
from aiogram.types import ErrorEvent

from app.notifier import BotNotifier
from core.utils import esc

log = logging.getLogger(__name__)
router = Router(name="errors")


@router.errors()
async def on_error(event: ErrorEvent, notifier: BotNotifier) -> bool:
    log.exception("Ошибка при обработке апдейта: %r", event.exception, exc_info=event.exception)
    try:
        upd = event.update
        if upd.callback_query:
            await upd.callback_query.answer("⚠️ Произошла ошибка, попробуйте ещё раз", show_alert=True)
        elif upd.message:
            await upd.message.answer("⚠️ Произошла ошибка. Попробуйте ещё раз или нажмите /start.")
    except Exception:  # noqa: BLE001
        pass
    await notifier.notify_admins(f"⚠️ Ошибка в обработчике:\n<code>{esc(repr(event.exception))[:1500]}</code>")
    return True
