"""Тексты интерфейса."""
from __future__ import annotations

import datetime as dt

from config import TARIFFS, Tariff
from core.utils import esc, fmt_time

STATUS_EMOJI = {"queued": "⏳", "running": "⚙️", "done": "✅", "failed": "❌", "cancelled": "🚫"}
STATUS_NAME = {"queued": "в очереди", "running": "обрабатывается", "done": "готово", "failed": "ошибка",
               "cancelled": "отменена"}


def fmt_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


def welcome(name: str) -> str:
    return (
        f"👋 Привет, <b>{esc(name or 'друг')}</b>! Это <b>NYSHORTS</b> — бот, который превращает длинные "
        "YouTube-видео в готовые Shorts.\n\n"
        "Что я делаю:\n"
        "🧠 нахожу <b>5 лучших моментов</b> (по звуку и самым популярным фрагментам YouTube)\n"
        "✂️ режу их в формат <b>9:16 (720×1280)</b>\n"
        "💬 добавляю <b>автосубтитры</b> с подсветкой слов\n"
        "🌀 ставлю <b>залипалку</b> внизу кадра и 🎵 <b>фоновую музыку</b>\n"
        "📤 присылаю готовые ролики прямо сюда\n\n"
        "👉 Просто <b>отправьте ссылку на YouTube-видео</b>."
    )


HELP = (
    "❓ <b>Как пользоваться NYSHORTS</b>\n\n"
    "1. Отправьте ссылку на видео YouTube (обычное, Shorts или запись стрима).\n"
    "2. Выберите длину роликов (15–60 с) и нажмите «🚀 Создать Shorts».\n"
    "3. Следите за прогрессом — готовые ролики приходят по мере сборки, первый уже через пару минут.\n\n"
    "⚙️ В настройках можно выключить субтитры, музыку или залипалку и выбрать кадрирование.\n"
    "🛑 Задачу можно отменить в любой момент — если ни одного ролика ещё не отправлено, лимит не списывается.\n"
    "💎 Free — 5 видео в сутки. ♾ Безлимит — 50 ⭐, 📺 Безлимит + свой баннер — 100 ⭐, 👑 VIP — 150 ⭐.\n"
    "🪙 Баланс пополняется через Telegram Stars (1 ⭐ = 1 🪙).\n\n"
    "Команды: /start /profile /tariffs /balance /promo /settings /tasks /cancel /help /paysupport"
)


def limit_str(t: Tariff) -> str:
    return "♾ безлимит" if t.unlimited else f"{t.daily_videos} видео в сутки"


def tariff_line(t: Tariff) -> str:
    price = "бесплатно" if t.price == 0 else f"<b>{t.price} ⭐</b> / {t.days} дн."
    perks = t.perks or (limit_str(t),)
    return f"{t.emoji} <b>{t.title}</b> — {price}\n" + "\n".join(f"   • {p}" for p in perks)


def privileges_text(current: Tariff | None = None) -> str:
    """Витрина тарифов, которая показывается сразу после /start."""
    lines = ["💎 <b>Тарифы и привилегии</b>\n"]
    for t in TARIFFS.values():
        mark = "  ← ваш тариф" if current is not None and current.code == t.code else ""
        lines.append(tariff_line(t) + mark + "\n")
    lines.append("⭐ Оплата — Telegram Stars прямо в боте, тариф включается <b>автоматически</b> сразу после оплаты.")
    return "\n".join(lines)


def tariffs_text(current: Tariff, user: dict) -> str:
    lines = ["💎 <b>Тарифы NYSHORTS</b>\n"]
    lines += [tariff_line(t) + "\n" for t in TARIFFS.values()]
    lines.append(f"Ваш тариф: {current.emoji} <b>{current.title}</b>"
                 + (f" до {fmt_date(user['tariff_until'])}" if current.code != "free" else ""))
    lines.append(f"Баланс: <b>{user['balance']} 🪙</b>")
    return "\n".join(lines)


def profile_text(user: dict, tariff: Tariff, used_today: int) -> str:
    until = f" (до {fmt_date(user['tariff_until'])})" if tariff.code != "free" else ""
    return (
        f"👤 <b>Профиль</b>\n\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"💎 Тариф: {tariff.emoji} <b>{tariff.title}</b>{until}\n"
        f"🪙 Баланс: <b>{user['balance']}</b>\n"
        f"📈 Сегодня: <b>{used_today}/{'∞' if tariff.unlimited else tariff.daily_videos}</b> видео\n"
        f"✂️ Всего Shorts: <b>{user['total_shorts']}</b>\n"
        f"📅 С нами с {fmt_date(user['created_at'])}"
    )


def settings_text(user: dict, tariff: Tariff, music_count: int) -> str:
    own = "загружена ✅" if user.get("own_music") else "не загружена"
    lib = f"в библиотеке {music_count} трек(ов)" if music_count else "встроенный синтезированный трек"
    lines = [
        "⚙️ <b>Настройки монтажа</b>\n",
        "💬 Субтитры — распознавание речи и подсветка слов",
        "🎵 Музыка — фоновый трек под оригинальный звук (" + lib + ")",
        "🌀 Залипалка — затягивающее видео в нижней трети кадра",
        "🖼 Кадр — «обрезка» заполняет экран, «размытый фон» показывает кадр целиком",
    ]
    if tariff.own_music:
        lines.append(f"📤 Своя музыка: {own}")
    if user.get("own_banner"):
        state = "включён ✅" if user.get("banner_on", 1) else "выключен"
        banner = f"загружен, {state}"
    else:
        banner = "не загружен"
    if tariff.own_banner:
        lines.append(f"📺 Свой рекламный баннер: {banner}\n"
                     "   Показывается на весь экран ровно в середине каждого ролика, 5 секунд.")
    else:
        lines.append("📺 Свой рекламный баннер — доступен на тарифах «Безлимит + Баннер» (100 ⭐) и VIP (150 ⭐)")
    return "\n".join(lines)


def video_card(info: dict, clip_len: int, tariff: Tariff) -> str:
    return (
        f"🎬 <b>{esc(info['title'])}</b>\n"
        f"👤 {esc(info.get('uploader') or '—')}  •  ⏱ {fmt_time(info['duration'])}\n\n"
        f"Будет создано до <b>{tariff.shorts_per_video} Shorts</b> по <b>{clip_len} с</b> в формате 9:16.\n"
        f"Выберите длину роликов и нажмите «🚀 Создать Shorts»."
    )


def tasks_text(tasks: list[dict], positions: dict[int, int]) -> str:
    if not tasks:
        return "📋 У вас пока нет задач. Отправьте ссылку на YouTube-видео!"
    lines = ["📋 <b>Последние задачи</b>\n"]
    for t in tasks:
        extra = ""
        if t["status"] == "queued" and positions.get(t["id"]):
            extra = f", позиция {positions[t['id']]}"
        if t["clips_sent"]:
            extra += f", Shorts: {t['clips_sent']}"
        lines.append(f"{STATUS_EMOJI.get(t['status'], '•')} #{t['id']} {esc(t['title'][:45])}\n"
                     f"     <i>{STATUS_NAME.get(t['status'], t['status'])}{extra} · {fmt_date(t['created_at'])}</i>")
    return "\n".join(lines)
