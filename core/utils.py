"""Общие утилиты: повторы с экспоненциальной задержкой, форматирование."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Awaitable, Callable, TypeVar

from core.cancel import CancelToken, TaskCancelled

log = logging.getLogger(__name__)
T = TypeVar("T")


class UserFacingError(Exception):
    """Ошибка, текст которой можно показать пользователю. Повторять бессмысленно."""


async def retry_async(fn: Callable[[], Awaitable[T]], *, attempts: int = 3, base_delay: float = 1.5,
                      token: CancelToken | None = None, name: str = "operation",
                      no_retry: tuple[type[BaseException], ...] = ()) -> T:
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        if token is not None:
            token.raise_if_cancelled()
        try:
            return await fn()
        except (TaskCancelled, UserFacingError, asyncio.CancelledError):
            raise
        except no_retry:
            raise
        except Exception as exc:  # noqa: BLE001
            if token is not None and token.cancelled:
                raise TaskCancelled(token.reason) from exc
            last_exc = exc
            if attempt >= attempts:
                break
            delay = base_delay * (2 ** (attempt - 1))
            log.warning("%s: попытка %d/%d не удалась (%s), повтор через %.1fс",
                        name, attempt, attempts, exc, delay)
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def human_size(num: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}" if unit != "Б" else f"{int(num)} {unit}"
        num /= 1024
    return f"{num:.1f} ТБ"


def progress_bar(frac: float, width: int = 12) -> str:
    frac = min(1.0, max(0.0, frac))
    filled = int(round(frac * width))
    return "▰" * filled + "▱" * (width - filled)


def plural(n: int, one: str, few: str, many: str) -> str:
    n_abs = abs(n) % 100
    if 11 <= n_abs <= 19:
        return many
    n_abs %= 10
    if n_abs == 1:
        return one
    if 2 <= n_abs <= 4:
        return few
    return many
