"""Конфигурация NYSHORTS: переменные окружения, тарифы, пути."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    """Минимальный парсер .env (без внешних зависимостей)."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_env_file(BASE_DIR / ".env")


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    try:
        return int(value) if value else default
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    try:
        return float(value) if value else default
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on", "да")


def env_ids(name: str) -> frozenset[int]:
    ids = set()
    for part in env_str(name).replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return frozenset(ids)


@dataclass(frozen=True)
class Tariff:
    code: str
    title: str
    emoji: str
    price: int              # цена в монетах (1 монета = 1 Telegram Star)
    days: int               # срок действия
    daily_videos: int       # видео в сутки
    max_source_minutes: int # максимальная длина исходного видео
    shorts_per_video: int   # сколько Shorts из одного видео
    ads: bool               # показывать рекламный баннер
    priority: int           # приоритет в очереди
    parallel: int           # одновременных задач
    own_music: bool         # можно загрузить свою музыку
    description: str
    own_banner: bool = False  # свой рекламный баннер в середине ролика
    perks: tuple[str, ...] = ()  # привилегии для витрины на /start

    @property
    def unlimited(self) -> bool:
        return self.daily_videos <= 0


UNLIMITED = 0  # daily_videos = 0 → без ограничений
FOREVER_DAYS = 36500  # «навсегда» для выдачи админом

# Коды start/pro сохранены для совместимости с уже купленными тарифами в базе.
TARIFFS: dict[str, Tariff] = {
    "free": Tariff("free", "Free", "🆓", 0, 0, 5, 20, 5, True, 0, 1, False,
                   "5 видео в сутки, ролики до 20 минут, реклама бота в середине ролика",
                   perks=("5 видео в сутки", "5 Shorts из каждого видео", "исходник до 20 минут",
                          "реклама бота в середине ролика")),
    "start": Tariff("start", "Безлимит", "🚀", 50, 30, UNLIMITED, 60, 5, False, 1, 1, False,
                    "Безлимит видео, без рекламы бота",
                    perks=("♾ безлимит видео в сутки", "🚫 без рекламы бота", "исходник до 60 минут",
                           "⚡ приоритет в очереди")),
    "plus": Tariff("plus", "Безлимит + Баннер", "📺", 100, 30, UNLIMITED, 120, 5, False, 2, 1, True,
                   "Безлимит + свой рекламный баннер в середине ролика",
                   own_banner=True,
                   perks=("♾ безлимит видео в сутки", "📺 свой рекламный баннер в середине ролика (5 с)",
                          "🚫 без рекламы бота", "🎵 своя фоновая музыка", "исходник до 2 часов",
                          "⚡ повышенный приоритет")),
    "pro": Tariff("pro", "VIP", "👑", 150, 30, UNLIMITED, 240, 8, False, 3, 2, True,
                  "Безлимит + баннер + максимум возможностей",
                  own_banner=True,
                  perks=("♾ безлимит видео в сутки", "📺 свой рекламный баннер в середине ролика (5 с)",
                         "🔥 до 8 Shorts из одного видео (вместо 5)", "🚀 2 видео обрабатываются одновременно",
                         "👑 максимальный приоритет — без ожидания в очереди", "🎵 своя фоновая музыка",
                         "исходник до 4 часов", "🚫 без рекламы бота")),
}

STAR_PACKS: tuple[int, ...] = (100, 250, 500, 1000)
CLIP_LENGTHS: tuple[int, ...] = (15, 30, 45, 60)
AD_DURATIONS: tuple[int, ...] = (3, 4, 5, 6, 8, 10)
DEFAULT_AD_SECONDS = 5


@dataclass
class Settings:
    bot_token: str
    admin_ids: frozenset[int]
    bot_api_server: str
    data_dir: Path
    db_path: Path
    tmp_dir: Path
    cache_dir: Path
    assets_dir: Path
    user_music_dir: Path
    log_dir: Path
    max_parallel_tasks: int
    render_parallel: int
    render_threads: int
    ffmpeg_bin: str
    ffprobe_bin: str
    ffmpeg_preset: str
    ffmpeg_crf: int
    ffmpeg_nice: int
    whisper_model: str
    whisper_device: str
    whisper_compute: str
    whisper_threads: int
    whisper_workers: int
    whisper_language: str
    sub_font: str
    sub_font_size: int
    music_volume: float
    max_upload_mb: int
    upload_timeout: int
    progress_interval: float
    tmp_ttl_hours: float
    cache_ttl_hours: float
    min_free_gb: float
    task_max_attempts: int
    ytdlp_cookies: str
    ytdlp_proxy: str
    throttle_seconds: float
    support_contact: str
    download_mode: str = "segments"      # segments — только нужные фрагменты | full — всё видео
    segment_parallel: int = 3
    segment_pad: float = 1.0
    user_banner_seconds: int = 5

    @property
    def user_banner_dir(self) -> Path:
        return self.data_dir / "user_banners"

    @property
    def music_dir(self) -> Path:
        return self.assets_dir / "music"

    @property
    def fillers_dir(self) -> Path:
        return self.assets_dir / "fillers"

    @property
    def ad_dir(self) -> Path:
        return self.assets_dir / "ad"

    @property
    def fonts_dir(self) -> Path:
        return self.assets_dir / "fonts"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.tmp_dir, self.cache_dir, self.assets_dir, self.user_music_dir, self.user_banner_dir,
                  self.log_dir, self.music_dir, self.fillers_dir, self.ad_dir, self.fonts_dir):
            p.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    cpu = os.cpu_count() or 2
    data_dir = Path(env_str("DATA_DIR", str(BASE_DIR / "data"))).resolve()
    render_parallel = max(1, env_int("RENDER_PARALLEL", max(1, cpu // 4)))
    return Settings(
        bot_token=env_str("BOT_TOKEN"),
        admin_ids=env_ids("ADMIN_IDS"),
        bot_api_server=env_str("BOT_API_SERVER"),
        data_dir=data_dir,
        db_path=Path(env_str("DB_PATH", str(data_dir / "nyshorts.sqlite3"))).resolve(),
        tmp_dir=Path(env_str("TMP_DIR", str(data_dir / "tmp"))).resolve(),
        cache_dir=Path(env_str("CACHE_DIR", str(data_dir / "cache"))).resolve(),
        assets_dir=Path(env_str("ASSETS_DIR", str(BASE_DIR / "assets"))).resolve(),
        user_music_dir=(data_dir / "user_music").resolve(),
        log_dir=(data_dir / "logs").resolve(),
        max_parallel_tasks=max(1, env_int("MAX_PARALLEL_TASKS", 2)),
        render_parallel=render_parallel,
        render_threads=max(1, env_int("RENDER_THREADS", max(1, min(8, cpu // render_parallel)))),
        ffmpeg_bin=env_str("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=env_str("FFPROBE_BIN", "ffprobe"),
        ffmpeg_preset=env_str("FFMPEG_PRESET", "veryfast"),
        ffmpeg_crf=env_int("FFMPEG_CRF", 23),
        ffmpeg_nice=env_int("FFMPEG_NICE", 5),
        whisper_model=env_str("WHISPER_MODEL", "base"),
        whisper_device=env_str("WHISPER_DEVICE", "cpu"),
        whisper_compute=env_str("WHISPER_COMPUTE", "int8"),
        whisper_threads=max(1, env_int("WHISPER_THREADS", max(1, cpu // 2))),
        whisper_workers=max(1, env_int("WHISPER_WORKERS", 1)),
        whisper_language=env_str("WHISPER_LANGUAGE"),
        sub_font=env_str("SUB_FONT", "DejaVu Sans"),
        sub_font_size=env_int("SUB_FONT_SIZE", 62),
        music_volume=env_float("MUSIC_VOLUME", 0.18),
        max_upload_mb=env_int("MAX_UPLOAD_MB", 49),
        upload_timeout=env_int("UPLOAD_TIMEOUT", 600),
        progress_interval=env_float("PROGRESS_INTERVAL", 3.0),
        tmp_ttl_hours=env_float("TMP_TTL_HOURS", 3.0),
        cache_ttl_hours=env_float("CACHE_TTL_HOURS", 2.0),
        min_free_gb=env_float("MIN_FREE_GB", 2.0),
        task_max_attempts=max(1, env_int("TASK_MAX_ATTEMPTS", 3)),
        ytdlp_cookies=env_str("YTDLP_COOKIES"),
        ytdlp_proxy=env_str("YTDLP_PROXY"),
        throttle_seconds=env_float("THROTTLE_SECONDS", 0.5),
        support_contact=env_str("SUPPORT_CONTACT", "@support"),
        download_mode="full" if env_str("DOWNLOAD_MODE", "segments").lower() == "full" else "segments",
        segment_parallel=max(1, env_int("SEGMENT_PARALLEL", 3)),
        segment_pad=max(0.0, env_float("SEGMENT_PAD", 1.0)),
        user_banner_seconds=max(1, env_int("USER_BANNER_SECONDS", 5)),
    )
