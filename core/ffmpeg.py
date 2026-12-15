"""Запуск ffmpeg/ffprobe с прогрессом, отменой и ограничением памяти на stderr."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core.cancel import CancelToken, TaskCancelled

_bins = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "nice": 0}


def configure(ffmpeg_bin: str, ffprobe_bin: str, nice: int = 0) -> None:
    _bins["ffmpeg"] = ffmpeg_bin
    _bins["ffprobe"] = ffprobe_bin
    _bins["nice"] = nice


class FFmpegError(RuntimeError):
    pass


def _preexec() -> None:  # pragma: no cover - выполняется в дочернем процессе
    n = int(_bins["nice"])
    if n:
        try:
            os.nice(n)
        except OSError:
            pass


def build_cmd(args: list[str], with_progress: bool) -> list[str]:
    cmd = [str(_bins["ffmpeg"]), "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if with_progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    return cmd + args


async def run_ffmpeg(args: list[str], *, token: CancelToken | None = None, duration: float = 0.0,
                     on_progress: Callable[[float], None] | None = None, cwd: str | Path | None = None) -> None:
    if token is not None:
        token.raise_if_cancelled()
    with_progress = bool(on_progress and duration > 0)
    proc = await asyncio.create_subprocess_exec(
        *build_cmd(args, with_progress),
        stdout=asyncio.subprocess.PIPE if with_progress else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        preexec_fn=_preexec if sys.platform != "win32" else None,
    )
    if token is not None:
        token.register(proc)

    async def read_progress() -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode(errors="ignore").strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                value = line.split("=", 1)[1]
                if value.isdigit() and on_progress:
                    on_progress(min(1.0, int(value) / 1_000_000 / duration))

    async def read_stderr() -> bytes:
        assert proc.stderr is not None
        buf = bytearray()
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 8192:
                del buf[:-8192]
        return bytes(buf)

    try:
        jobs = [read_stderr()]
        if with_progress:
            jobs.append(read_progress())
        results = await asyncio.gather(*jobs)
        rc = await proc.wait()
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        raise
    finally:
        if token is not None:
            token.unregister(proc)
    if token is not None and token.cancelled:
        raise TaskCancelled(token.reason)
    if rc != 0:
        err = results[0].decode(errors="ignore").strip()
        raise FFmpegError(f"ffmpeg завершился с кодом {rc}: {err[-1200:]}")


@dataclass
class MediaInfo:
    duration: float
    width: int
    height: int
    has_audio: bool
    has_video: bool


async def probe(path: str | Path) -> MediaInfo:
    proc = await asyncio.create_subprocess_exec(
        str(_bins["ffprobe"]), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe: {err.decode(errors='ignore')[-500:]}")
    return parse_probe(json.loads(out.decode() or "{}"))


def parse_probe(data: dict) -> MediaInfo:
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = 0.0
    for candidate in ((data.get("format") or {}).get("duration"), (video or {}).get("duration"),
                      (audio or {}).get("duration")):
        try:
            duration = float(candidate)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue
    w = int((video or {}).get("width") or 0)
    h = int((video or {}).get("height") or 0)
    rotation = 0
    for sd in (video or {}).get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = abs(int(sd["rotation"]))
    if rotation in (90, 270):
        w, h = h, w
    return MediaInfo(duration=duration, width=w, height=h, has_audio=audio is not None, has_video=video is not None)
