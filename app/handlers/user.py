"""Пользовательские сценарии: ссылка → карточка → задача, профиль, тарифы, промокоды, настройки."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app import keyboards as kb
from app import texts
from config import CLIP_LENGTHS, TARIFFS, Settings
from core import downloader
from core.assets import AUDIO_EXT, Assets
from core.task_queue import LimitError, TaskManager
from core.utils import UserFacingError, esc
from database import BalanceError, Database, PromoError

log = logging.getLogger(__name__)
router = Router(name="user")
# Ввод в FSM-состояниях проверяется раньше кнопок меню (роутер подключается первым)
state_router = Router(name="user_states")

MAX_BOT_DOWNLOAD = 20 * 1024 * 1024  # лимит getFile для облачного Bot API


class Flow(StatesGroup):
    confirm = State()
    promo = State()
    own_music = State()
    own_banner = State()


async def safe_edit(message: Message, text: str, reply_markup=None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await message.answer(text, reply_markup=reply_markup)


# ---------------- старт и меню ----------------
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, db: Database,
                    db_user: dict, is_admin: bool) -> None:
    await state.clear()
    await message.answer(texts.welcome(message.from_user.first_name if message.from_user else ""),
                         reply_markup=kb.main_menu(is_admin))
    # Витрина привилегий с кнопками оплаты звёздами — тариф выдаётся автоматически после оплаты
    tariff = db.effective_tariff(db_user)
    await message.answer(texts.privileges_text(tariff), reply_markup=kb.tariffs_kb(tariff, with_balance=False))
    if command.args and command.args.lower().startswith("promo_"):
        await redeem(message, db, db_user["user_id"], command.args[6:])


@router.message(Command("help"))
@router.message(F.text == kb.BTN_HELP)
async def cmd_help(message: Message) -> None:
    await message.answer(texts.HELP)


@router.message(F.text == kb.BTN_CREATE)
async def btn_create(message: Message) -> None:
    await message.answer("🔗 Отправьте ссылку на YouTube-видео — например:\n"
                         "<code>https://www.youtube.com/watch?v=dQw4w9WgXcQ</code>")


@router.callback_query(F.data == "menu:create")
async def cb_create(cb: CallbackQuery) -> None:
    await cb.answer()
    if cb.message:
        await cb.message.answer("🔗 Отправьте ссылку на YouTube-видео.")


# ---------------- ссылка → карточка ----------------
@router.message(F.text.func(lambda t: downloader.extract_url(t) is not None))
async def on_link(message: Message, state: FSMContext, db: Database, db_user: dict, manager: TaskManager,
                  settings: Settings) -> None:
    parsed = downloader.extract_url(message.text)
    assert parsed is not None
    url, _vid = parsed
    tariff = db.effective_tariff(db_user)
    try:
        await manager.check_limits(db_user, tariff)
    except LimitError as e:
        await message.answer(f"⚠️ {esc(e)}", reply_markup=kb.tariffs_kb(tariff))
        return
    wait = await message.answer("🔎 Получаю информацию о видео…")
    try:
        info = await asyncio.wait_for(downloader.fetch_info(url), timeout=90)
    except UserFacingError as e:
        await safe_edit(wait, f"❌ {esc(e)}")
        return
    except asyncio.TimeoutError:
        await safe_edit(wait, "⌛ YouTube долго не отвечает. Попробуйте ещё раз через минуту.")
        return
    except Exception:  # noqa: BLE001
        log.exception("fetch_info failed for %s", url)
        await safe_edit(wait, "❌ Не удалось получить информацию о видео. Попробуйте позже.")
        return
    is_admin = db_user["user_id"] in settings.admin_ids
    if info["is_live"]:
        await safe_edit(wait, "📡 Это идущая трансляция. Отправьте ссылку после её окончания.")
        return
    if info["duration"] > tariff.max_source_minutes * 60 and not is_admin:
        await safe_edit(wait, f"⚠️ Видео длиннее {tariff.max_source_minutes} мин — это ограничение тарифа "
                              f"{tariff.emoji} {tariff.title}.", reply_markup=kb.tariffs_kb(tariff))
        return
    clip_len = int(db_user["clip_len"]) if int(db_user["clip_len"]) in CLIP_LENGTHS else 30
    card = {k: info[k] for k in ("id", "title", "duration", "is_live", "uploader")}
    await state.set_state(Flow.confirm)
    await state.update_data(url=url, info=card, clip_len=clip_len, card_id=wait.message_id)
    await safe_edit(wait, texts.video_card(card, clip_len, tariff), reply_markup=kb.video_card_kb(clip_len))


async def _card_data(cb: CallbackQuery, state: FSMContext) -> dict | None:
    data = await state.get_data()
    if not data.get("info") or (cb.message and data.get("card_id") != cb.message.message_id):
        await cb.answer("Эта карточка устарела — отправьте ссылку ещё раз", show_alert=True)
        return None
    return data


@router.callback_query(F.data.startswith("len:"))
async def cb_len(cb: CallbackQuery, state: FSMContext, db: Database, db_user: dict) -> None:
    data = await _card_data(cb, state)
    if data is None or cb.message is None:
        return
    n = int(cb.data.split(":")[1])
    if n not in CLIP_LENGTHS:
        await cb.answer()
        return
    await state.update_data(clip_len=n)
    await cb.answer(f"Длина: {n} с")
    await safe_edit(cb.message, texts.video_card(data["info"], n, db.effective_tariff(db_user)),
                    reply_markup=kb.video_card_kb(n))


@router.callback_query(F.data == "drop")
async def cb_drop(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer("Отменено")
    if cb.message:
        await safe_edit(cb.message, "✖️ Отменено. Отправьте другую ссылку, когда будете готовы.")


@router.callback_query(F.data == "go")
async def cb_go(cb: CallbackQuery, state: FSMContext, db: Database, manager: TaskManager) -> None:
    data = await _card_data(cb, state)
    if data is None or cb.message is None:
        return
    user = await db.get_user(cb.from_user.id)
    assert user is not None
    tariff = db.effective_tariff(user)
    options = {"subs": user["subs"], "music": user["music"], "filler": user["filler"], "framing": user["framing"]}
    try:
        task_id = await manager.submit(user, tariff, cb.message.chat.id, data["url"], data["info"],
                                       int(data["clip_len"]), options, message_id=cb.message.message_id)
    except LimitError as e:
        await cb.answer(str(e)[:190], show_alert=True)
        return
    await state.clear()
    await cb.answer("Задача создана 🚀")
    pos = manager.position(task_id)
    await safe_edit(cb.message,
                    f"⏳ Задача #{task_id} «{esc(data['info']['title'])}» в очереди.\nПозиция: <b>{pos or 1}</b>\n\n"
                    "Я пришлю каждый Shorts, как только он будет готов.",
                    reply_markup=kb.cancel_task_kb(task_id))


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel(cb: CallbackQuery, manager: TaskManager, is_admin: bool) -> None:
    task_id = int(cb.data.split(":")[1])
    res = await manager.cancel(task_id, cb.from_user.id, is_admin)
    answers = {"cancelled": "Задача отменена", "cancelling": "Останавливаю задачу…",
               "not_found": "Задача не найдена", "forbidden": "Это не ваша задача",
               "finished": "Задача уже завершена"}
    await cb.answer(answers.get(res, res), show_alert=res in ("forbidden", "not_found"))


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, manager: TaskManager, db_user: dict) -> None:
    await state.clear()
    n = await manager.cancel_user_tasks(db_user["user_id"])
    await message.answer(f"🛑 Отменено задач: {n}" if n else "Активных задач нет. Ввод сброшен.")


# ---------------- профиль, задачи ----------------
async def show_profile(target: Message, db: Database, user_id: int, edit: bool = False) -> None:
    user = await db.get_user(user_id)
    assert user is not None
    tariff = db.effective_tariff(user)
    text = texts.profile_text(user, tariff, await db.count_today_tasks(user_id))
    if edit:
        await safe_edit(target, text, reply_markup=kb.profile_kb())
    else:
        await target.answer(text, reply_markup=kb.profile_kb())


@router.message(Command("profile"))
@router.message(F.text == kb.BTN_PROFILE)
async def cmd_profile(message: Message, db: Database, db_user: dict) -> None:
    await show_profile(message, db, db_user["user_id"])


@router.callback_query(F.data == "menu:profile")
async def cb_profile(cb: CallbackQuery, db: Database) -> None:
    await cb.answer()
    if cb.message:
        await show_profile(cb.message, db, cb.from_user.id, edit=True)


@router.message(Command("tasks"))
@router.message(F.text == kb.BTN_TASKS)
async def cmd_tasks(message: Message, db: Database, db_user: dict, manager: TaskManager) -> None:
    tasks = await db.user_tasks(db_user["user_id"], 10)
    positions = {t["id"]: manager.position(t["id"]) for t in tasks}
    await message.answer(texts.tasks_text(tasks, positions), reply_markup=kb.tasks_kb(tasks))


# ---------------- тарифы и баланс ----------------
async def show_tariffs(target: Message, db: Database, user_id: int, edit: bool = False) -> None:
    user = await db.get_user(user_id)
    assert user is not None
    tariff = db.effective_tariff(user)
    text = texts.tariffs_text(tariff, user)
    if edit:
        await safe_edit(target, text, reply_markup=kb.tariffs_kb(tariff))
    else:
        await target.answer(text, reply_markup=kb.tariffs_kb(tariff))


@router.message(Command("tariffs"))
@router.message(F.text == kb.BTN_TARIFFS)
async def cmd_tariffs(message: Message, db: Database, db_user: dict) -> None:
    await show_tariffs(message, db, db_user["user_id"])


@router.callback_query(F.data == "menu:tariffs")
async def cb_tariffs(cb: CallbackQuery, db: Database) -> None:
    await cb.answer()
    if cb.message:
        await show_tariffs(cb.message, db, cb.from_user.id, edit=True)


@router.callback_query(F.data == "menu:tariffs_balance")
async def cb_tariffs_balance(cb: CallbackQuery, db: Database) -> None:
    await cb.answer()
    user = await db.get_user(cb.from_user.id)
    if user is None or cb.message is None:
        return
    await safe_edit(cb.message, f"🪙 Оплата тарифа с баланса бота.\nВаш баланс: <b>{user['balance']} 🪙</b> "
                                f"(1 ⭐ = 1 🪙)", reply_markup=kb.tariffs_balance_kb(db.effective_tariff(user)))


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery, db: Database) -> None:
    code = cb.data.split(":")[1]
    t = TARIFFS.get(code)
    if not t or t.price <= 0 or cb.message is None:
        await cb.answer("Тариф недоступен", show_alert=True)
        return
    user = await db.get_user(cb.from_user.id)
    assert user is not None
    await cb.answer()
    await safe_edit(cb.message, f"{texts.tariff_line(t)}\n\nСтоимость: <b>{t.price} 🪙</b> на {t.days} дн.\n"
                                f"Ваш баланс: <b>{user['balance']} 🪙</b>\n\nПодтвердить покупку?",
                    reply_markup=kb.buy_confirm_kb(code))


@router.callback_query(F.data.startswith("buyok:"))
async def cb_buy_ok(cb: CallbackQuery, db: Database) -> None:
    code = cb.data.split(":")[1]
    try:
        res = await db.buy_tariff(cb.from_user.id, code)
    except BalanceError as e:
        await cb.answer(str(e), show_alert=True)
        if cb.message:
            await cb.message.answer("💰 Пополните баланс через Telegram Stars:", reply_markup=kb.topup_kb())
        return
    t = TARIFFS[code]
    await cb.answer("Тариф активирован 🎉")
    if cb.message:
        await safe_edit(cb.message, f"🎉 Тариф {t.emoji} <b>{t.title}</b> активирован до "
                                    f"<b>{texts.fmt_date(res['until'])}</b>.\nОстаток: {res['balance']} 🪙",
                        reply_markup=kb.back_kb())


@router.message(Command("balance"))
@router.message(F.text == kb.BTN_BALANCE)
async def cmd_balance(message: Message, db: Database, db_user: dict) -> None:
    user = await db.get_user(db_user["user_id"])
    assert user is not None
    await message.answer(f"🪙 Ваш баланс: <b>{user['balance']}</b> монет\n\n"
                         "Пополнение через Telegram Stars: 1 ⭐ = 1 🪙. Выберите сумму:", reply_markup=kb.topup_kb())


@router.callback_query(F.data == "menu:topup")
async def cb_topup_menu(cb: CallbackQuery) -> None:
    await cb.answer()
    if cb.message:
        await cb.message.answer("💰 Выберите сумму пополнения (1 ⭐ = 1 🪙):", reply_markup=kb.topup_kb())


# ---------------- промокоды ----------------
async def redeem(message: Message, db: Database, user_id: int, code: str) -> None:
    try:
        res = await db.redeem_promo(user_id, code)
    except PromoError as e:
        await message.answer(f"❌ {esc(e)}")
        return
    if res["kind"] == "balance":
        await message.answer(f"🎉 Промокод активирован: +<b>{res['amount']} 🪙</b> на баланс!")
    else:
        t = TARIFFS[res["tariff"]]
        await message.answer(f"🎉 Промокод активирован: тариф {t.emoji} <b>{t.title}</b> на {res['days']} дн. "
                             f"(до {texts.fmt_date(res['until'])})")


@router.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject, state: FSMContext, db: Database, db_user: dict) -> None:
    if command.args:
        await redeem(message, db, db_user["user_id"], command.args.split()[0])
        return
    await state.set_state(Flow.promo)
    await message.answer("🎟 Введите промокод:", reply_markup=kb.back_kb("promo:cancel", "✖️ Отмена"))


@router.message(F.text == kb.BTN_PROMO)
async def btn_promo(message: Message, state: FSMContext) -> None:
    await state.set_state(Flow.promo)
    await message.answer("🎟 Введите промокод:", reply_markup=kb.back_kb("promo:cancel", "✖️ Отмена"))


@router.callback_query(F.data == "menu:promo")
async def cb_promo(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Flow.promo)
    await cb.answer()
    if cb.message:
        await cb.message.answer("🎟 Введите промокод:", reply_markup=kb.back_kb("promo:cancel", "✖️ Отмена"))


@router.callback_query(F.data == "promo:cancel")
async def cb_promo_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer("Отменено")
    if cb.message:
        await safe_edit(cb.message, "✖️ Ввод промокода отменён.")


@state_router.message(Flow.promo, F.text)
async def on_promo_code(message: Message, state: FSMContext, db: Database, db_user: dict) -> None:
    if message.text.startswith("/") or message.text in kb.MENU_BUTTONS:
        await state.clear()
        await message.answer("Ввод промокода отменён. Нажмите кнопку ещё раз.")
        return
    await state.clear()
    await redeem(message, db, db_user["user_id"], message.text.strip().split()[0])


# ---------------- настройки ----------------
async def show_settings(target: Message, db: Database, assets: Assets, user_id: int, edit: bool = False) -> None:
    user = await db.get_user(user_id)
    assert user is not None
    tariff = db.effective_tariff(user)
    text = texts.settings_text(user, tariff, len(assets.list_music()))
    markup = kb.settings_kb(user, tariff)
    if edit:
        await safe_edit(target, text, reply_markup=markup)
    else:
        await target.answer(text, reply_markup=markup)


@router.message(Command("settings"))
@router.message(F.text == kb.BTN_SETTINGS)
async def cmd_settings(message: Message, db: Database, assets: Assets, db_user: dict) -> None:
    await show_settings(message, db, assets, db_user["user_id"])


@router.callback_query(F.data == "menu:settings")
async def cb_settings_menu(cb: CallbackQuery, db: Database, assets: Assets) -> None:
    await cb.answer()
    if cb.message:
        await show_settings(cb.message, db, assets, cb.from_user.id, edit=True)


@router.callback_query(F.data.startswith("set:"))
async def cb_setting(cb: CallbackQuery, state: FSMContext, db: Database, assets: Assets, settings: Settings) -> None:
    key = cb.data.split(":")[1]
    user = await db.get_user(cb.from_user.id)
    if user is None or cb.message is None:
        await cb.answer()
        return
    tariff = db.effective_tariff(user)
    if key in ("subs", "music", "filler", "notify"):
        await db.update_user(user["user_id"], **{key: 0 if user[key] else 1})
    elif key == "frame":
        await db.update_user(user["user_id"], framing="blur" if user["framing"] == "crop" else "crop")
    elif key == "len":
        cur = int(user["clip_len"])
        nxt = CLIP_LENGTHS[(CLIP_LENGTHS.index(cur) + 1) % len(CLIP_LENGTHS)] if cur in CLIP_LENGTHS else 30
        await db.update_user(user["user_id"], clip_len=nxt)
    elif key == "mymusic":
        if not tariff.own_music:
            await cb.answer("Своя музыка доступна на тарифах «Безлимит + Баннер» и VIP", show_alert=True)
            return
        await state.set_state(Flow.own_music)
        await cb.answer()
        await cb.message.answer("🎵 Отправьте аудиофайл (MP3/M4A/OGG/WAV, до 20 МБ). "
                                "Он будет звучать фоном во всех ваших Shorts.",
                                reply_markup=kb.back_kb("music:cancel", "✖️ Отмена"))
        return
    elif key == "mybanner":
        if not tariff.own_banner:
            await cb.answer("Свой баннер доступен на тарифах «Безлимит + Баннер» (100 ⭐) и VIP (150 ⭐)",
                            show_alert=True)
            await cb.message.answer(texts.privileges_text(tariff), reply_markup=kb.tariffs_kb(tariff))
            return
        await state.set_state(Flow.own_banner)
        await cb.answer()
        await cb.message.answer(
            f"📺 Отправьте рекламный баннер: картинку (JPG/PNG), видео или GIF до 20 МБ.\n"
            f"Он появится на весь экран ровно в середине каждого ролика на {settings.user_banner_seconds} с. "
            f"Лучший формат — вертикальный 720×1280.",
            reply_markup=kb.back_kb("banner:cancel", "✖️ Отмена"))
        return
    elif key == "banner":
        await db.update_user(user["user_id"], banner_on=0 if user.get("banner_on", 1) else 1)
    elif key == "delbanner":
        if user.get("own_banner"):
            Path(user["own_banner"]).unlink(missing_ok=True)
        await db.update_user(user["user_id"], own_banner="")
    elif key == "delmusic":
        if user["own_music"]:
            Path(user["own_music"]).unlink(missing_ok=True)
        await db.update_user(user["user_id"], own_music="")
    await cb.answer("Сохранено ✅")
    await show_settings(cb.message, db, assets, user["user_id"], edit=True)


@router.callback_query(F.data == "music:cancel")
async def cb_music_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer("Отменено")
    if cb.message:
        await safe_edit(cb.message, "✖️ Загрузка музыки отменена.")


@router.callback_query(F.data == "banner:cancel")
async def cb_banner_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.answer("Отменено")
    if cb.message:
        await safe_edit(cb.message, "✖️ Загрузка баннера отменена.")


BANNER_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
BANNER_VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".gif"}


@state_router.message(Flow.own_banner, F.photo | F.video | F.animation | F.document)
async def on_own_banner(message: Message, state: FSMContext, bot: Bot, db: Database, settings: Settings,
                        db_user: dict) -> None:
    if message.photo:
        media, ext = message.photo[-1], ".jpg"          # самое большое разрешение
    elif message.video:
        media, ext = message.video, ".mp4"
    elif message.animation:
        media, ext = message.animation, ".mp4"          # Telegram хранит GIF как MP4
    else:
        media = message.document
        assert media is not None
        ext = Path(media.file_name or "").suffix.lower()
        mime = media.mime_type or ""
        if ext not in BANNER_IMAGE_EXT | BANNER_VIDEO_EXT:
            if mime.startswith("image/"):
                ext = ".png"
            elif mime.startswith("video/"):
                ext = ".mp4"
            else:
                await message.answer("❌ Нужна картинка, видео или GIF.")
                return
    if (media.file_size or 0) > MAX_BOT_DOWNLOAD and not settings.bot_api_server:
        await message.answer("❌ Файл больше 20 МБ. Отправьте файл поменьше.")
        return
    settings.user_banner_dir.mkdir(parents=True, exist_ok=True)
    for old in settings.user_banner_dir.glob(f"{db_user['user_id']}.*"):
        old.unlink(missing_ok=True)
    dest = settings.user_banner_dir / f"{db_user['user_id']}{ext}"
    await bot.download(media.file_id, destination=dest)
    await db.update_user(db_user["user_id"], own_banner=str(dest), banner_on=1)
    await state.clear()
    tariff = db.effective_tariff(db_user)
    note = "" if tariff.own_banner else "\nℹ️ Баннер будет показываться, пока активен тариф со своим баннером."
    await message.answer(f"✅ Баннер сохранён. Он будет показан на весь экран в середине каждого ролика "
                         f"на {settings.user_banner_seconds} с.{note}")


@state_router.message(Flow.own_banner)
async def on_own_banner_wrong(message: Message, state: FSMContext) -> None:
    if message.text and (message.text.startswith("/") or message.text in kb.MENU_BUTTONS):
        await state.clear()
        await message.answer("Загрузка баннера отменена. Повторите команду или нажмите кнопку ещё раз.")
        return
    await message.answer("Пришлите картинку, видео или GIF — или нажмите «✖️ Отмена».")


@state_router.message(Flow.own_music, F.audio | F.voice | F.document)
async def on_own_music(message: Message, state: FSMContext, bot: Bot, db: Database, settings: Settings,
                       db_user: dict) -> None:
    media = message.audio or message.voice or message.document
    assert media is not None
    name = getattr(media, "file_name", None) or "track.ogg"
    ext = Path(name).suffix.lower() or ".ogg"
    if message.document and ext not in AUDIO_EXT:
        await message.answer("❌ Это не аудиофайл. Поддерживаются: " + ", ".join(sorted(AUDIO_EXT)))
        return
    if (media.file_size or 0) > MAX_BOT_DOWNLOAD and not settings.bot_api_server:
        await message.answer("❌ Файл больше 20 МБ. Отправьте файл поменьше.")
        return
    if ext not in AUDIO_EXT:
        ext = ".ogg"
    settings.user_music_dir.mkdir(parents=True, exist_ok=True)
    for old in settings.user_music_dir.glob(f"{db_user['user_id']}.*"):
        old.unlink(missing_ok=True)
    dest = settings.user_music_dir / f"{db_user['user_id']}{ext}"
    await bot.download(media.file_id, destination=dest)
    await db.update_user(db_user["user_id"], own_music=str(dest), music=1)
    await state.clear()
    await message.answer("✅ Музыка сохранена и будет использоваться в ваших Shorts.")


@state_router.message(Flow.own_music)
async def on_own_music_wrong(message: Message, state: FSMContext) -> None:
    if message.text and (message.text.startswith("/") or message.text in kb.MENU_BUTTONS):
        await state.clear()
        await message.answer("Загрузка музыки отменена. Повторите команду или нажмите кнопку ещё раз.")
        return
    await message.answer("Пришлите аудиофайл или нажмите «✖️ Отмена».")


@router.message(Flow.confirm, F.text)
async def on_confirm_text(message: Message) -> None:
    await message.answer("Нажмите «🚀 Создать Shorts» в карточке видео или отправьте другую ссылку.")


@router.message(StateFilter(None), F.text)
async def fallback(message: Message) -> None:
    if message.text.startswith("/"):
        await message.answer("Неизвестная команда. Список команд — /help")
        return
    await message.answer("🤔 Не вижу ссылки на YouTube. Отправьте ссылку вида\n"
                         "<code>https://youtu.be/XXXXXXXXXXX</code>")
