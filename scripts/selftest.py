"""Самопроверка NYSHORTS на реальном сервере (без Telegram).

    python scripts/selftest.py                 # синтетическое видео → 2 готовых Shorts в data/selftest/
    python scripts/selftest.py --youtube URL   # + реальное скачивание с YouTube
    python scripts/selftest.py --no-whisper    # пропустить распознавание речи

Проверяет: ffmpeg/ffprobe, анализ звука, поиск моментов, субтитры (ASS + libass), залипалку,
полноэкранный баннер, музыку, итоговый формат 720×1280, миниатюру и (опционально) yt-dlp и faster-whisper.
"""
from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import load_settings  # noqa: E402
from core import downloader, highlights  # noqa: E402
from core import ffmpeg as ff  # noqa: E402
from core.cancel import CancelToken  # noqa: E402
from core.renderer import H, TOP_H, RenderSpec, ad_window, make_thumbnail, render_clip  # noqa: E402
from core.subtitles import build_ass  # noqa: E402

OK, FAIL = "✅", "❌"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--youtube", default="")
    ap.add_argument("--no-whisper", action="store_true")
    args = ap.parse_args()
    s = load_settings()
    s.ensure_dirs()
    ff.configure(s.ffmpeg_bin, s.ffprobe_bin, 0)
    downloader.configure(s.ytdlp_cookies, s.ytdlp_proxy)
    out_dir = s.data_dir / "selftest"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    token = CancelToken()
    failures = 0

    def report(ok: bool, text: str) -> None:
        nonlocal failures
        failures += 0 if ok else 1
        print(f"{OK if ok else FAIL} {text}")

    for b in (s.ffmpeg_bin, s.ffprobe_bin):
        report(shutil.which(b) is not None, f"найден {b}")
    if failures:
        return 1

    # 1. Источник
    if args.youtube:
        parsed = downloader.extract_url(args.youtube)
        report(parsed is not None, "ссылка распознана")
        if not parsed:
            return 1
        url, vid = parsed
        info = await downloader.fetch_info(url)
        report(True, f"метаданные: «{info['title']}», {info['duration']:.0f} с, heatmap: {len(info['heatmap'])} точек")
        t0 = time.monotonic()
        src = await downloader.download(url, vid, s.cache_dir, token, lambda f, d: print(f"   {f*100:5.1f}% {d}", end="\r"))
        print()
        report(src.exists(), f"скачано за {time.monotonic()-t0:.1f} с: {src.name}")
        heat = downloader.load_heatmap(s.cache_dir, vid)
    else:
        src = out_dir / "source.mp4"
        # 3 минуты 16:9 с «громкими» участками на 40, 95 и 150 секунде
        vol = "if(between(t,40,60)+between(t,95,115)+between(t,150,170),0.9,0.08)"
        await ff.run_ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=180",
                             "-f", "lavfi", "-i", "sine=f=440:d=180:sample_rate=44100",
                             "-filter_complex", f"[1:a]volume='{vol}':eval=frame[a]", "-map", "0:v", "-map", "[a]",
                             "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(src)])
        report(src.exists(), "синтетическое видео создано (180 с, 1280×720)")
        heat = []

        # Режим «только фрагменты»: скачиваем один отрезок 15 с, а не всё видео
        try:
            st = await downloader.resolve_streams(url)
            t0 = time.monotonic()
            part = await downloader.download_segment(st, min(60.0, st.duration / 2), 15.0,
                                                     out_dir / "segment_test.mp4", token)
            pm = await ff.probe(part)
            report(pm.has_video and 13 <= pm.duration <= 17,
                   f"фрагмент 15 с скачан за {time.monotonic()-t0:.1f} с: {part.stat().st_size/1024/1024:.1f} МБ, "
                   f"{pm.duration:.1f} с")
        except Exception as e:  # noqa: BLE001
            report(False, f"скачивание фрагмента: {e!r} (бот автоматически перейдёт на полное скачивание)")

    meta = await ff.probe(src)
    report(meta.has_video and meta.duration > 0, f"ffprobe: {meta.width}×{meta.height}, {meta.duration:.1f} с, звук: {meta.has_audio}")

    # 2. Моменты
    t0 = time.monotonic()
    energy = await highlights.audio_energy(src, token, meta.duration) if meta.has_audio else None
    scores = highlights.score_timeline(energy, meta.duration, heat)
    segs = highlights.pick_segments(scores, meta.duration, 15, 5, energy)
    report(bool(segs), f"найдено моментов: {len(segs)} за {time.monotonic()-t0:.1f} с → "
                       + ", ".join(f"{x.start:.0f}-{x.end:.0f}с({x.score})" for x in segs))

    # 3. Рендер двух клипов со всеми функциями
    banner = s.ad_dir / "default_banner.png"
    for i, seg in enumerate(segs[:2], 1):
        work = out_dir
        ass_name = None
        if meta.has_audio:
            words = [(0.3, 0.8, "Тест"), (0.8, 1.4, "субтитров"), (1.4, 2.0, "NYSHORTS"),
                     (3.0, 3.6, "работает"), (3.6, 4.4, "отлично!")]
            if not args.no_whisper:
                try:
                    from core.transcriber import Transcriber
                    wav = work / f"c{i}.wav"
                    await ff.run_ffmpeg(["-ss", str(seg.start), "-t", str(seg.duration), "-i", str(src), "-vn",
                                         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
                    tr = Transcriber(s.whisper_model, s.whisper_device, s.whisper_compute, s.whisper_threads)
                    t0 = time.monotonic()
                    real, lang = await tr.transcribe(wav)
                    report(True, f"faster-whisper отработал за {time.monotonic()-t0:.1f} с: {len(real)} слов, язык {lang}")
                    words = real or words  # у синтетического тона речи нет — оставляем демо-слова
                except Exception as e:  # noqa: BLE001
                    report(False, f"faster-whisper: {e!r}")
            n = build_ass(words, work / f"c{i}.ass", clip_duration=seg.duration, y_pos=TOP_H - 90,
                          font=s.sub_font, font_size=s.sub_font_size)
            ass_name = f"c{i}.ass" if n else None
        ad_start, ad_dur = ad_window(seg.duration, 5)
        spec = RenderSpec(src=src, start=seg.start, duration=seg.duration, out=work / f"short_{i}.mp4",
                          workdir=work, has_audio=meta.has_audio, framing="crop" if i == 1 else "blur",
                          ass_name=ass_name, filler_lavfi=True, filler_seed=i,
                          ad=banner if banner.exists() else None, ad_start=ad_start, ad_duration=ad_dur,
                          music_lavfi=i, music_volume=s.music_volume, preset=s.ffmpeg_preset, crf=s.ffmpeg_crf,
                          threads=s.render_threads)
        t0 = time.monotonic()
        try:
            out = await render_clip(spec, token, lambda f: print(f"   рендер {i}: {f*100:5.1f}%", end="\r"))
            print()
            m = await ff.probe(out)
            report(m.width == 720 and m.height == H and m.has_audio,
                   f"Shorts #{i} ({spec.framing}): {m.width}×{m.height}, {m.duration:.1f} с, "
                   f"{out.stat().st_size/1024/1024:.1f} МБ, рендер {time.monotonic()-t0:.1f} с")
            thumb = await make_thumbnail(out, work / f"short_{i}.jpg", 1.0, token)
            report(thumb is not None, "миниатюра ≤320×320 создана")
        except ff.FFmpegError as e:
            print()
            report(False, f"рендер #{i}: {e}")
    print(f"\nГотовые файлы: {out_dir}")
    print("Итог:", "ВСЁ РАБОТАЕТ ✅" if not failures else f"ошибок: {failures} ❌")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
