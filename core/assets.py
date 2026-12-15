"""Медиатека: музыка, залипалки, рекламный баннер, шрифты."""
from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from config import AD_DURATIONS, DEFAULT_AD_SECONDS, Settings, Tariff
from database import Database

AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".gif"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
FONT_EXT = {".ttf", ".otf"}


@dataclass
class AdSpec:
    path: Path
    is_video: bool
    duration: float


class Assets:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.s = settings
        self.db = db
        self._durations: dict[str, float] = {}

    @staticmethod
    def _list(folder: Path, exts: set[str]) -> list[Path]:
        if not folder.exists():
            return []
        return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in exts)

    def list_music(self) -> list[Path]:
        return self._list(self.s.music_dir, AUDIO_EXT)

    def list_fillers(self) -> list[Path]:
        return self._list(self.s.fillers_dir, VIDEO_EXT)

    def random_music(self) -> Path | None:
        items = self.list_music()
        return random.choice(items) if items else None

    def random_filler(self) -> Path | None:
        items = self.list_fillers()
        return random.choice(items) if items else None

    def fonts_dir(self) -> Path | None:
        return self.s.fonts_dir if self._list(self.s.fonts_dir, FONT_EXT) else None

    def cached_duration(self, path: Path) -> float | None:
        return self._durations.get(str(path))

    def remember_duration(self, path: Path, value: float) -> None:
        self._durations[str(path)] = value

    # ----- реклама -----
    @property
    def default_ad(self) -> Path:
        return self.s.ad_dir / "default_banner.png"

    async def ad_config(self) -> dict:
        path = await self.db.get_setting("ad_path", "")
        p = Path(path) if path else None
        if (p is None or not p.exists()) and self.default_ad.exists():
            p = self.default_ad
        try:
            duration = int(await self.db.get_setting("ad_duration", str(DEFAULT_AD_SECONDS)))
        except ValueError:
            duration = DEFAULT_AD_SECONDS
        if duration not in AD_DURATIONS:
            duration = DEFAULT_AD_SECONDS
        return {
            "enabled": await self.db.get_setting("ad_enabled", "1") == "1",
            "mode": await self.db.get_setting("ad_mode", "free"),   # free | all
            "duration": duration,
            "path": p if p and p.exists() else None,
        }

    async def ad_for(self, tariff: Tariff) -> AdSpec | None:
        cfg = await self.ad_config()
        if not cfg["enabled"] or cfg["path"] is None:
            return None
        if cfg["mode"] != "all" and not tariff.ads:
            return None
        path: Path = cfg["path"]
        return AdSpec(path=path, is_video=path.suffix.lower() in VIDEO_EXT, duration=float(cfg["duration"]))

    def user_banner(self, user: dict, seconds: float) -> AdSpec | None:
        """Собственный баннер пользователя (если загружен и включён)."""
        raw = (user.get("own_banner") or "").strip()
        if not raw or not user.get("banner_on"):
            return None
        p = Path(raw)
        if not p.exists():
            return None
        return AdSpec(path=p, is_video=p.suffix.lower() in VIDEO_EXT, duration=float(seconds))

    async def banner_for(self, tariff: Tariff, user: dict, user_seconds: float) -> AdSpec | None:
        """Реклама бота (Free) имеет приоритет; иначе — собственный баннер пользователя."""
        bot_ad = await self.ad_for(tariff)
        if bot_ad:
            return bot_ad
        return self.user_banner(user, user_seconds) if tariff.own_banner else None

    async def save_ad(self, path: Path) -> None:
        for old in self._list(self.s.ad_dir, IMAGE_EXT | VIDEO_EXT):
            if old != path and old != self.default_ad:
                old.unlink(missing_ok=True)
        await self.db.set_setting("ad_path", str(path))

    async def delete_ad(self) -> None:
        cfg = await self.ad_config()
        if cfg["path"] and cfg["path"] != self.default_ad:
            cfg["path"].unlink(missing_ok=True)
        await self.db.set_setting("ad_path", "")
