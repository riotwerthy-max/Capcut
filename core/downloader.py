"""Скачивание YouTube-видео через yt-dlp с кэшем, прогрессом и отменой."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from core.cancel import CancelToken, TaskCancelled
from core.utils import UserFacingError, human_size

log = logging.getLogger(__name__)

YT_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|live/|embed/|v/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})")

# Предпочитаем H.264 ≤720p: декодируется в разы быстрее VP9/AV1 и весит меньше.
FORMAT = ("bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/"
          "bv*[height<=720][vcodec^=avc1]+ba/"
          "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b")
VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov")

_opts = {"cookies": "", "proxy": ""}
_locks: dict[str, asyncio.Lock] = {}  # одно видео одновременно качается только один раз


def configure(cookies: str = "", proxy: str = "") -> None:
    _opts["cookies"] = cookies
    _opts["proxy"] = proxy


def extract_url(text: str | None) -> tuple[str, str] | None:
    """Возвращает (нормализованная ссылка, video_id) или None."""
    if not text:
        return None
    m = YT_RE.search(text)
    if not m:
        return None
    vid = m.group(1)
    return f"https://www.youtube.com/watch?v={vid}", vid


def _base_opts() -> dict[str, Any]:
    o: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "concurrent_fragment_downloads": 4,
        "http_chunk_size": 10 * 1024 * 1024,
        "cachedir": False,
    }
    if _opts["cookies"] and os.path.exists(_opts["cookies"]):
        o["cookiefile"] = _opts["cookies"]
    if _opts["proxy"]:
        o["proxy"] = _opts["proxy"]
    return o


def _friendly_error(exc: Exception) -> UserFacingError | None:
    msg = str(exc).lower()
    table = [
        ("private video", "Это приватное видео — скачать его нельзя."),
        ("video unavailable", "Видео недоступно (удалено или заблокировано)."),
        ("sign in to confirm your age", "Видео с возрастным ограничением — нужен вход в аккаунт."),
        ("members-only", "Видео доступно только спонсорам канала."),
        ("this live event", "Прямая трансляция ещё не завершена."),
        ("is not a valid url", "Некорректная ссылка."),
        ("copyright", "Видео заблокировано правообладателем."),
    ]
    for needle, text in table:
        if needle in msg:
            return UserFacingError(text)
    return None


def _heatmap_from_info(info: dict) -> list[dict]:
    heat = info.get("heatmap") or []
    out = []
    for h in heat:
        try:
            out.append({"start": float(h["start_time"]), "end": float(h["end_time"]), "value": float(h["value"])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def fetch_info(url: str) -> dict:
    """Метаданные без скачивания: id, title, duration, is_live."""
    def run() -> dict:
        import yt_dlp
        opts = _base_opts() | {"skip_download": True}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001
            try:
                from yt_dlp.version import __version__ as ytdlp_version
            except Exception:  # noqa: BLE001
                ytdlp_version = "unknown"
            log.exception("yt-dlp fetch_info failed (video_id=%s, yt-dlp=%s)", extract_url(url)[1] if extract_url(url) else "unknown", ytdlp_version)
            raise _friendly_error(exc) or UserFacingError(
                "Не удалось получить информацию о видео. Проверьте ссылку и попробуйте ещё раз.") from exc
        if not info:
            raise UserFacingError("Видео не найдено.")
        return {
            "id": info.get("id") or "",
            "title": info.get("title") or "Без названия",
            "duration": float(info.get("duration") or 0),
            "is_live": bool(info.get("is_live")),
            "uploader": info.get("uploader") or "",
            "heatmap": _heatmap_from_info(info),
        }
    return await asyncio.to_thread(run)


def find_cached(cache_dir: Path, video_id: str) -> Path | None:
    for ext in VIDEO_EXTS:
        p = cache_dir / f"{video_id}{ext}"
        if p.exists() and p.stat().st_size > 0:
            os.utime(p, None)  # продлеваем жизнь в кэше
            return p
    return None


def load_heatmap(cache_dir: Path, video_id: str) -> list[dict]:
    p = cache_dir / f"{video_id}.heatmap.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return []


async def download(url: str, video_id: str, cache_dir: Path, token: CancelToken,
                   on_progress: Callable[[float, str], None]) -> Path:
    lock = _locks.setdefault(video_id, asyncio.Lock())
    try:
        async with lock:
            return await _download_locked(url, video_id, cache_dir, token, on_progress)
    finally:
        if not lock.locked() and _locks.get(video_id) is lock:
            _locks.pop(video_id, None)


async def _download_locked(url: str, video_id: str, cache_dir: Path, token: CancelToken,
                           on_progress: Callable[[float, str], None]) -> Path:
    token.raise_if_cancelled()
    cached = find_cached(cache_dir, video_id)
    if cached:
        on_progress(1.0, "Видео уже в кэше — скачивание пропущено")
        return cached

    state = {"files": set(), "last": 0.0}

    def hook(d: dict) -> None:
        if token.cancelled:
            import yt_dlp
            raise yt_dlp.utils.DownloadCancelled("cancelled")
        if d.get("status") != "downloading":
            return
        now = time.monotonic()
        if now - state["last"] < 0.5:
            return
        state["last"] = now
        fname = d.get("filename") or ""
        state["files"].add(fname)
        part_index = len(state["files"])  # 1 — видео, 2 — аудио
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        done = d.get("downloaded_bytes") or 0
        frac = done / total if total else 0.0
        info = d.get("info_dict") or {}
        is_audio = info.get("vcodec") == "none"
        overall = (0.85 * frac) if not is_audio and part_index == 1 else (0.85 + 0.15 * frac)
        speed = d.get("speed") or 0
        eta = d.get("eta")
        detail = f"{'аудио' if is_audio else 'видео'}: {human_size(done)}"
        if total:
            detail += f" из {human_size(total)}"
        if speed:
            detail += f" · {human_size(speed)}/с"
        if eta:
            detail += f" · осталось {int(eta)}с"
        on_progress(overall, detail)

    tmpl = str(cache_dir / f"{video_id}.dl.%(ext)s")

    def run() -> dict:
        import yt_dlp
        opts = _base_opts() | {
            "format": FORMAT,
            "merge_output_format": "mp4",
            "outtmpl": tmpl,
            "progress_hooks": [hook],
            "overwrites": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=True) or {}

    try:
        info = await asyncio.to_thread(run)
    except Exception as exc:  # noqa: BLE001
        _cleanup_partial(cache_dir, video_id)
        if token.cancelled or type(exc).__name__ == "DownloadCancelled":
            raise TaskCancelled(token.reason) from exc
        friendly = _friendly_error(exc)
        if friendly:
            raise friendly from exc
        raise
    result = None
    for p in sorted(cache_dir.glob(f"{video_id}.dl.*")):
        if p.suffix in VIDEO_EXTS and p.stat().st_size > 0:
            result = p
            break
    if result is None:
        _cleanup_partial(cache_dir, video_id)
        raise RuntimeError("yt-dlp не создал выходной файл")
    final = cache_dir / f"{video_id}{result.suffix}"
    result.replace(final)
    _cleanup_partial(cache_dir, video_id)
    try:
        (cache_dir / f"{video_id}.heatmap.json").write_text(json.dumps(_heatmap_from_info(info)))
    except OSError:
        pass
    on_progress(1.0, f"Скачано: {human_size(final.stat().st_size)}")
    return final


def _cleanup_partial(cache_dir: Path, video_id: str) -> None:
    for p in cache_dir.glob(f"{video_id}.dl.*"):
        try:
            p.unlink()
        except OSError:
            pass


# ======================================================================
#  Режим «только нужные фрагменты»: видео целиком не скачивается.
#  1) yt-dlp возвращает прямые ссылки на потоки (без загрузки);
#  2) лучшие моменты ищутся по heatmap YouTube + лёгкой аудиодорожке, которую ffmpeg читает потоком;
#  3) ffmpeg скачивает с сервера YouTube только байты выбранных отрезков (HTTP Range, без перекодирования).
# ======================================================================
from dataclasses import dataclass, field  # noqa: E402

from core import ffmpeg as ff  # noqa: E402

STREAM_FORMAT = (
    "bv*[height<=720][vcodec^=avc1][protocol^=http][protocol!=http_dash_segments]"
    "+ba[ext=m4a][protocol^=http][protocol!=http_dash_segments]/"
    "bv*[height<=720][protocol^=http][protocol!=http_dash_segments]"
    "+ba[protocol^=http][protocol!=http_dash_segments]/"
    "b[height<=720][protocol^=http][protocol!=http_dash_segments]")


class StreamsUnavailable(RuntimeError):
    """Прямые ссылки недоступны — нужен полный режим скачивания."""


@dataclass
class StreamInfo:
    video_id: str
    title: str
    duration: float
    video_url: str
    audio_url: str = ""                 # пусто — звук внутри video_url
    analysis_url: str = ""              # самая лёгкая аудиодорожка для анализа моментов
    headers: dict[str, str] = field(default_factory=dict)
    analysis_headers: dict[str, str] = field(default_factory=dict)
    heatmap: list[dict] = field(default_factory=list)


def can_stream() -> bool:
    """ffmpeg умеет только HTTP-прокси; при SOCKS-прокси остаётся полный режим через yt-dlp."""
    proxy = _opts["proxy"]
    return not proxy or proxy.lower().startswith(("http://", "https://"))


def net_input_args(headers: dict[str, str] | None) -> list[str]:
    args = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-rw_timeout", "30000000"]
    if headers:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    if _opts["proxy"] and _opts["proxy"].lower().startswith(("http://", "https://")):
        args += ["-http_proxy", _opts["proxy"]]
    return args


def parse_streams(info: dict) -> StreamInfo:
    req = info.get("requested_formats") or []
    if req:
        video = next((f for f in req if f.get("vcodec") not in (None, "none")), None)
        audio = next((f for f in req if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")),
                     None)
        if not video or not video.get("url"):
            raise StreamsUnavailable("нет прямой ссылки на видеопоток")
        video_url, audio_url = video["url"], (audio or {}).get("url", "")
        headers = video.get("http_headers") or info.get("http_headers") or {}
        a_headers = (audio or {}).get("http_headers") or headers
    elif info.get("url"):
        video_url, audio_url = info["url"], ""
        headers = a_headers = info.get("http_headers") or {}
    else:
        raise StreamsUnavailable("нет прямых ссылок")
    audio_only = [f for f in info.get("formats") or []
                  if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none") and f.get("url")
                  and str(f.get("protocol", "")).startswith("http") and f.get("protocol") != "http_dash_segments"]
    analysis_url, an_headers = (audio_url or video_url), a_headers
    if audio_only:
        lightest = min(audio_only, key=lambda f: float(f.get("abr") or f.get("tbr") or 1e9))
        analysis_url, an_headers = lightest["url"], lightest.get("http_headers") or a_headers
    return StreamInfo(video_id=info.get("id") or "", title=info.get("title") or "",
                      duration=float(info.get("duration") or 0), video_url=video_url, audio_url=audio_url,
                      analysis_url=analysis_url, headers=dict(headers), analysis_headers=dict(an_headers),
                      heatmap=_heatmap_from_info(info))


async def resolve_streams(url: str) -> StreamInfo:
    def run() -> StreamInfo:
        import yt_dlp
        opts = _base_opts() | {"format": STREAM_FORMAT, "skip_download": True}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001
            log.exception("yt-dlp resolve_streams failed")
            friendly = _friendly_error(exc)
            if friendly:
                raise friendly from exc
            raise StreamsUnavailable(str(exc)) from exc
        if not info:
            raise UserFacingError("Видео не найдено.")
        return parse_streams(info)
    return await asyncio.to_thread(run)


def build_segment_cmd(streams: StreamInfo, start: float, duration: float, out: Path) -> list[str]:
    s, d = f"{start:.3f}", f"{duration:.3f}"
    args = [*net_input_args(streams.headers), "-ss", s, "-t", d, "-i", streams.video_url]
    if streams.audio_url:
        args += [*net_input_args(streams.headers), "-ss", s, "-t", d, "-i", streams.audio_url,
                 "-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:v:0", "-map", "0:a:0?"]
    # Без перекодирования: копируются только байты отрезка. MP4 хранит edit list,
    # поэтому t=0 файла совпадает с запрошенной секундой оригинала.
    return args + ["-c", "copy", "-strict", "-2", "-f", "mp4", str(out)]


async def download_segment(streams: StreamInfo, start: float, duration: float, out: Path, token: CancelToken,
                           on_progress: Callable[[float], None] | None = None) -> Path:
    await ff.run_ffmpeg(build_segment_cmd(streams, start, duration, out), token=token, duration=duration,
                        on_progress=on_progress)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("фрагмент не скачан")
    return out
