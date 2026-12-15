"""Распознавание речи faster-whisper (int8, CPU) с пословными таймкодами. Модель грузится один раз."""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)

Word = tuple[float, float, str]


class Transcriber:
    def __init__(self, model: str, device: str = "cpu", compute_type: str = "int8",
                 cpu_threads: int = 4, num_workers: int = 1, language: str = "") -> None:
        self.model_name = model
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads
        self.num_workers = num_workers
        self.language = language or None
        self._model = None
        self._lock = threading.Lock()
        self.semaphore = asyncio.Semaphore(num_workers)

    def _get_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from faster_whisper import WhisperModel
                    log.info("Загрузка модели Whisper '%s' (%s/%s)...", self.model_name, self.device,
                             self.compute_type)
                    self._model = WhisperModel(self.model_name, device=self.device, compute_type=self.compute_type,
                                               cpu_threads=self.cpu_threads, num_workers=self.num_workers)
                    log.info("Модель Whisper загружена")
        return self._model

    async def warmup(self) -> None:
        try:
            await asyncio.to_thread(self._get_model)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось загрузить модель Whisper (субтитры будут недоступны до исправления)")

    async def transcribe(self, wav: Path, language: str | None = None, cancelled=lambda: False
                         ) -> tuple[list[Word], str | None]:
        lang = language or self.language

        def run() -> tuple[list[Word], str | None]:
            model = self._get_model()
            segments, info = model.transcribe(
                str(wav), language=lang, beam_size=1, best_of=1, temperature=0.0,
                word_timestamps=True, vad_filter=True, vad_parameters={"min_silence_duration_ms": 400},
                condition_on_previous_text=False)
            words: list[Word] = []
            for seg in segments:  # генератор: распознавание идёт по мере чтения
                if cancelled():
                    break
                for w in seg.words or []:
                    text = (w.word or "").strip()
                    if text:
                        words.append((float(w.start), float(w.end), text))
            return words, getattr(info, "language", None)

        async with self.semaphore:
            return await asyncio.to_thread(run)
