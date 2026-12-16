"""NYSHORTS — Telegram-бот для автоматической нарезки YouTube-видео в Shorts.

Запуск:  python bot.py
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import signal
import sys
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, Update
from aiohttp import web

from app.handlers import admin, errors, payments, user
from app.middlewares import ThrottlingMiddleware, UserMiddleware
from app.notifier import BotNotifier
from config import Settings, load_settings
from core import downloader
from core import ffmpeg as ff
from core.assets import Assets
from core.janitor import Janitor
from core.pipeline import Pipeline
from core.scheduler import Scheduler
from core.task_queue import TaskManager
from core.transcriber import Transcriber
from database import Database

log = logging.getLogger("nyshorts")

USER_COMMANDS = [
    BotCommand(command="start", description="🏠 Главное меню"),
    BotCommand(command="profile", description="👤 Профиль"),
    BotCommand(command="tariffs", description="💎 Тарифы"),
    BotCommand(command="balance", description="💰 Баланс и пополнение"),
    BotCommand(command="promo", description="🎟 Активировать промокод"),
    BotCommand(command="settings", description="⚙️ Настройки монтажа"),
    BotCommand(command="tasks", description="📋 Мои задачи"),
    BotCommand(command="cancel", description="🛑 Отменить мои задачи"),
    BotCommand(command="help", description="❓ Помощь"),
    BotCommand(command="paysupport", description="💬 Поддержка по оплате"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand(command="admin", description="🛠 Админ-панель"),
    BotCommand(command="stats", description="📊 Статистика"),
]


def setup_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    file = RotatingFileHandler(settings.log_dir / "nyshorts.log", maxBytes=5 * 1024 * 1024, backupCount=3,
                               encoding="utf-8")
    file.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(file)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


def check_environment(settings: Settings) -> list[str]:
    problems = []
    if not settings.bot_token:
        problems.append("BOT_TOKEN не задан (.env)")
    for b in (settings.ffmpeg_bin, settings.ffprobe_bin):
        if shutil.which(b) is None:
            problems.append(f"Не найден {b} — установите ffmpeg")
    for mod in ("yt_dlp", "faster_whisper", "numpy"):
        try:
            __import__(mod)
        except ImportError:
            problems.append(f"Не установлен пакет {mod} — pip install -r requirements.txt")
    return problems


async def run_webhook(bot: Bot, dp: Dispatcher, settings: Settings) -> None:
    """Render web service entrypoint: receive Telegram updates and expose a health check."""
    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if not hostname:
        raise RuntimeError("RENDER_EXTERNAL_HOSTNAME is required for webhook mode")

    secret = hashlib.sha256(settings.bot_token.encode("utf-8")).hexdigest()
    webhook_path = f"/telegram/{secret}"

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def telegram_update(request: web.Request) -> web.Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            raise web.HTTPUnauthorized()
        try:
            payload = await request.json()
            update = Update.model_validate(payload, context={"bot": bot})
            await dp.feed_update(bot, update)
        except Exception:  # noqa: BLE001
            log.exception("Telegram webhook update failed")
            raise web.HTTPInternalServerError()
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_post(webhook_path, telegram_update)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000")))
    await site.start()
    log.info("HTTP health server listening on 0.0.0.0:%s", os.getenv("PORT", "10000"))

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    startup_complete = False
    try:
        await dp.emit_startup(bot=bot)
        startup_complete = True
        # Keep the webhook registered across Render restarts and free-tier sleep.
        # Telegram's next update will wake a sleeping free web service.
        webhook_url = f"https://{hostname}{webhook_path}"
        await bot.set_webhook(
            url=webhook_url,
            secret_token=secret,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        log.info("Telegram webhook configured: https://%s/telegram/[secret]", hostname)
        await stop_event.wait()
    finally:
        # Do not delete the webhook here: Render may stop a free instance while idle.
        # Keeping it registered lets Telegram wake the service with the next update.
        await runner.cleanup()
        if startup_complete:
            await dp.emit_shutdown(bot=bot)


async def run_bot(settings: Settings) -> None:
    settings.ensure_dirs()
    ff.configure(settings.ffmpeg_bin, settings.ffprobe_bin, settings.ffmpeg_nice)
    downloader.configure(settings.ytdlp_cookies, settings.ytdlp_proxy)

    db = Database(settings.db_path)
    await db.init()

    session = AiohttpSession(timeout=settings.upload_timeout)
    if settings.bot_api_server:
        session = AiohttpSession(api=TelegramAPIServer.from_base(settings.bot_api_server, is_local=True),
                                 timeout=settings.upload_timeout)
    bot = Bot(settings.bot_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    notifier = BotNotifier(bot, settings)
    assets = Assets(settings, db)
    transcriber = Transcriber(settings.whisper_model, settings.whisper_device, settings.whisper_compute,
                              settings.whisper_threads, settings.whisper_workers, settings.whisper_language)
    pipeline = Pipeline(settings, db, transcriber, assets)
    manager = TaskManager(settings, db, pipeline, notifier)
    janitor = Janitor(settings.tmp_dir, settings.cache_dir, settings.tmp_ttl_hours, settings.cache_ttl_hours,
                      settings.min_free_gb,
                      active_task_ids=lambda: set(manager.running),
                      active_video_ids=lambda: set())
    scheduler = Scheduler(db, notifier.send_text)

    # видео, которые сейчас скачиваются/обрабатываются, кэш не трогает
    async def refresh_active_videos() -> None:
        while True:
            active = {t["video_id"] for t in await db.active_tasks()}
            janitor.active_video_ids = lambda a=active: a
            await asyncio.sleep(60)

    dp = Dispatcher(storage=MemoryStorage())
    dp["db"] = db
    dp["settings"] = settings
    dp["manager"] = manager
    dp["assets"] = assets
    dp["janitor"] = janitor
    dp["notifier"] = notifier

    for observer in (dp.message, dp.callback_query, dp.pre_checkout_query):
        observer.outer_middleware(UserMiddleware(db, settings))
    dp.message.outer_middleware(ThrottlingMiddleware(settings.throttle_seconds))
    dp.callback_query.outer_middleware(ThrottlingMiddleware(settings.throttle_seconds / 2))

    dp.include_routers(errors.router, payments.router, admin.router, user.state_router, user.router)

    background: list[asyncio.Task] = []

    async def on_startup() -> None:
        me = await bot.me()
        log.info("Бот @%s запущен", me.username)
        await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
        for admin_id in settings.admin_ids:
            try:
                await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
            except Exception:  # noqa: BLE001
                log.warning("Не удалось установить команды для админа %s (он ещё не писал боту?)", admin_id)
        await asyncio.to_thread(janitor.clean_once)
        janitor.start()
        scheduler.start()
        background.append(asyncio.create_task(refresh_active_videos()))
        background.append(asyncio.create_task(transcriber.warmup()))  # модель грузится заранее
        await manager.start()
        await notifier.notify_admins(f"🟢 NYSHORTS запущен. В очереди: {manager.queue_size}")

    async def on_shutdown() -> None:
        log.info("Остановка…")
        await manager.stop()
        await janitor.stop()
        await scheduler.stop()
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await db.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    try:
        if os.getenv("RENDER_EXTERNAL_HOSTNAME"):
            await run_webhook(bot, dp, settings)
        else:
            await bot.delete_webhook(drop_pending_updates=False)
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=True)
    finally:
        await bot.session.close()


def main() -> None:
    settings = load_settings()
    settings.ensure_dirs()
    setup_logging(settings)
    problems = check_environment(settings)
    if problems:
        for p in problems:
            log.error(p)
        sys.exit(1)
    # Автовосстановление процесса: при неожиданном падении перезапускаемся с нарастающей паузой
    delay = 5
    while True:
        try:
            asyncio.run(run_bot(settings))
            break  # штатная остановка (Ctrl+C / SIGTERM)
        except KeyboardInterrupt:
            break
        except Exception:  # noqa: BLE001
            log.exception("Бот упал — перезапуск через %d с", delay)
            import time
            time.sleep(delay)
            # Re-exec so module-level aiogram routers are imported cleanly.
            # Reusing attached Router objects after a failed startup crashes every retry.
            os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    main()
