"""Клавиатуры NYSHORTS."""
from __future__ import annotations

from pathlib import Path

from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import AD_DURATIONS, CLIP_LENGTHS, STAR_PACKS, TARIFFS, Tariff

BTN_CREATE = "🎬 Создать Shorts"
BTN_PROFILE = "👤 Профиль"
BTN_TARIFFS = "💎 Тарифы"
BTN_BALANCE = "💰 Баланс"
BTN_PROMO = "🎟 Промокод"
BTN_SETTINGS = "⚙️ Настройки"
BTN_TASKS = "📋 Мои задачи"
BTN_HELP = "❓ Помощь"
BTN_ADMIN = "🛠 Админ-панель"
MENU_BUTTONS = {BTN_CREATE, BTN_PROFILE, BTN_TARIFFS, BTN_BALANCE, BTN_PROMO, BTN_SETTINGS, BTN_TASKS,
                BTN_HELP, BTN_ADMIN}


def main_menu(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_CREATE)],
        [KeyboardButton(text=BTN_PROFILE), KeyboardButton(text=BTN_TARIFFS)],
        [KeyboardButton(text=BTN_BALANCE), KeyboardButton(text=BTN_PROMO)],
        [KeyboardButton(text=BTN_SETTINGS), KeyboardButton(text=BTN_TASKS)],
        [KeyboardButton(text=BTN_HELP)],
    ]
    if is_admin:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True,
                               input_field_placeholder="Вставьте ссылку на YouTube…")


def cancel_task_kb(task_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🛑 Отменить задачу", callback_data=f"cancel:{task_id}")
    return b.as_markup()


def final_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🎬 Ещё видео", callback_data="menu:create")
    b.button(text="👤 Профиль", callback_data="menu:profile")
    return b.as_markup()


def video_card_kb(clip_len: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for n in CLIP_LENGTHS:
        b.button(text=f"{'✅ ' if n == clip_len else ''}{n} с", callback_data=f"len:{n}")
    b.button(text="🚀 Создать Shorts", callback_data="go")
    b.button(text="✖️ Отмена", callback_data="drop")
    b.adjust(len(CLIP_LENGTHS), 1, 1)
    return b.as_markup()


def profile_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="💎 Тарифы", callback_data="menu:tariffs")
    b.button(text="💰 Пополнить", callback_data="menu:topup")
    b.button(text="🎟 Промокод", callback_data="menu:promo")
    b.button(text="⚙️ Настройки", callback_data="menu:settings")
    b.adjust(2, 2)
    return b.as_markup()


def tariffs_kb(current: Tariff | None = None, with_balance: bool = True) -> InlineKeyboardMarkup:
    """Кнопки покупки: оплата звёздами напрямую (тариф включается автоматически) + оплата с баланса."""
    b = InlineKeyboardBuilder()
    for t in TARIFFS.values():
        if t.price <= 0:
            continue
        label = "Продлить" if current is not None and t.code == current.code else "Купить"
        b.button(text=f"{t.emoji} {label} «{t.title}» — {t.price} ⭐", callback_data=f"pay:{t.code}")
    if with_balance:
        b.button(text="🪙 Оплатить с баланса", callback_data="menu:tariffs_balance")
    b.adjust(1)
    return b.as_markup()


def tariffs_balance_kb(current: Tariff) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in TARIFFS.values():
        if t.price <= 0:
            continue
        label = "Продлить" if t.code == current.code else "Купить"
        b.button(text=f"{t.emoji} {label} {t.title} — {t.price} 🪙", callback_data=f"buy:{t.code}")
    b.button(text="💰 Пополнить баланс", callback_data="menu:topup")
    b.button(text="↩️ Назад", callback_data="menu:tariffs")
    b.adjust(1)
    return b.as_markup()


def buy_confirm_kb(code: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Подтвердить", callback_data=f"buyok:{code}")
    b.button(text="↩️ Назад", callback_data="menu:tariffs")
    return b.as_markup()


def topup_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for amount in STAR_PACKS:
        b.button(text=f"⭐ {amount} → {amount} 🪙", callback_data=f"topup:{amount}")
    b.adjust(2)
    return b.as_markup()


def _flag(v: int | bool) -> str:
    return "✅" if v else "❌"


def settings_kb(user: dict, tariff: Tariff) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=f"💬 Субтитры: {_flag(user['subs'])}", callback_data="set:subs")
    b.button(text=f"🎵 Музыка: {_flag(user['music'])}", callback_data="set:music")
    b.button(text=f"🌀 Залипалка: {_flag(user['filler'])}", callback_data="set:filler")
    b.button(text=f"🖼 Кадр: {'размытый фон' if user['framing'] == 'blur' else 'обрезка'}", callback_data="set:frame")
    b.button(text=f"⏱ Длина по умолчанию: {user['clip_len']} с", callback_data="set:len")
    b.button(text=f"🔔 Уведомления: {_flag(user['notify'])}", callback_data="set:notify")
    if tariff.own_music:
        b.button(text="📤 Загрузить свою музыку", callback_data="set:mymusic")
        if user.get("own_music"):
            b.button(text="🗑 Удалить свою музыку", callback_data="set:delmusic")
    b.button(text="📺 Загрузить свой баннер (5 с)" if tariff.own_banner else "🔒 Свой баннер (от 100 ⭐)",
             callback_data="set:mybanner")
    if user.get("own_banner") and tariff.own_banner:
        b.button(text=f"📺 Мой баннер: {_flag(user.get('banner_on', 1))}", callback_data="set:banner")
        b.button(text="🗑 Удалить баннер", callback_data="set:delbanner")
    b.adjust(2, 2, 1, 1, 1, 1, 1, 1, 1)
    return b.as_markup()


def tasks_kb(tasks: list[dict]) -> InlineKeyboardMarkup | None:
    active = [t for t in tasks if t["status"] in ("queued", "running")]
    if not active:
        return None
    b = InlineKeyboardBuilder()
    for t in active:
        b.button(text=f"🛑 Отменить #{t['id']}", callback_data=f"cancel:{t['id']}")
    b.adjust(1)
    return b.as_markup()


def back_kb(cb: str = "menu:profile", text: str = "↩️ Назад") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=text, callback_data=cb)
    return b.as_markup()


# ---------- админка ----------
def admin_main_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    items = [
        ("📊 Статистика", "adm:stats"), ("📋 Очередь", "adm:queue"),
        ("📣 Рассылка", "adm:broadcast"), ("👤 Пользователь", "adm:lookup"),
        ("💰 Начислить баланс", "adm:give"), ("💎 Выдать тариф", "adm:tariff"),
        ("🎟 Создать промокод", "adm:promo"), ("📃 Промокоды", "adm:promolist"),
        ("🚫 Бан", "adm:ban"), ("✅ Разбан", "adm:unban"),
        ("📺 Реклама", "adm:ad"), ("🎵 Музыка", "adm:music"),
        ("🌀 Залипалки", "adm:fillers"), ("🧹 Очистка", "adm:clean"),
        ("↩️ Возврат Stars", "adm:refund"), ("🎁 Выдать премиум", "adm:premium"),
        ("👑 Премиум-пользователи", "adm:premlist"),
    ]
    for text, cb in items:
        b.button(text=text, callback_data=cb)
    b.adjust(2)
    return b.as_markup()


PREMIUM_DAYS: tuple[tuple[str, int], ...] = (("7 дней", 7), ("30 дней", 30), ("90 дней", 90),
                                              ("1 год", 365), ("♾ Навсегда", 36500))


def admin_premium_tariff_kb(uid: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in TARIFFS.values():
        if t.price > 0:
            b.button(text=f"{t.emoji} {t.title}", callback_data=f"prem:{uid}:{t.code}")
    b.button(text="❌ Забрать премиум", callback_data=f"premoff:{uid}")
    b.button(text="↩️ В админ-панель", callback_data="adm:menu")
    b.adjust(1)
    return b.as_markup()


def admin_premium_days_kb(uid: int, code: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for label, days in PREMIUM_DAYS:
        b.button(text=label, callback_data=f"premd:{uid}:{code}:{days}")
    b.button(text="↩️ Назад", callback_data=f"premu:{uid}")
    b.adjust(2, 2, 1, 1)
    return b.as_markup()


def admin_back_kb() -> InlineKeyboardMarkup:
    return back_kb("adm:menu", "↩️ В админ-панель")


def admin_ad_kb(cfg: dict) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=f"{'✅ Включена' if cfg['enabled'] else '❌ Выключена'}", callback_data="ad:toggle")
    b.button(text=f"👥 Показ: {'всем' if cfg['mode'] == 'all' else 'только Free'}", callback_data="ad:mode")
    nxt = AD_DURATIONS[(AD_DURATIONS.index(cfg['duration']) + 1) % len(AD_DURATIONS)] \
        if cfg['duration'] in AD_DURATIONS else AD_DURATIONS[0]
    b.button(text=f"⏱ Длительность: {cfg['duration']} с → {nxt} с", callback_data="ad:dur")
    b.button(text="📤 Загрузить баннер", callback_data="ad:upload")
    if cfg["path"]:
        b.button(text="👁 Показать баннер", callback_data="ad:show")
        b.button(text="🗑 Удалить баннер", callback_data="ad:delete")
    b.button(text="↩️ В админ-панель", callback_data="adm:menu")
    b.adjust(2, 1, 1, 2, 1)
    return b.as_markup()


def admin_media_kb(kind: str, files: list[Path]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i, f in enumerate(files[:30]):
        b.button(text=f"🗑 {f.name[:40]}", callback_data=f"{kind}del:{i}")
    b.button(text="📤 Загрузить", callback_data=f"{kind}up")
    b.button(text="↩️ В админ-панель", callback_data="adm:menu")
    b.adjust(1)
    return b.as_markup()


def admin_queue_kb(task_ids: list[int]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for tid in task_ids[:20]:
        b.button(text=f"🛑 Отменить #{tid}", callback_data=f"acancel:{tid}")
    b.button(text="🔄 Обновить", callback_data="adm:queue")
    b.button(text="↩️ В админ-панель", callback_data="adm:menu")
    b.adjust(2)
    return b.as_markup()


def admin_promos_kb(codes: list[str]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for c in codes[:30]:
        b.button(text=f"🗑 {c}", callback_data=f"pdel:{c}"[:64])
    b.button(text="↩️ В админ-панель", callback_data="adm:menu")
    b.adjust(2)
    return b.as_markup()
