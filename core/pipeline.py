"""Конвейер обработки задачи.

Режим «segments» (по умолчанию) — видео целиком НЕ скачивается:
    1. yt-dlp отдаёт прямые ссылки на потоки (ничего не загружая);
    2. моменты ищутся по heatmap YouTube + самой лёгкой аудиодорожке, которую ffmpeg читает потоком;
    3. для каждого момента скачивается только его отрезок (HTTP Range, без перекодирования, ~1 с запаса);
    4. субтитры → монтаж → отправка, клипы обрабатываются конвейерно и параллельно.
Если прямые ссылки недоступны (SOCKS-прокси, ограничения YouTube) или отрезок не скачивается —
автоматический откат в режим «full» (полное скачивание через yt-dlp, кэш по ID видео).
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from config import Settings, Tariff
from core import downloader, highlights
from core import ffmpeg as ff
from core.assets import AdSpec, Assets
from core.cancel import CancelToken, TaskCancelled
from core.progress import Progress
from core.renderer import H, TOP_H, RenderSpec, ad_window, fit_size, make_thumbnail, render_clip
from core.subtitles import build_ass
from core.transcriber import Transcriber
from core.utils import UserFacingError, esc, fmt_time, human_size, retry_async
from database import Database

log = logging.getLogger(__name__)

DOWNLOAD_RETRY_DELAY = 3.0
RENDER_RETRY_DELAY = 1.0
DEFAULT_OPTS = {"subs": 1, "music": 1, "filler": 1, "framing": "blur"}

SendClip = Callable[[Path, "Path | None", str, float], Awaitable[None]]


class PipelineError(UserFacingError):
    pass


@dataclass
class TaskRuntime:
    task_id: int
    user_id: int
    chat_id: int
    token: CancelToken = field(default_factory=CancelToken)
    progress: Progress = field(default_factory=lambda: Progress(0))
    message_id: int = 0


@dataclass
class PipelineResult:
    sent: int
    total: int
    failed: int
    mode: str = "full"              # segments | full
    downloaded_bytes: int = 0       # сколько видео реально скачано (в режиме segments)


@dataclass
class ClipContext:
    rt: TaskRuntime
    task: dict
    workdir: Path
    opts: dict
    total: int
    send_clip: SendClip
    music: Path | None
    synth: int
    ad: AdSpec | None
    streams: downloader.StreamInfo | None = None     # режим segments
    src: Path | None = None                          # режим full (или откат)
    src_has_audio: bool = True
    lang: str | None = None
    downloaded_bytes: int = 0
    fallback_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Pipeline:
    def __init__(self, settings: Settings, db: Database, transcriber: Transcriber, assets: Assets) -> None:
        self.s = settings
        self.db = db
        self.transcriber = transcriber
        self.assets = assets
        self.render_sem = asyncio.Semaphore(settings.render_parallel)
        self.net_sem = asyncio.Semaphore(settings.segment_parallel)

    # ---------------- выбор медиа ----------------
    def _choose_music(self, opts: dict, user: dict, tariff: Tariff) -> tuple[Path | None, int]:
        if not opts.get("music"):
            return None, 0
        own = (user.get("own_music") or "").strip()
        if own and tariff.own_music and Path(own).exists():
            return Path(own), 0
        track = self.assets.random_music()
        if track:
            return track, 0
        return None, random.choice((1, 2))  # встроенный синтезированный трек

    async def _filler_for(self, opts: dict, clip_dur: float) -> tuple[Path | None, float, bool]:
        if not opts.get("filler"):
            return None, 0.0, False
        filler = self.assets.random_filler()
        if filler is None:
            return None, 0.0, True
        dur = self.assets.cached_duration(filler)
        if dur is None:
            try:
                dur = (await ff.probe(filler)).duration
            except ff.FFmpegError:
                dur = 0.0
            self.assets.remember_duration(filler, dur)
        offset = random.uniform(0, dur - clip_dur) if dur > clip_dur + 1 else 0.0
        return filler, offset, False

    # ---------------- полный режим / откат ----------------
    async def _download_full(self, rt: TaskRuntime, task: dict) -> Path:
        return await retry_async(
            lambda: downloader.download(task["url"], task["video_id"], self.s.cache_dir, rt.token,
                                        rt.progress.set_download),
            attempts=3, base_delay=DOWNLOAD_RETRY_DELAY, token=rt.token, name=f"download #{task['id']}")

    async def _ensure_full(self, ctx: ClipContext) -> Path:
        """Откат: один раз на задачу скачиваем видео целиком (остальные клипы ждут и переиспользуют)."""
        async with ctx.fallback_lock:
            if ctx.src is None:
                log.warning("Задача #%s: откат на полное скачивание видео", ctx.task["id"])
                ctx.rt.progress.detail = "Фрагменты недоступны — скачиваю видео целиком…"
                ctx.rt.progress.touch()
                src = await self._download_full(ctx.rt, ctx.task)
                ctx.src_has_audio = (await ff.probe(src)).has_audio
                ctx.src = src
            return ctx.src

    # ---------------- основной сценарий ----------------
    async def run(self, rt: TaskRuntime, task: dict, user: dict, tariff: Tariff, send_clip: SendClip
                  ) -> PipelineResult:
        token, prog = rt.token, rt.progress
        opts = {**DEFAULT_OPTS, **json.loads(task.get("options") or "{}")}
        workdir = self.s.tmp_dir / f"task_{task['id']}"
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            # 1. Источник: прямые потоки (segments) или файл (full / кэш)
            prog.set_stage("download", "Подключение к YouTube…")
            src = downloader.find_cached(self.s.cache_dir, task["video_id"])
            streams: downloader.StreamInfo | None = None
            if src is None and self.s.download_mode == "segments" and downloader.can_stream():
                try:
                    streams = await retry_async(lambda: downloader.resolve_streams(task["url"]), attempts=3,
                                                base_delay=DOWNLOAD_RETRY_DELAY, token=token,
                                                name=f"streams #{task['id']}")
                    prog.set_download(1.0, "Видео целиком не скачивается — только лучшие моменты")
                except (TaskCancelled, UserFacingError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("Задача #%s: прямые потоки недоступны (%s) — полный режим", task["id"], exc)
                    streams = None
            if streams is None and src is None:
                src = await self._download_full(rt, task)
            elif src is not None:
                prog.set_download(1.0, "Видео уже в кэше")

            # 2. Анализ
            prog.set_stage("analyze", "Анализ звука и популярных фрагментов…")
            has_audio = True
            if src is not None:
                meta = await ff.probe(src)
                if not meta.has_video:
                    raise PipelineError("В файле нет видеодорожки.")
                duration = meta.duration or float(task.get("duration") or 0)
                has_audio = meta.has_audio
                energy = await highlights.audio_energy(src, token, duration, prog.set_analyze) if has_audio else None
                heat = downloader.load_heatmap(self.s.cache_dir, task["video_id"])
            else:
                assert streams is not None
                duration = streams.duration or float(task.get("duration") or 0)
                heat = streams.heatmap
                energy = None
                try:
                    prog.detail = "Анализ звука потоком (видео не скачивается)…"
                    energy = await highlights.audio_energy(
                        streams.analysis_url, token, duration, prog.set_analyze,
                        input_args=downloader.net_input_args(streams.analysis_headers))
                    if len(energy) < 4:
                        energy = None
                except TaskCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("Задача #%s: потоковый анализ звука не удался: %s", task["id"], exc)
                    energy = None
            if duration <= 1:
                raise PipelineError("Видео слишком короткое.")
            scores = highlights.score_timeline(energy, duration, heat)
            segments = highlights.pick_segments(scores, duration, float(task["clip_len"]),
                                                tariff.shorts_per_video, energy)
            if not segments:
                raise PipelineError("Не удалось найти подходящие моменты.")
            del scores, energy

            sent_before = set(json.loads(task.get("sent_idx") or "[]"))
            prog.clips_total = len(segments)
            for seg in segments:
                if seg.rank in sent_before:
                    prog.clip_done(seg.rank)
            note = " (с учётом популярных фрагментов YouTube)" if heat else ""
            prog.set_stage("clips", f"Найдено моментов: {len(segments)}{note}")

            music, synth = self._choose_music(opts, user, tariff)
            ad = await self.assets.banner_for(tariff, user, self.s.user_banner_seconds)
            ctx = ClipContext(rt=rt, task=task, workdir=workdir, opts=opts, total=len(segments),
                              send_clip=send_clip, music=music, synth=synth, ad=ad, streams=streams, src=src,
                              src_has_audio=has_audio, lang=self.s.whisper_language or None)

            jobs = [self._make_clip(ctx, seg) for seg in segments if seg.rank not in sent_before]
            results = await asyncio.gather(*jobs, return_exceptions=True)
            token.raise_if_cancelled()
            errors = [r for r in results if isinstance(r, BaseException)]
            for e in errors:
                if isinstance(e, (TaskCancelled, asyncio.CancelledError)):
                    raise e
            for e in errors:
                log.error("Задача #%s: клип не создан: %r", task["id"], e)
            sent = len(sent_before) + sum(1 for r in results if r is True)
            if sent == 0:
                first = errors[0] if errors else None
                if isinstance(first, UserFacingError):
                    raise first
                raise RuntimeError(f"Не удалось создать ни одного ролика: {first!r}")
            prog.set_stage("done")
            mode = "segments" if streams is not None and ctx.src is None else "full"
            return PipelineResult(sent=sent, total=len(segments), failed=len(errors), mode=mode,
                                  downloaded_bytes=ctx.downloaded_bytes)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # ---------------- источник для одного клипа ----------------
    async def _clip_source(self, ctx: ClipContext, seg: highlights.Segment) -> tuple[Path, float, bool, bool]:
        """Возвращает (файл, смещение начала в файле, есть ли звук, временный ли файл)."""
        token, idx = ctx.rt.token, seg.rank
        if ctx.src is None and ctx.streams is not None:
            pad = min(self.s.segment_pad, seg.start)
            out = ctx.workdir / f"seg{idx}.mp4"
            try:
                async with self.net_sem:
                    await retry_async(
                        lambda: downloader.download_segment(ctx.streams, seg.start - pad, seg.duration + 2 * pad,
                                                            out, token,
                                                            lambda f: ctx.rt.progress.set_clip(idx, 0.15 * f)),
                        attempts=3, base_delay=DOWNLOAD_RETRY_DELAY, token=token, name=f"segment {idx}")
                meta = await ff.probe(out)
                if not meta.has_video:
                    raise ff.FFmpegError("во фрагменте нет видео")
                ctx.downloaded_bytes += out.stat().st_size
                return out, pad, meta.has_audio, True
            except TaskCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("Задача #%s клип %s: фрагмент не скачан (%s)", ctx.task["id"], idx, exc)
                out.unlink(missing_ok=True)
        src = ctx.src if ctx.src is not None else await self._ensure_full(ctx)
        return src, seg.start, ctx.src_has_audio, False

    async def _make_clip(self, ctx: ClipContext, seg: highlights.Segment) -> bool:
        token, prog, task, workdir = ctx.rt.token, ctx.rt.progress, ctx.task, ctx.workdir
        idx = seg.rank
        base = f"clip{idx}"
        dur = seg.duration
        src, start, has_audio, temp_src = await self._clip_source(ctx, seg)
        prog.set_clip(idx, 0.15)
        try:
            filler, filler_offset, filler_lavfi = await self._filler_for(ctx.opts, dur)
            filler_enabled = filler is not None or filler_lavfi

            # Субтитры (ошибка распознавания не валит клип — он просто будет без субтитров)
            ass_name = None
            if ctx.opts.get("subs") and has_audio:
                wav = workdir / f"{base}.wav"
                try:
                    await ff.run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-vn",
                                         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], token=token)
                    prog.set_clip(idx, 0.2)
                    words, lang = await self.transcriber.transcribe(wav, ctx.lang, cancelled=lambda: token.cancelled)
                    token.raise_if_cancelled()
                    if lang and not ctx.lang:
                        ctx.lang = lang
                    y = TOP_H - 90 if filler_enabled else int(H * 0.72)
                    if words and build_ass(words, workdir / f"{base}.ass", clip_duration=dur, y_pos=y,
                                           font=self.s.sub_font, font_size=self.s.sub_font_size) > 0:
                        ass_name = f"{base}.ass"
                except TaskCancelled:
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("Задача #%s клип %s: субтитры не созданы", task["id"], idx)
                finally:
                    wav.unlink(missing_ok=True)
            prog.set_clip(idx, 0.35)

            ad = ctx.ad
            ad_start, ad_dur = ad_window(dur, ad.duration) if ad else (0.0, 0.0)
            spec = RenderSpec(
                src=src, start=start, duration=dur, out=workdir / f"{base}.mp4", workdir=workdir,
                has_audio=has_audio, framing=ctx.opts.get("framing", "crop"), ass_name=ass_name,
                fonts_dir=self.assets.fonts_dir(), filler=filler, filler_offset=filler_offset,
                filler_lavfi=filler_lavfi, filler_seed=random.randint(1, 10_000),
                ad=ad.path if ad else None, ad_is_video=bool(ad and ad.is_video), ad_start=ad_start,
                ad_duration=ad_dur, music=ctx.music, music_lavfi=ctx.synth, music_volume=self.s.music_volume,
                preset=self.s.ffmpeg_preset, crf=self.s.ffmpeg_crf, threads=self.s.render_threads)

            on_p = lambda f: prog.set_clip(idx, 0.35 + 0.55 * f)  # noqa: E731
            out: Path | None = None
            async with self.render_sem:
                # Попытки с деградацией: полный монтаж → без субтитров → без залипалки и музыки
                for attempt in range(3):
                    token.raise_if_cancelled()
                    try:
                        out = await render_clip(spec, token, on_p)
                        break
                    except TaskCancelled:
                        raise
                    except ff.FFmpegError as exc:
                        log.warning("Задача #%s клип %s: рендер, попытка %d: %s", task["id"], idx, attempt + 1, exc)
                        if attempt == 0:
                            spec.ass_name, spec.fonts_dir = None, None
                        elif attempt == 1:
                            spec.filler, spec.filler_lavfi, spec.music, spec.music_lavfi = None, False, None, 0
                        else:
                            raise
                        await asyncio.sleep(RENDER_RETRY_DELAY)
                assert out is not None
                out = await fit_size(out, dur, self.s.max_upload_mb * 1024 * 1024, self.s.ffmpeg_preset,
                                     self.s.render_threads, token)
        finally:
            if temp_src:
                src.unlink(missing_ok=True)   # фрагмент больше не нужен — сразу освобождаем диск
        thumb = await make_thumbnail(out, workdir / f"{base}.jpg", min(1.0, dur / 2), token)
        prog.set_clip(idx, 0.95)

        caption = (f"🔥 <b>Момент #{idx}</b> из {ctx.total}  •  ⭐ {seg.score}/100\n"
                   f"⏱ {fmt_time(seg.start)} – {fmt_time(seg.end)}\n"
                   f"🎬 {esc(task.get('title') or '')[:200]}\n\n"
                   f"#shorts #nyshorts")
        try:
            token.raise_if_cancelled()
            await ctx.send_clip(out, thumb, caption, dur)
            await self.db.mark_clip_sent(task["id"], idx)
            prog.clip_done(idx)
        finally:
            out.unlink(missing_ok=True)
            if thumb:
                thumb.unlink(missing_ok=True)
            (workdir / f"{base}.ass").unlink(missing_ok=True)
        return True


__all__ = ["Pipeline", "PipelineError", "PipelineResult", "TaskRuntime", "human_size"]
