"""Админ-панель: статистика, очередь, рассылка, балансы, тарифы, промокоды, баны, реклама, медиатека."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

from app import keyboards as kb
from app import texts
from app.middlewares import AdminFilter
from config import AD_DURATIONS, TARIFFS, Settings
from core.assets import AUDIO_EXT, IMAGE_EXT, VIDEO_EXT, Assets
from core.janitor import Janitor
from core.task_queue import TaskManager
from core.utils import esc, fmt_time, human_size
from database import BalanceError, Database, PromoError

log = logging.getLogger(__name__)
router = Router(name="admin")
router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())

MAX_BOT_DOWNLOAD = 20 * 1024 * 1024
_background: set[asyncio.Task] = set()  # держим ссылки на фоновые рассылки


class Adm(StatesGroup):
    broadcast = State()
    give = State()
    tariff = State()
    promo = State()
    ban = State()
    unban = State()
    lookup = State()
    refund = State()
    upload_ad = State()
    upload_music = State()
    upload_filler = State()
    premium = State()


PROMPTS = {
    "give": (Adm.give, "💰 Отправьте: <code>ID СУММА</code> (сумма может быть отрицательной)"),
    "tariff": (Adm.tariff, "💎 Отправьте: <code>ID ТАРИФ ДНЕЙ</code>\nТарифы: " + ", ".join(TARIFFS)),
    "promo": (Adm.promo, "🎟 Отправьте:\n<code>КОД balance СУММА [ЛИМИТ] [ДНЕЙ_ДЕЙСТВИЯ]</code>\nили\n"
                         "<code>КОД tariff ТАРИФ ДНЕЙ [ЛИМИТ] [ДНЕЙ_ДЕЙСТВИЯ]</code>\n"
                         "ЛИМИТ 0 — без ограничений, ДНЕЙ_ДЕЙСТВИЯ 0 — бессрочно."),
    "ban": (Adm.ban, "🚫 Отправьте ID пользователя для блокировки"),
    "unban": (Adm.unban, "✅ Отправьте ID пользователя для разблокировки"),
    "lookup": (Adm.lookup, "👤 Отправьте ID пользователя"),
    "refund": (Adm.refund, "↩️ Отправьте charge_id платежа Telegram Stars для возврата"),
    "premium": (Adm.premium, "🎁 <b>Выдать премиум</b>\nОтправьте ID пользователя или его @username "
                             "(пользователь должен хотя бы раз запустить бота)."),
    "broadcast": (Adm.broadcast, "📣 Отправьте сообщение для рассылки (текст, фото, видео — любое). "
                                 "Оно будет скопировано всем пользователям."),
}


async def safe_edit(message: Message, text: str, reply_markup=None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await message.answer(text, reply_markup=reply_markup)


# ---------------- главное меню ----------------
@router.message(Command("admin"))
@router.message(F.text == kb.BTN_ADMIN)
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🛠 <b>Админ-панель NYSHORTS</b>", reply_markup=kb.admin_main_kb())


@router.callback_query(F.data == "adm:menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer()
    if cb.message:
        await safe_edit(cb.message, "🛠 <b>Админ-панель NYSHORTS</b>", reply_markup=kb.admin_main_kb())


# ---------------- статистика и очередь ----------------
async def stats_text(db: Database, manager: TaskManager, janitor: Janitor) -> str:
    s = await db.stats()
    usage = await asyncio.to_thread(janitor.usage)
    tariffs = ", ".join(f"{TARIFFS[k].emoji} {TARIFFS[k].title}: {v}" for k, v in s["tariffs"].items() if k in TARIFFS)
    finished = s["done"] + s["failed"]
    success = f"{s['done'] / finished * 100:.0f}%" if finished else "—"
    return (
        "📊 <b>Статистика NYSHORTS</b>\n\n"
        f"👥 Пользователей: <b>{s['users']}</b> (+{s['users_today']} сегодня)\n"
        f"🟢 Активных сегодня: <b>{s['active_today']}</b>  •  🚫 в бане: {s['banned']}\n"
        f"💎 Платных: <b>{s['paid_users']}</b>  •  {tariffs or '—'}\n\n"
        f"🎬 Задач всего: <b>{s['tasks']}</b> (сегодня {s['tasks_today']})\n"
        f"✅ Готово: {s['done']}  •  ❌ Ошибок: {s['failed']}  •  🚫 Отменено: {s['cancelled']}\n"
        f"📈 Успешность: {success}  •  ⏱ Среднее время: {fmt_time(s['avg_time'] or 0)}\n"
        f"⚙️ Сейчас: в работе {len(manager.running)}, в очереди {manager.queue_size}\n"
        f"✂️ Shorts всего: <b>{s['shorts']}</b> (сегодня {s['shorts_today']})\n\n"
        f"⭐ Выручка Stars: <b>{s['stars']}</b> (сегодня {s['stars_today']})\n"
        f"🛒 Покупок тарифов: {s['purchases']}  •  🎟 Активаций промокодов: {s['promo_uses']}\n\n"
        f"💾 Временные файлы: {human_size(usage['tmp'])}  •  кэш: {human_size(usage['cache'])}\n"
        f"💽 Свободно на диске: {human_size(usage['free'])}  •  очищено: {human_size(usage['freed_total'])}\n"
        f"🕐 Аптайм: {fmt_time(time.time() - manager.started_at)}"
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: Database, manager: TaskManager, janitor: Janitor) -> None:
    await message.answer(await stats_text(db, manager, janitor), reply_markup=kb.admin_back_kb())


@router.callback_query(F.data == "adm:stats")
async def cb_stats(cb: CallbackQuery, db: Database, manager: TaskManager, janitor: Janitor) -> None:
    await cb.answer()
    if cb.message:
        await safe_edit(cb.message, await stats_text(db, manager, janitor), reply_markup=kb.admin_back_kb())


@router.callback_query(F.data == "adm:queue")
async def cb_queue(cb: CallbackQuery, db: Database, manager: TaskManager) -> None:
    await cb.answer()
    tasks = await db.active_tasks()
    lines = ["📋 <b>Очередь задач</b>\n"]
    for t in tasks:
        rt = manager.running.get(t["id"])
        if rt:
            p = rt.progress
            lines.append(f"⚙️ #{t['id']} user <code>{t['user_id']}</code> — {int(p.overall() * 100)}% "
                         f"({p.stage}, Shorts {p.clips_done}/{p.clips_total})\n   {esc(t['title'][:50])}")
        else:
            lines.append(f"⏳ #{t['id']} user <code>{t['user_id']}</code> — позиция {manager.position(t['id']) or '?'}"
                         f"\n   {esc(t['title'][:50])}")
    if not tasks:
        lines.append("Очередь пуста ✨")
    if cb.message:
        await safe_edit(cb.message, "\n".join(lines)[:4000], reply_markup=kb.admin_queue_kb([t["id"] for t in tasks]))


@router.callback_query(F.data.startswith("acancel:"))
async def cb_admin_cancel(cb: CallbackQuery, manager: TaskManager) -> None:
    res = await manager.cancel(int(cb.data.split(":")[1]), cb.from_user.id, is_admin=True)
    await cb.answer({"cancelled": "Отменена", "cancelling": "Останавливается…"}.get(res, res), show_alert=False)


@router.callback_query(F.data == "adm:clean")
async def cb_clean(cb: CallbackQuery, janitor: Janitor) -> None:
    freed = await asyncio.to_thread(janitor.clean_once, True)
    await cb.answer(f"Очищено: {human_size(freed)}", show_alert=True)


# ---------------- запросы ввода ----------------
@router.callback_query(F.data.in_({f"adm:{k}" for k in PROMPTS}))
async def cb_prompt(cb: CallbackQuery, state: FSMContext) -> None:
    st, prompt = PROMPTS[cb.data.split(":")[1]]
    await state.set_state(st)
    await cb.answer()
    if cb.message:
        await cb.message.answer(prompt + "\n\n/admin — отмена")


def _ints(text: str) -> list[str]:
    return text.split()


async def do_give(db: Database, bot: Bot, args: list[str]) -> str:
    if len(args) != 2 or not args[0].isdigit() or not re.fullmatch(r"-?\d+", args[1]):
        return "Формат: ID СУММА"
    try:
        new = await db.add_balance(int(args[0]), int(args[1]))
    except BalanceError as e:
        return f"❌ {e}"
    if int(args[1]) > 0:
        try:
            await bot.send_message(int(args[0]), f"🎁 Вам начислено <b>{args[1]} 🪙</b>. Баланс: {new} 🪙")
        except Exception:  # noqa: BLE001
            pass
    return f"✅ Баланс пользователя {args[0]}: {new} 🪙"


async def do_tariff(db: Database, bot: Bot, args: list[str]) -> str:
    if len(args) != 3 or not args[0].isdigit() or args[1] not in TARIFFS or not args[2].isdigit():
        return "Формат: ID ТАРИФ ДНЕЙ (тарифы: " + ", ".join(TARIFFS) + ")"
    try:
        until = await db.set_tariff(int(args[0]), args[1], int(args[2]))
    except BalanceError as e:
        return f"❌ {e}"
    t = TARIFFS[args[1]]
    try:
        await bot.send_message(int(args[0]), f"🎁 Вам выдан тариф {t.emoji} <b>{t.title}</b>"
                                             + (f" до {texts.fmt_date(until)}" if until else ""))
    except Exception:  # noqa: BLE001
        pass
    return f"✅ Тариф {t.title} выдан пользователю {args[0]}" + (f" до {texts.fmt_date(until)}" if until else "")


async def do_promo(db: Database, args: list[str], bot_username: str) -> str:
    try:
        if len(args) >= 3 and args[1] == "balance" and args[2].isdigit():
            uses = int(args[3]) if len(args) > 3 and args[3].isdigit() else 0
            valid = int(args[4]) if len(args) > 4 and args[4].isdigit() else 0
            await db.create_promo(args[0], "balance", amount=int(args[2]), max_uses=uses, valid_days=valid)
        elif len(args) >= 4 and args[1] == "tariff" and args[3].isdigit():
            uses = int(args[4]) if len(args) > 4 and args[4].isdigit() else 0
            valid = int(args[5]) if len(args) > 5 and args[5].isdigit() else 0
            await db.create_promo(args[0], "tariff", tariff=args[2], days=int(args[3]), max_uses=uses,
                                  valid_days=valid)
        else:
            return "Неверный формат. " + PROMPTS["promo"][1]
    except PromoError as e:
        return f"❌ {e}"
    code = args[0].upper()
    link = f"\nСсылка: https://t.me/{bot_username}?start=promo_{code}" if bot_username else ""
    return f"✅ Промокод <code>{esc(code)}</code> создан{link}"


async def do_ban(db: Database, manager: TaskManager, args: list[str], banned: bool) -> str:
    if len(args) != 1 or not args[0].isdigit():
        return "Отправьте числовой ID"
    uid = int(args[0])
    if not await db.set_banned(uid, banned):
        return "Пользователь не найден"
    if banned:
        for t in await db.active_tasks(uid):
            await manager.cancel(t["id"], uid, is_admin=True)
    return f"✅ Пользователь {uid} {'заблокирован' if banned else 'разблокирован'}"


async def do_lookup(db: Database, args: list[str]) -> str:
    if len(args) != 1 or not args[0].isdigit():
        return "Отправьте числовой ID"
    u = await db.get_user(int(args[0]))
    if not u:
        return "Пользователь не найден"
    t = db.effective_tariff(u)
    tasks = await db.user_tasks(u["user_id"], 5)
    tl = "\n".join(f"  {texts.STATUS_EMOJI.get(x['status'], '•')} #{x['id']} {esc(x['title'][:40])}" for x in tasks)
    return (f"👤 <b>{esc(u['first_name'])}</b> @{esc(u['username'] or '—')} (<code>{u['user_id']}</code>)\n"
            f"💎 {t.emoji} {t.title}" + (f" до {texts.fmt_date(u['tariff_until'])}" if t.code != "free" else "") +
            f"\n🪙 Баланс: {u['balance']}\n✂️ Shorts: {u['total_shorts']}\n"
            f"📈 Сегодня видео: {await db.count_today_tasks(u['user_id'])}\n"
            f"🚫 Бан: {'да' if u['banned'] else 'нет'}\n📅 Регистрация: {texts.fmt_date(u['created_at'])}\n"
            f"🕐 Был: {texts.fmt_date(u['last_seen'])}\n\nПоследние задачи:\n{tl or '  —'}")


async def do_refund(db: Database, bot: Bot, args: list[str]) -> str:
    if len(args) != 1:
        return "Отправьте charge_id"
    p = await db.get_payment(args[0])
    if not p:
        return "Платёж не найден"
    if p["refunded"]:
        return "Платёж уже возвращён"
    try:
        await bot.refund_star_payment(user_id=p["user_id"], telegram_payment_charge_id=args[0])
    except TelegramBadRequest as e:
        return f"❌ Telegram отклонил возврат: {esc(e)}"
    await db.mark_refunded(args[0])
    return f"✅ Возвращено {p['amount']} ⭐ пользователю {p['user_id']}, баланс уменьшен"


@router.message(Adm.give, F.text)
async def st_give(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    await message.answer(await do_give(db, bot, message.text.split()), reply_markup=kb.admin_back_kb())


@router.message(Adm.tariff, F.text)
async def st_tariff(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    await message.answer(await do_tariff(db, bot, message.text.split()), reply_markup=kb.admin_back_kb())


@router.message(Adm.promo, F.text)
async def st_promo(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    me = await bot.me()
    await message.answer(await do_promo(db, message.text.split(), me.username or ""), reply_markup=kb.admin_back_kb())


@router.message(Adm.ban, F.text)
async def st_ban(message: Message, state: FSMContext, db: Database, manager: TaskManager) -> None:
    await state.clear()
    await message.answer(await do_ban(db, manager, message.text.split(), True), reply_markup=kb.admin_back_kb())


@router.message(Adm.unban, F.text)
async def st_unban(message: Message, state: FSMContext, db: Database, manager: TaskManager) -> None:
    await state.clear()
    await message.answer(await do_ban(db, manager, message.text.split(), False), reply_markup=kb.admin_back_kb())


@router.message(Adm.lookup, F.text)
async def st_lookup(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await message.answer(await do_lookup(db, message.text.split()), reply_markup=kb.admin_back_kb())


@router.message(Adm.refund, F.text)
async def st_refund(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    await message.answer(await do_refund(db, bot, message.text.split()), reply_markup=kb.admin_back_kb())


# команды-дубли для быстрого доступа
@router.message(Command("give"))
async def cmd_give(message: Message, command: CommandObject, db: Database, bot: Bot) -> None:
    await message.answer(await do_give(db, bot, (command.args or "").split()))


@router.message(Command("settariff"))
async def cmd_settariff(message: Message, command: CommandObject, db: Database, bot: Bot) -> None:
    await message.answer(await do_tariff(db, bot, (command.args or "").split()))


@router.message(Command("newpromo"))
async def cmd_newpromo(message: Message, command: CommandObject, db: Database, bot: Bot) -> None:
    me = await bot.me()
    await message.answer(await do_promo(db, (command.args or "").split(), me.username or ""))


@router.message(Command("delpromo"))
async def cmd_delpromo(message: Message, command: CommandObject, db: Database) -> None:
    code = (command.args or "").strip()
    await message.answer("✅ Удалён" if code and await db.delete_promo(code) else "Промокод не найден")


@router.message(Command("ban"))
async def cmd_ban(message: Message, command: CommandObject, db: Database, manager: TaskManager) -> None:
    await message.answer(await do_ban(db, manager, (command.args or "").split(), True))


@router.message(Command("unban"))
async def cmd_unban(message: Message, command: CommandObject, db: Database, manager: TaskManager) -> None:
    await message.answer(await do_ban(db, manager, (command.args or "").split(), False))


@router.message(Command("user"))
async def cmd_user(message: Message, command: CommandObject, db: Database) -> None:
    await message.answer(await do_lookup(db, (command.args or "").split()))


@router.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, db: Database, bot: Bot) -> None:
    await message.answer(await do_refund(db, bot, (command.args or "").split()))


# ---------------- промокоды ----------------
@router.callback_query(F.data == "adm:promolist")
async def cb_promolist(cb: CallbackQuery, db: Database) -> None:
    await cb.answer()
    promos = await db.list_promos()
    lines = ["📃 <b>Промокоды</b>\n"]
    for p in promos:
        what = f"+{p['amount']} 🪙" if p["kind"] == "balance" else f"{p['tariff']} на {p['days']} дн."
        lim = f"{p['used']}/{p['max_uses'] or '∞'}"
        exp = f", до {texts.fmt_date(p['expires_at'])}" if p["expires_at"] else ""
        lines.append(f"<code>{esc(p['code'])}</code> — {what}, использований {lim}{exp}")
    if not promos:
        lines.append("Промокодов пока нет")
    if cb.message:
        await safe_edit(cb.message, "\n".join(lines)[:4000], reply_markup=kb.admin_promos_kb([p["code"] for p in promos]))


@router.callback_query(F.data.startswith("pdel:"))
async def cb_promo_del(cb: CallbackQuery, db: Database) -> None:
    ok = await db.delete_promo(cb.data.split(":", 1)[1])
    await cb.answer("Удалён" if ok else "Не найден")
    await cb_promolist(cb, db)


# ---------------- рассылка ----------------
async def run_broadcast(bot: Bot, db: Database, admin_id: int, chat_id: int, message_id: int) -> None:
    ids = await db.all_user_ids()
    ok = fail = 0
    for uid in ids:
        while True:
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=chat_id, message_id=message_id)
                ok += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (TelegramForbiddenError, TelegramBadRequest):
                fail += 1
                break
            except Exception:  # noqa: BLE001
                fail += 1
                break
        await asyncio.sleep(0.04)  # ~25 сообщений/с — в рамках лимитов Telegram
    try:
        await bot.send_message(admin_id, f"📣 Рассылка завершена: доставлено {ok}, не доставлено {fail}")
    except Exception:  # noqa: BLE001
        pass


@router.message(Adm.broadcast)
async def st_broadcast(message: Message, state: FSMContext, bot: Bot, db: Database) -> None:
    await state.clear()
    total = len(await db.all_user_ids())
    job = asyncio.create_task(run_broadcast(bot, db, message.from_user.id, message.chat.id, message.message_id))
    _background.add(job)
    job.add_done_callback(_background.discard)
    await message.answer(f"📣 Рассылка запущена на {total} пользователей. Сообщу о результате.",
                         reply_markup=kb.admin_back_kb())


# ---------------- реклама ----------------
async def ad_text(assets: Assets) -> str:
    cfg = await assets.ad_config()
    src = "—"
    if cfg["path"]:
        src = "стандартный баннер NYSHORTS" if cfg["path"] == assets.default_ad else cfg["path"].name
    return ("📺 <b>Рекламный баннер</b>\n\nПолноэкранная вставка в середине каждого Shorts.\n\n"
            f"Статус: {'✅ включена' if cfg['enabled'] else '❌ выключена'}\n"
            f"Показ: {'всем тарифам' if cfg['mode'] == 'all' else 'только тарифам с рекламой (Free)'}\n"
            f"Длительность: {cfg['duration']} с\nФайл: {esc(src)}")


@router.callback_query(F.data == "adm:ad")
async def cb_ad(cb: CallbackQuery, assets: Assets) -> None:
    await cb.answer()
    if cb.message:
        await safe_edit(cb.message, await ad_text(assets), reply_markup=kb.admin_ad_kb(await assets.ad_config()))


@router.callback_query(F.data.startswith("ad:"))
async def cb_ad_action(cb: CallbackQuery, state: FSMContext, db: Database, assets: Assets) -> None:
    action = cb.data.split(":")[1]
    cfg = await assets.ad_config()
    if action == "toggle":
        await db.set_setting("ad_enabled", "0" if cfg["enabled"] else "1")
    elif action == "mode":
        await db.set_setting("ad_mode", "free" if cfg["mode"] == "all" else "all")
    elif action == "dur":
        i = AD_DURATIONS.index(cfg["duration"]) if cfg["duration"] in AD_DURATIONS else -1
        await db.set_setting("ad_duration", AD_DURATIONS[(i + 1) % len(AD_DURATIONS)])
    elif action == "delete":
        await assets.delete_ad()
    elif action == "show":
        await cb.answer()
        if cfg["path"] and cb.message:
            f = FSInputFile(cfg["path"])
            if cfg["path"].suffix.lower() in VIDEO_EXT:
                await cb.message.answer_video(f, caption="Текущий баннер")
            else:
                await cb.message.answer_photo(f, caption="Текущий баннер")
        return
    elif action == "upload":
        await state.set_state(Adm.upload_ad)
        await cb.answer()
        if cb.message:
            await cb.message.answer("📤 Отправьте баннер: фото (лучше 720×1280) или короткое видео/GIF (до 20 МБ).\n"
                                    "/admin — отмена")
        return
    await cb.answer("Готово ✅")
    if cb.message:
        await safe_edit(cb.message, await ad_text(assets), reply_markup=kb.admin_ad_kb(await assets.ad_config()))


def _media_of(message: Message) -> tuple[str, int, str] | None:
    """(file_id, size, ext)"""
    if message.photo:
        p = message.photo[-1]
        return p.file_id, p.file_size or 0, ".jpg"
    if message.video:
        return message.video.file_id, message.video.file_size or 0, ".mp4"
    if message.animation:
        return message.animation.file_id, message.animation.file_size or 0, ".mp4"
    if message.audio:
        name = message.audio.file_name or "track.mp3"
        return message.audio.file_id, message.audio.file_size or 0, Path(name).suffix.lower() or ".mp3"
    if message.voice:
        return message.voice.file_id, message.voice.file_size or 0, ".ogg"
    if message.document:
        name = message.document.file_name or "file"
        return message.document.file_id, message.document.file_size or 0, Path(name).suffix.lower()
    return None


def _safe_name(message: Message, ext: str) -> str:
    raw = ""
    if message.audio and message.audio.file_name:
        raw = Path(message.audio.file_name).stem
    elif message.document and message.document.file_name:
        raw = Path(message.document.file_name).stem
    elif message.video and message.video.file_name:
        raw = Path(message.video.file_name).stem
    raw = re.sub(r"[^\w\-]+", "_", raw, flags=re.UNICODE).strip("_")[:40] or "file"
    return f"{raw}_{int(time.time())}{ext}"


async def _download(message: Message, bot: Bot, settings: Settings, allowed: set[str], folder: Path) -> Path | None:
    media = _media_of(message)
    if media is None:
        await message.answer("Отправьте файл нужного типа или /admin для отмены.")
        return None
    file_id, size, ext = media
    if ext not in allowed:
        await message.answer("❌ Неподдерживаемый формат. Допустимо: " + ", ".join(sorted(allowed)))
        return None
    if size > MAX_BOT_DOWNLOAD and not settings.bot_api_server:
        await message.answer("❌ Файл больше 20 МБ (ограничение Bot API). Сожмите файл или подключите локальный Bot API.")
        return None
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / _safe_name(message, ext)
    await bot.download(file_id, destination=dest)
    return dest


@router.message(Adm.upload_ad)
async def st_upload_ad(message: Message, state: FSMContext, bot: Bot, settings: Settings, assets: Assets) -> None:
    dest = await _download(message, bot, settings, IMAGE_EXT | VIDEO_EXT, settings.ad_dir)
    if dest is None:
        return
    await assets.save_ad(dest)
    await state.clear()
    await message.answer("✅ Баннер сохранён и будет вставляться в середину Shorts.",
                         reply_markup=kb.admin_ad_kb(await assets.ad_config()))


# ---------------- музыка и залипалки ----------------
def _media_menu_text(kind: str, files: list[Path]) -> str:
    title = "🎵 <b>Библиотека музыки</b>" if kind == "mus" else "🌀 <b>Залипалки</b>"
    hint = ("Случайный трек подмешивается фоном к каждому Shorts. Если библиотека пуста — используется "
            "встроенный синтезированный трек.") if kind == "mus" else \
        ("Случайное видео ставится в нижнюю треть кадра. Если файлов нет — используется "
         "процедурная анимация «Жизнь».")
    lines = [title, "", hint, ""]
    lines += [f"• {esc(f.name)} ({human_size(f.stat().st_size)})" for f in files[:30]] or ["Файлов пока нет"]
    return "\n".join(lines)


@router.callback_query(F.data.in_({"adm:music", "adm:fillers"}))
async def cb_media(cb: CallbackQuery, assets: Assets) -> None:
    await cb.answer()
    kind = "mus" if cb.data == "adm:music" else "fil"
    files = assets.list_music() if kind == "mus" else assets.list_fillers()
    if cb.message:
        await safe_edit(cb.message, _media_menu_text(kind, files), reply_markup=kb.admin_media_kb(kind, files))


@router.callback_query(F.data.in_({"musup", "filup"}))
async def cb_media_upload(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    if cb.data == "musup":
        await state.set_state(Adm.upload_music)
        text = "🎵 Отправьте аудиофайл (MP3/M4A/OGG/WAV, до 20 МБ). /admin — отмена"
    else:
        await state.set_state(Adm.upload_filler)
        text = "🌀 Отправьте видео-залипалку (MP4, до 20 МБ; лучше вертикальное или квадратное). /admin — отмена"
    if cb.message:
        await cb.message.answer(text)


@router.callback_query(F.data.regexp(r"^(mus|fil)del:\d+$"))
async def cb_media_delete(cb: CallbackQuery, assets: Assets) -> None:
    kind, idx = cb.data.split("del:")
    files = assets.list_music() if kind == "mus" else assets.list_fillers()
    i = int(idx)
    if 0 <= i < len(files):
        files[i].unlink(missing_ok=True)
        await cb.answer("Удалено 🗑")
    else:
        await cb.answer("Файл не найден")
    files = assets.list_music() if kind == "mus" else assets.list_fillers()
    if cb.message:
        await safe_edit(cb.message, _media_menu_text(kind, files), reply_markup=kb.admin_media_kb(kind, files))


@router.message(Adm.upload_music)
async def st_upload_music(message: Message, state: FSMContext, bot: Bot, settings: Settings, assets: Assets) -> None:
    dest = await _download(message, bot, settings, AUDIO_EXT, settings.music_dir)
    if dest is None:
        return
    await state.clear()
    files = assets.list_music()
    await message.answer(f"✅ Трек «{esc(dest.name)}» добавлен.", reply_markup=kb.admin_media_kb("mus", files))


@router.message(Adm.upload_filler)
async def st_upload_filler(message: Message, state: FSMContext, bot: Bot, settings: Settings, assets: Assets) -> None:
    dest = await _download(message, bot, settings, VIDEO_EXT, settings.fillers_dir)
    if dest is None:
        return
    await state.clear()
    files = assets.list_fillers()
    await message.answer(f"✅ Залипалка «{esc(dest.name)}» добавлена.", reply_markup=kb.admin_media_kb("fil", files))


# ---------------- 🎁 премиум друзьям: выдача/снятие тарифа в пару кликов ----------------
async def _premium_card(db: Database, uid: int) -> str | None:
    u = await db.get_user(uid)
    if not u:
        return None
    t = db.effective_tariff(u)
    until = ""
    if t.code != "free":
        until = " — навсегда" if u["tariff_until"] - time.time() > 50 * 365 * 86400 else \
            f" до {texts.fmt_date(u['tariff_until'])}"
    return (f"🎁 <b>Премиум для пользователя</b>\n\n👤 {esc(u['first_name'] or '—')} @{esc(u['username'] or '—')} "
            f"(<code>{u['user_id']}</code>)\n💎 Сейчас: {t.emoji} {t.title}{until}\n\n"
            f"Выберите тариф, который выдать бесплатно:")


@router.message(Adm.premium, F.text)
async def st_premium(message: Message, state: FSMContext, db: Database) -> None:
    u = await db.find_user(message.text or "")
    if not u:
        await message.answer("❌ Пользователь не найден. Он должен хотя бы раз нажать /start в боте. "
                             "Отправьте ID или @username ещё раз, либо /admin — отмена.")
        return
    await state.clear()
    card = await _premium_card(db, u["user_id"])
    await message.answer(card or "Пользователь не найден", reply_markup=kb.admin_premium_tariff_kb(u["user_id"]))


@router.callback_query(F.data.startswith("premu:"))
async def cb_prem_user(cb: CallbackQuery, db: Database) -> None:
    uid = int(cb.data.split(":")[1])
    await cb.answer()
    card = await _premium_card(db, uid)
    if cb.message and card:
        await safe_edit(cb.message, card, reply_markup=kb.admin_premium_tariff_kb(uid))


@router.callback_query(F.data.startswith("prem:"))
async def cb_prem_tariff(cb: CallbackQuery) -> None:
    _, uid, code = cb.data.split(":")
    t = TARIFFS.get(code)
    await cb.answer()
    if cb.message and t:
        await safe_edit(cb.message, f"🎁 Тариф {t.emoji} <b>{t.title}</b> для <code>{uid}</code>.\nНа какой срок?",
                        reply_markup=kb.admin_premium_days_kb(int(uid), code))


@router.callback_query(F.data.startswith("premd:"))
async def cb_prem_days(cb: CallbackQuery, db: Database, bot: Bot) -> None:
    _, uid_s, code, days_s = cb.data.split(":")
    uid, days = int(uid_s), int(days_s)
    t = TARIFFS.get(code)
    if t is None:
        await cb.answer("Неизвестный тариф", show_alert=True)
        return
    # выдача поверх другого тарифа: начинаем с нуля, чтобы не смешивать сроки разных тарифов
    u = await db.get_user(uid)
    if u and u["tariff"] != code:
        await db.set_tariff(uid, "free", 0)
    try:
        until = await db.set_tariff(uid, code, days)
    except BalanceError as e:
        await cb.answer(str(e), show_alert=True)
        return
    forever = days >= 36500
    term = "навсегда ♾" if forever else f"до {texts.fmt_date(until)}"
    perks = "\n".join(f"  • {p}" for p in t.perks)
    try:
        await bot.send_message(uid, f"🎁 <b>Вам подарен тариф {t.emoji} {t.title}</b> — {term}!\n\n"
                                    f"Ваши привилегии:\n{perks}\n\n👉 Отправьте ссылку на YouTube-видео!")
        delivered = "пользователь уведомлён ✅"
    except Exception:  # noqa: BLE001
        delivered = "уведомление не доставлено (бот заблокирован?)"
    await cb.answer("Выдано 🎉")
    log.info("Админ %s выдал %s пользователю %s на %s дн.", cb.from_user.id, code, uid, days)
    if cb.message:
        await safe_edit(cb.message, f"✅ Тариф {t.emoji} <b>{t.title}</b> выдан <code>{uid}</code> {term}\n{delivered}",
                        reply_markup=kb.admin_premium_tariff_kb(uid))


@router.callback_query(F.data.startswith("premoff:"))
async def cb_prem_off(cb: CallbackQuery, db: Database, bot: Bot) -> None:
    uid = int(cb.data.split(":")[1])
    await db.set_tariff(uid, "free", 0)
    try:
        await bot.send_message(uid, "ℹ️ Ваш премиум-тариф отключён администратором. Текущий тариф: 🆓 Free.")
    except Exception:  # noqa: BLE001
        pass
    await cb.answer("Премиум снят")
    card = await _premium_card(db, uid)
    if cb.message and card:
        await safe_edit(cb.message, card, reply_markup=kb.admin_premium_tariff_kb(uid))


@router.callback_query(F.data == "adm:premlist")
async def cb_premlist(cb: CallbackQuery, db: Database) -> None:
    await cb.answer()
    users = await db.premium_users(50)
    if not users:
        text = "👑 Премиум-пользователей пока нет."
    else:
        lines = ["👑 <b>Премиум-пользователи</b> (до 50)\n"]
        for u in users:
            t = TARIFFS.get(u["tariff"], TARIFFS["free"])
            term = "♾" if u["tariff_until"] - time.time() > 50 * 365 * 86400 else texts.fmt_date(u["tariff_until"])
            lines.append(f"{t.emoji} <code>{u['user_id']}</code> @{esc(u['username'] or '—')} — {t.title}, {term}")
        lines.append("\nЧтобы изменить: 🎁 Выдать премиум → ID.")
        text = "\n".join(lines)
    if cb.message:
        await safe_edit(cb.message, text, reply_markup=kb.admin_back_kb())
