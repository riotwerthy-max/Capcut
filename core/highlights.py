"""Поиск лучших моментов: громкость/всплески звука + «Самые популярные фрагменты» YouTube (heatmap).

Аудио читается потоково через pipe (8 кГц моно), поэтому память O(длительность/шаг),
а не O(размер файла): для 3-часового видео это ~20 тыс. чисел float32.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from core import ffmpeg as ff
from core.cancel import CancelToken, TaskCancelled

HOP = 0.5          # шаг анализа, секунды
SAMPLE_RATE = 8000


@dataclass
class Segment:
    start: float
    end: float
    score: int  # 0..100, относительная «сила» момента
    rank: int = 0

    @property
    def duration(self) -> float:
        return self.end - self.start


async def audio_energy(src: Path | str, token: CancelToken, duration: float,
                       on_progress: Callable[[float], None] | None = None,
                       input_args: list[str] | None = None) -> np.ndarray:
    """RMS-громкость (дБ) с шагом HOP секунд. src — локальный файл или URL аудиопотока
    (тогда видео не скачивается вовсе: ffmpeg читает только лёгкую аудиодорожку)."""
    token.raise_if_cancelled()
    proc = await asyncio.create_subprocess_exec(
        *ff.build_cmd(["-threads", "2", *(input_args or []), "-i", str(src), "-vn", "-sn", "-ac", "1", "-ar", str(SAMPLE_RATE),
                       "-f", "s16le", "pipe:1"], with_progress=False),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    token.register(proc)
    hop_bytes = int(SAMPLE_RATE * HOP) * 2
    values: list[float] = []
    pending = b""
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(hop_bytes * 32)
            if not chunk:
                break
            data = pending + chunk
            usable = len(data) - (len(data) % hop_bytes)
            pending = data[usable:]
            if usable:
                frames = np.frombuffer(data[:usable], dtype=np.int16).astype(np.float32).reshape(-1, hop_bytes // 2)
                rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-9)
                values.extend((20 * np.log10(rms / 32768.0 + 1e-9)).tolist())
                if on_progress and duration > 0:
                    on_progress(min(1.0, len(values) * HOP / duration))
        await proc.wait()
    finally:
        token.unregister(proc)
    if token.cancelled:
        raise TaskCancelled(token.reason)
    return np.asarray(values, dtype=np.float32)


def _smooth(x: np.ndarray, win: int) -> np.ndarray:
    if win <= 1 or len(x) < 2:
        return x
    kernel = np.ones(win, dtype=np.float32) / win
    return np.convolve(x, kernel, mode="same")


def _robust_norm(x: np.ndarray) -> np.ndarray:
    if len(x) == 0:
        return x
    lo, hi = np.percentile(x, 5), np.percentile(x, 95)
    if hi - lo < 1e-6:
        return np.zeros_like(x)
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def heatmap_array(heatmap: list[dict], n: int) -> np.ndarray | None:
    if not heatmap or n <= 0:
        return None
    arr = np.zeros(n, dtype=np.float32)
    for h in heatmap:
        a = int(h["start"] / HOP)
        b = max(a + 1, int(np.ceil(h["end"] / HOP)))
        arr[max(0, a):min(n, b)] = h["value"]
    return arr if arr.max() > 0 else None


def score_timeline(energy: np.ndarray | None, duration: float, heatmap: list[dict] | None = None) -> np.ndarray:
    n = max(1, int(np.ceil(duration / HOP)))
    audio = np.zeros(n, dtype=np.float32)
    has_audio = energy is not None and len(energy) > 0
    if has_audio:
        e = np.full(n, float(np.min(energy)), dtype=np.float32)
        m = min(n, len(energy))
        e[:m] = energy[:m]
        loud = _robust_norm(_smooth(e, int(2 / HOP)))
        # всплески: резкий рост громкости (смех, крики, кульминации)
        rise = np.maximum(0.0, np.diff(_smooth(e, int(1 / HOP)), prepend=e[0]))
        rise = _robust_norm(_smooth(rise, int(3 / HOP)))
        # динамика: изменчивость громкости = живая речь/действие, а не ровный фон
        var = _robust_norm(_smooth(np.abs(e - _smooth(e, int(4 / HOP))), int(3 / HOP)))
        audio = 0.5 * loud + 0.3 * rise + 0.2 * var
    heat = heatmap_array(heatmap or [], n)
    if heat is not None:
        heat = _robust_norm(heat)
        return (0.55 * heat + 0.45 * audio) if has_audio else heat
    return audio


def pick_segments(scores: np.ndarray, duration: float, clip_len: float, count: int,
                  energy: np.ndarray | None = None) -> list[Segment]:
    """Выбирает count непересекающихся отрезков длиной clip_len с максимальной суммой score."""
    if duration <= 0:
        return []
    if duration <= clip_len + 1:
        return [Segment(0.0, round(duration, 3), 100, 1)]
    win = max(1, int(round(clip_len / HOP)))
    n = len(scores)
    max_count = max(1, min(count, int(duration // clip_len)))
    if n < win:
        return [Segment(0.0, min(duration, clip_len), 100, 1)]
    csum = np.concatenate(([0.0], np.cumsum(scores, dtype=np.float64)))
    sums = csum[win:] - csum[:-win]          # sums[i] = сумма scores[i:i+win]
    last_start = max(0, int((duration - clip_len) / HOP))
    sums = sums[:last_start + 1]

    if float(np.ptp(sums)) < 1e-9:
        # Нет информации о моментах — равномерно распределяем по видео
        step = (duration - clip_len) / max(1, max_count)
        segs = [Segment(round(i * step + step / 2 if max_count > 1 else 0, 3), 0, 50) for i in range(max_count)]
        for s in segs:
            s.start = min(s.start, duration - clip_len)
            s.end = round(s.start + clip_len, 3)
        for i, s in enumerate(segs, 1):
            s.rank = i
        return segs

    gap = int(round(2 / HOP))
    taken = np.zeros(len(sums), dtype=bool)
    chosen: list[int] = []
    for idx in np.argsort(-sums, kind="stable"):
        if taken[idx]:
            continue
        chosen.append(int(idx))
        lo, hi = max(0, idx - win - gap + 1), min(len(sums), idx + win + gap)
        taken[lo:hi] = True
        if len(chosen) >= max_count:
            break

    best = float(sums.max())
    worst = float(sums.min())
    segs: list[Segment] = []
    for idx in chosen:
        start = idx * HOP
        # Сдвигаем начало на ближайшую тихую точку (−3…+1 с), чтобы не резать фразу посередине
        if energy is not None and len(energy) > 0:
            a, b = max(0, idx - int(3 / HOP)), min(len(energy) - 1, idx + int(1 / HOP))
            if b > a:
                quiet = a + int(np.argmin(energy[a:b + 1]))
                start = quiet * HOP
        start = float(min(max(0.0, start), duration - clip_len))
        rel = (float(sums[idx]) - worst) / (best - worst) if best > worst else 1.0
        segs.append(Segment(round(start, 3), round(start + clip_len, 3), int(round(60 + 40 * rel))))
    for i, s in enumerate(segs, 1):
        s.rank = i
    return segs
