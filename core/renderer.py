"""Монтаж Shorts 720×1280 одним проходом ffmpeg:
основное видео сверху + «залипалка» снизу + субтитры + полноэкранный баннер в середине + музыка."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core import ffmpeg as ff
from core.cancel import CancelToken

W, H = 720, 1280
TOP_H = 854          # 2/3 кадра под основное видео
BOT_H = H - TOP_H    # 426 px под залипалку


@dataclass
class RenderSpec:
    src: Path
    start: float
    duration: float
    out: Path
    workdir: Path
    has_audio: bool = True
    framing: str = "blur"                 # blur (всё видео + размытый фон) | crop
    ass_name: str | None = None           # имя ASS-файла в workdir
    fonts_dir: Path | None = None
    filler: Path | None = None            # видео-залипалка
    filler_offset: float = 0.0
    filler_lavfi: bool = False            # процедурная залипалка («Жизнь» Конвея), если нет файлов
    filler_seed: int = 1
    ad: Path | None = None
    ad_is_video: bool = False
    ad_start: float = 0.0
    ad_duration: float = 0.0
    music: Path | None = None
    music_volume: float = 0.18
    music_offset: float = 0.0
    music_lavfi: int = 0                  # >0 — встроенный синтезированный трек (номер варианта)
    preset: str = "veryfast"
    crf: int = 23
    threads: int = 2
    fps: int = 30

    @property
    def filler_enabled(self) -> bool:
        return self.filler is not None or self.filler_lavfi


# Встроенные фоновые треки (синтез ffmpeg aevalsrc), используются, если библиотека музыки пуста.
SYNTH_TRACKS = {
    1: ("0.16*sin(2*PI*220*t)*exp(-6*mod(t,1))+0.13*sin(2*PI*261.63*t)*exp(-6*mod(t+0.75,1))"
        "+0.13*sin(2*PI*329.63*t)*exp(-6*mod(t+0.5,1))+0.10*sin(2*PI*440*t)*exp(-6*mod(t+0.25,1))"
        "+0.35*sin(2*PI*55*t)*exp(-25*mod(t,0.5))"),
    2: ("0.15*sin(2*PI*196*t)*exp(-5*mod(t,0.8))+0.13*sin(2*PI*246.94*t)*exp(-5*mod(t+0.4,0.8))"
        "+0.11*sin(2*PI*293.66*t)*exp(-5*mod(t+0.2,0.8))+0.09*sin(2*PI*392*t)*exp(-7*mod(t+0.6,0.8))"
        "+0.35*sin(2*PI*49*t)*exp(-22*mod(t,0.4))"),
}


def filter_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,") \
        .replace("[", "\\[").replace("]", "\\]").replace(";", "\\;")


def ad_window(clip_duration: float, ad_duration: float) -> tuple[float, float]:
    """Баннер ровно в середине ролика. Полная длительность сохраняется, пока до и после баннера
    остаётся хотя бы по 2 секунды основного видео (для клипа 15 с баннер 5 с идёт целиком: 5–10 с)."""
    d = max(0.0, min(ad_duration, clip_duration - 4.0))
    start = max(0.0, clip_duration / 2 - d / 2)
    return round(start, 3), round(d, 3)


def build_command(s: RenderSpec) -> list[str]:
    dur = f"{s.duration:.3f}"
    fps = s.fps
    args: list[str] = ["-ss", f"{s.start:.3f}", "-t", dur, "-i", str(s.src)]
    idx = 1
    filler_idx = ad_idx = music_idx = silent_idx = None

    if s.filler is not None:
        args += ["-stream_loop", "-1", "-ss", f"{s.filler_offset:.3f}", "-t", dur, "-i", str(s.filler)]
        filler_idx, idx = idx, idx + 1
    elif s.filler_lavfi:
        life = (f"life=s=180x106:r=15:mold=25:ratio=0.12:seed={s.filler_seed}:"
                "death_color=#0b0b1e:life_color=#ff3d7f")
        args += ["-f", "lavfi", "-t", dur, "-i", life]
        filler_idx, idx = idx, idx + 1

    use_ad = s.ad is not None and s.ad_duration > 0
    if use_ad:
        ad_dur = f"{s.ad_duration:.3f}"
        if s.ad_is_video:
            args += ["-stream_loop", "-1", "-t", ad_dur, "-i", str(s.ad)]
        else:
            args += ["-loop", "1", "-framerate", str(fps), "-t", ad_dur, "-i", str(s.ad)]
        ad_idx, idx = idx, idx + 1

    if not s.has_audio:
        args += ["-f", "lavfi", "-t", dur, "-i", "anullsrc=r=44100:cl=stereo"]
        silent_idx, idx = idx, idx + 1

    if s.music is not None:
        args += ["-stream_loop", "-1", "-ss", f"{s.music_offset:.3f}", "-i", str(s.music)]
        music_idx, idx = idx, idx + 1
    elif s.music_lavfi:
        expr = SYNTH_TRACKS.get(s.music_lavfi, SYNTH_TRACKS[1])
        args += ["-f", "lavfi", "-t", dur, "-i", f"aevalsrc='{expr}':s=44100"]
        music_idx, idx = idx, idx + 1

    top_h = TOP_H if s.filler_enabled else H
    parts: list[str] = []

    # --- основное видео ---
    if s.framing == "blur":
        bw, bh = W // 8, top_h // 8
        parts.append(
            f"[0:v]fps={fps},split=2[m0][m1];"
            f"[m0]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=4:2,eq=brightness=-0.06:saturation=1.1,"
            f"scale={W}:{top_h}[bg];"
            f"[m1]scale={W}:{top_h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[top]")
    else:
        parts.append(f"[0:v]fps={fps},scale={W}:{top_h}:force_original_aspect_ratio=increase,"
                     f"crop={W}:{top_h},setsar=1,format=yuv420p[top]")
    cur = "top"

    # --- залипалка снизу ---
    if filler_idx is not None:
        if s.filler_lavfi:
            parts.append(f"[{filler_idx}:v]scale={W}:{BOT_H}:flags=neighbor,fps={fps},setsar=1,format=yuv420p[bot]")
        else:
            parts.append(f"[{filler_idx}:v]fps={fps},scale={W}:{BOT_H}:force_original_aspect_ratio=increase,"
                         f"crop={W}:{BOT_H},setsar=1,format=yuv420p[bot]")
        parts.append("[top][bot]vstack=inputs=2[base]")
        cur = "base"

    # --- субтитры ---
    if s.ass_name:
        sub = f"ass={filter_escape(s.ass_name)}"
        if s.fonts_dir is not None:
            sub += f":fontsdir={filter_escape(str(s.fonts_dir))}"
        parts.append(f"[{cur}]{sub}[subbed]")
        cur = "subbed"

    # --- полноэкранный рекламный баннер в середине ---
    if ad_idx is not None:
        a, b = s.ad_start, s.ad_start + s.ad_duration
        parts.append(f"[{ad_idx}:v]fps={fps},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                     f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p,"
                     f"setpts=PTS-STARTPTS+{s.ad_start:.3f}/TB[ad]")
        parts.append(f"[{cur}][ad]overlay=0:0:eof_action=pass:enable='between(t,{a:.3f},{b:.3f})'[withad]")
        cur = "withad"

    parts.append(f"[{cur}]format=yuv420p[vout]")

    # --- звук ---
    a_in = "[0:a]" if s.has_audio else f"[{silent_idx}:a]"
    fade_out = max(0.0, s.duration - 0.3)
    parts.append(f"{a_in}aresample=44100,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS,"
                 f"afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out:.3f}:d=0.3[amain]")
    if music_idx is not None:
        m_out = max(0.0, s.duration - 2.0)
        parts.append(f"[{music_idx}:a]aresample=44100,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS,"
                     f"volume={s.music_volume:.3f},afade=t=in:st=0:d=1.5,afade=t=out:st={m_out:.3f}:d=2[amus]")
        parts.append("[amain][amus]amix=inputs=2:duration=first:dropout_transition=0,volume=2[aout]")
        a_map = "[aout]"
    else:
        a_map = "[amain]"

    args += [
        "-filter_complex", ";".join(parts),
        "-map", "[vout]", "-map", a_map,
        "-c:v", "libx264", "-preset", s.preset, "-crf", str(s.crf), "-profile:v", "high",
        "-pix_fmt", "yuv420p", "-g", str(fps * 2), "-threads", str(s.threads),
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-max_muxing_queue_size", "1024", "-movflags", "+faststart",
        "-t", dur, str(s.out),
    ]
    return args


async def render_clip(spec: RenderSpec, token: CancelToken, on_progress: Callable[[float], None] | None = None) -> Path:
    await ff.run_ffmpeg(build_command(spec), token=token, duration=spec.duration, on_progress=on_progress,
                        cwd=spec.workdir)
    if not spec.out.exists() or spec.out.stat().st_size == 0:
        raise ff.FFmpegError("Рендер не создал файл")
    return spec.out


async def make_thumbnail(video: Path, thumb: Path, at: float, token: CancelToken) -> Path | None:
    try:
        await ff.run_ffmpeg(["-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
                             "-vf", "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "6", str(thumb)], token=token)
        return thumb if thumb.exists() and thumb.stat().st_size < 200_000 else None
    except ff.FFmpegError:
        return None


async def fit_size(video: Path, duration: float, max_bytes: int, preset: str, threads: int,
                   token: CancelToken) -> Path:
    """Если ролик больше лимита Telegram — перекодируем с расчётным битрейтом."""
    if video.stat().st_size <= max_bytes:
        return video
    v_bitrate = int(max_bytes * 8 * 0.92 / max(1.0, duration)) - 128_000
    v_bitrate = max(300_000, v_bitrate)
    out = video.with_name(video.stem + "_fit.mp4")
    await ff.run_ffmpeg(["-i", str(video), "-c:v", "libx264", "-preset", preset, "-b:v", str(v_bitrate),
                         "-maxrate", str(v_bitrate), "-bufsize", str(v_bitrate * 2), "-threads", str(threads),
                         "-c:a", "copy", "-movflags", "+faststart", str(out)], token=token)
    video.unlink(missing_ok=True)
    return out
