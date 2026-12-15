"""Автотесты ядра NYSHORTS (без сети, Telegram и ffmpeg — внешние инструменты заменены имитациями).

Запуск: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
from config import TARIFFS, load_settings  # noqa: E402
from core import downloader, highlights, pipeline as pl, renderer  # noqa: E402
from core import ffmpeg as ff  # noqa: E402
from core.assets import Assets  # noqa: E402
from core.cancel import CancelToken, TaskCancelled  # noqa: E402
from core.janitor import Janitor  # noqa: E402
from core.progress import Progress  # noqa: E402
from core.scheduler import Scheduler  # noqa: E402
from core.subtitles import build_ass, group_words  # noqa: E402
from core.task_queue import LimitError, TaskManager  # noqa: E402
from core.utils import UserFacingError, retry_async  # noqa: E402
from database import BalanceError, Database, PromoError, now  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class TmpMixin:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nyshorts_test_"))
        os.environ["DATA_DIR"] = str(self.tmp / "data")
        os.environ["ASSETS_DIR"] = str(self.tmp / "assets")
        self.settings = load_settings()
        self.settings.ensure_dirs()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ----------------------------------------------------------------- база данных
class DatabaseTests(TmpMixin, unittest.TestCase):
    def test_users_balance_tariffs(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            u = await db.ensure_user(1, "alice", "Alice")
            self.assertEqual(u["balance"], 0)
            self.assertEqual(db.effective_tariff(u).code, "free")
            with self.assertRaises(BalanceError):
                await db.buy_tariff(1, "start")
            self.assertEqual(await db.add_balance(1, 500), 500)
            r = await db.buy_tariff(1, "start")
            self.assertEqual(r["balance"], 500 - TARIFFS["start"].price)
            u = await db.get_user(1)
            self.assertEqual(db.effective_tariff(u).code, "start")
            # продление того же тарифа складывает сроки
            await db.add_balance(1, 200)
            r2 = await db.buy_tariff(1, "start")
            self.assertAlmostEqual(r2["until"] - r["until"], 30 * 86400, delta=5)
            # истёкший тариф = free
            await db.q("UPDATE users SET tariff_until=? WHERE user_id=1", (now() - 10,))
            self.assertEqual(db.effective_tariff(await db.get_user(1)).code, "free")
            expired = await db.expire_tariffs()
            self.assertEqual(len(expired), 1)
            self.assertEqual((await db.get_user(1))["tariff"], "free")
            # админ выдаёт тариф
            await db.set_tariff(1, "pro", 7)
            self.assertEqual(db.effective_tariff(await db.get_user(1)).code, "pro")
            await db.q("UPDATE users SET tariff_until=? WHERE user_id=1", (now() + 3600,))
            self.assertEqual(len(await db.users_expiring(86400)), 1)
            await db.update_user(1, subs=0, framing="blur")
            u = await db.get_user(1)
            self.assertEqual((u["subs"], u["framing"]), (0, "blur"))
            with self.assertRaises(ValueError):
                await db.update_user(1, balance=10**6)  # нельзя менять баланс через update_user
            await db.close()
        run(t())

    def test_migration_from_old_schema(self):
        import sqlite3
        conn = sqlite3.connect(self.settings.db_path)
        conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, balance INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO users (user_id, username) VALUES (5, 'old')")
        conn.commit()
        conn.close()

        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            u = await db.get_user(5)
            self.assertEqual((u["own_banner"], u["banner_on"]), ("", 1))
            await db.update_user(5, own_banner="/x.png", banner_on=0)
            self.assertEqual((await db.get_user(5))["banner_on"], 0)
            await db.close()
        run(t())

    def test_stars_tariff_purchase_and_admin_grant(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            u = await db.ensure_user(10, "Friend_Nick")
            self.assertEqual(u["framing"], "blur")       # по умолчанию видно всё видео + размытый фон
            res = await db.pay_tariff(10, "plus", 100, "chX", "tariff:plus:10")
            self.assertIsNotNone(res)
            self.assertIsNone(await db.pay_tariff(10, "plus", 100, "chX", "tariff:plus:10"))  # повтор не дублирует
            u = await db.get_user(10)
            t = db.effective_tariff(u)
            self.assertEqual((t.code, t.own_banner, t.unlimited, u["balance"]), ("plus", True, True, 0))
            self.assertAlmostEqual(u["tariff_until"] - now(), 30 * 86400, delta=5)
            await db.mark_refunded("chX")               # возврат звёзд отключает тариф
            self.assertEqual(db.effective_tariff(await db.get_user(10)).code, "free")
            # админ: поиск по @username и выдача «навсегда»
            self.assertEqual((await db.find_user("@friend_nick"))["user_id"], 10)
            self.assertEqual((await db.find_user("10"))["user_id"], 10)
            self.assertIsNone(await db.find_user("@nobody"))
            await db.set_tariff(10, "pro", 36500)
            self.assertEqual([x["user_id"] for x in await db.premium_users()], [10])
            await db.set_tariff(10, "free", 0)
            self.assertEqual(await db.premium_users(), [])
            prices = {k: v.price for k, v in TARIFFS.items()}
            self.assertEqual(prices, {"free": 0, "start": 50, "plus": 100, "pro": 150})
            self.assertEqual(TARIFFS["free"].daily_videos, 5)
            self.assertFalse(TARIFFS["start"].own_banner)
            await db.close()
        run(t())

    def test_promocodes(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            for uid in (1, 2, 3):
                await db.ensure_user(uid)
            await db.create_promo("bonus", "balance", amount=50, max_uses=2)
            with self.assertRaises(PromoError):
                await db.create_promo("BONUS", "balance", amount=10)
            self.assertEqual((await db.redeem_promo(1, "bonus"))["amount"], 50)
            with self.assertRaises(PromoError):
                await db.redeem_promo(1, "BONUS")      # повторно тем же пользователем
            await db.redeem_promo(2, "Bonus")
            with self.assertRaises(PromoError):
                await db.redeem_promo(3, "BONUS")      # лимит исчерпан
            self.assertEqual((await db.get_user(1))["balance"], 50)
            await db.create_promo("PROWEEK", "tariff", tariff="pro", days=7)
            res = await db.redeem_promo(3, "proweek")
            self.assertEqual(res["tariff"], "pro")
            self.assertEqual(db.effective_tariff(await db.get_user(3)).code, "pro")
            with self.assertRaises(PromoError):
                await db.redeem_promo(3, "nope")
            await db.create_promo("OLD", "balance", amount=5, valid_days=1)
            await db.q("UPDATE promocodes SET expires_at=? WHERE code='OLD'", (now() - 1,))
            with self.assertRaises(PromoError):
                await db.redeem_promo(1, "old")
            self.assertTrue(await db.delete_promo("old"))
            self.assertEqual(len(await db.list_promos()), 2)
            await db.close()
        run(t())

    def test_payments_and_stats(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            await db.ensure_user(7)
            self.assertEqual(await db.add_payment(7, 100, "ch1", "topup:100:7"), 100)
            self.assertIsNone(await db.add_payment(7, 100, "ch1", "topup:100:7"))  # идемпотентность
            self.assertEqual((await db.get_user(7))["balance"], 100)
            refunded = await db.mark_refunded("ch1")
            self.assertEqual(refunded["amount"], 100)
            self.assertIsNone(await db.mark_refunded("ch1"))
            self.assertEqual((await db.get_user(7))["balance"], 0)
            tid = await db.create_task(7, 7, "u", "vid", "t", 100, 30, {}, 0)
            self.assertEqual(await db.count_today_tasks(7), 1)
            await db.update_task(tid, status="failed")
            self.assertEqual(await db.count_today_tasks(7), 0)   # неудачная задача не списывает лимит
            await db.mark_clip_sent(tid, 1)
            await db.mark_clip_sent(tid, 1)
            self.assertEqual((await db.get_task(tid))["clips_sent"], 1)
            self.assertEqual(await db.count_today_tasks(7), 1)   # но если ролики отправлены — списывает
            s = await db.stats()
            for key in ("users", "tasks", "done", "failed", "shorts", "stars", "tariffs", "avg_time"):
                self.assertIn(key, s)
            self.assertEqual(s["shorts"], 1)
            await db.set_setting("ad_mode", "all")
            self.assertEqual(await db.get_setting("ad_mode"), "all")
            await db.close()
        run(t())


# ----------------------------------------------------------------- поиск моментов
class HighlightTests(unittest.TestCase):
    def test_finds_loud_moments(self):
        duration = 600.0
        n = int(duration / highlights.HOP)
        rng = np.random.default_rng(0)
        energy = (-40 + rng.normal(0, 1.0, n)).astype(np.float32)
        peaks = [100, 250, 400, 520, 30]
        for p in peaks:
            a = int(p / highlights.HOP)
            energy[a:a + int(25 / highlights.HOP)] = -12 + rng.normal(0, 3, int(25 / highlights.HOP))
        scores = highlights.score_timeline(energy, duration)
        segs = highlights.pick_segments(scores, duration, 30, 5, energy)
        self.assertEqual(len(segs), 5)
        for s in segs:
            self.assertAlmostEqual(s.duration, 30, delta=0.01)
            self.assertGreaterEqual(s.start, 0)
            self.assertLessEqual(s.end, duration)
        starts = sorted(s.start for s in segs)
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 30)     # без пересечений
        for p in peaks:                             # каждый громкий фрагмент попал в клип
            self.assertTrue(any(s.start - 5 <= p <= s.end for s in segs), p)
        self.assertEqual([s.rank for s in segs], [1, 2, 3, 4, 5])
        self.assertTrue(all(60 <= s.score <= 100 for s in segs))

    def test_heatmap_dominates_without_audio(self):
        heat = [{"start": 300.0, "end": 330.0, "value": 1.0}, {"start": 0, "end": 300, "value": 0.1},
                {"start": 330, "end": 600, "value": 0.1}]
        scores = highlights.score_timeline(None, 600, heat)
        segs = highlights.pick_segments(scores, 600, 30, 1)
        self.assertAlmostEqual(segs[0].start, 300, delta=1)

    def test_short_and_flat(self):
        self.assertEqual(len(highlights.pick_segments(np.zeros(40), 20, 30, 5)), 1)
        segs = highlights.pick_segments(np.zeros(240), 120, 30, 5)
        self.assertEqual(len(segs), 4)  # 120 с / 30 с = максимум 4 клипа
        starts = [s.start for s in segs]
        self.assertEqual(len(set(starts)), 4)
        self.assertTrue(all(s.end <= 120 for s in segs))

    def test_download_uses_cache_concurrently(self):
        async def t():
            with tempfile.TemporaryDirectory() as d:
                cache = Path(d)
                (cache / "abcdefghijk.mp4").write_bytes(b"1" * 10)
                events = []
                tok = CancelToken()
                res = await asyncio.gather(*[downloader.download("u", "abcdefghijk", cache, tok,
                                                                 lambda f, m: events.append(f)) for _ in range(3)])
                self.assertTrue(all(r.name == "abcdefghijk.mp4" for r in res))
                self.assertEqual(events, [1.0, 1.0, 1.0])
                self.assertEqual(downloader._locks, {})
        run(t())

    def test_stream_parsing_and_segment_cmd(self):
        info = {"id": "abcdefghijk", "title": "T", "duration": 900,
                "heatmap": [{"start_time": 0, "end_time": 10, "value": 0.5}],
                "requested_formats": [
                    {"vcodec": "avc1", "acodec": "none", "url": "https://g/v", "http_headers": {"User-Agent": "UA"}},
                    {"vcodec": "none", "acodec": "mp4a", "url": "https://g/a", "abr": 128}],
                "formats": [{"vcodec": "none", "acodec": "opus", "url": "https://g/low", "abr": 48, "protocol": "https"},
                            {"vcodec": "none", "acodec": "mp4a", "url": "https://g/a", "abr": 128, "protocol": "https"}]}
        st = downloader.parse_streams(info)
        self.assertEqual((st.video_url, st.audio_url, st.analysis_url), ("https://g/v", "https://g/a", "https://g/low"))
        self.assertEqual(st.duration, 900)
        out = Path("/t/seg.mp4")
        cmd = downloader.build_segment_cmd(st, 99.0, 32.0, out)
        self.assertEqual(cmd.count("-i"), 2)
        self.assertEqual(cmd.count("-ss"), 2)                    # seek до -i → качается только отрезок
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertIn("copy", cmd)                               # без перекодирования
        self.assertEqual(cmd[-1], str(out))
        self.assertIn("User-Agent: UA\r\n", cmd)
        with self.assertRaises(downloader.StreamsUnavailable):
            downloader.parse_streams({"id": "x"})
        downloader.configure("", "socks5://h:1")
        self.assertFalse(downloader.can_stream())
        downloader.configure("", "http://h:1")
        self.assertIn("-http_proxy", downloader.net_input_args({}))
        downloader.configure("", "")
        self.assertTrue(downloader.can_stream())

    def test_extract_url(self):
        ok = ["https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtu.be/dQw4w9WgXcQ?t=10",
              "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ",
              "смотри https://www.youtube.com/live/dQw4w9WgXcQ?si=x"]
        for u in ok:
            self.assertEqual(downloader.extract_url(u), ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"), u)
        for u in ["https://vimeo.com/123", "hello", "", None]:
            self.assertIsNone(downloader.extract_url(u))


# ----------------------------------------------------------------- субтитры и ffmpeg-граф
class SubtitleRenderTests(TmpMixin, unittest.TestCase):
    def test_ass(self):
        words = [(0.0, 0.3, "Привет,"), (0.3, 0.6, "это"), (0.6, 0.9, "{тест}"), (0.9, 1.2, "субтитров."),
                 (3.0, 3.4, "Новая"), (3.4, 3.8, "фраза")]
        groups = group_words(words)
        self.assertGreaterEqual(len(groups), 2)
        path = self.tmp / "s.ass"
        n = build_ass(words, path, clip_duration=5, y_pos=760)
        self.assertEqual(n, len(words))
        text = path.read_text(encoding="utf-8")
        self.assertIn("PlayResX: 720", text)
        self.assertIn("ПРИВЕТ,", text)
        self.assertNotIn("{тест}", text.upper())   # фигурные скобки экранированы
        times = re.findall(r"Dialogue: 0,(\d:\d\d:\d\d\.\d\d),(\d:\d\d:\d\d\.\d\d)", text)
        self.assertEqual(len(times), n)
        to_s = lambda ts: int(ts[0]) * 3600 + int(ts[2:4]) * 60 + float(ts[5:])  # noqa: E731
        for a, b in times:
            self.assertLess(to_s(a), to_s(b))

    @staticmethod
    def _check_graph(fc: str, maps: list[str]) -> None:
        defined, used = {}, []
        for chain in fc.split(";"):
            ins = re.findall(r"^((?:\[[^\]]+\])+)", chain)
            outs = re.findall(r"((?:\[[^\]]+\])+)$", chain)
            in_labels = re.findall(r"\[([^\]]+)\]", ins[0]) if ins else []
            out_labels = re.findall(r"\[([^\]]+)\]", outs[0]) if outs else []
            # метки посреди цепочки (split=2[m0][m1] в составе той же цепочки)
            used += [l for l in in_labels if not re.fullmatch(r"\d+:[va]", l)]
            for l in out_labels:
                assert l not in defined, f"метка {l} определена дважды"
                defined[l] = chain
        for l in used:
            assert l in defined, f"метка [{l}] не определена: {fc}"
        for m in maps:
            assert m.strip("[]") in defined, m
        unused = set(defined) - set(used) - {m.strip("[]") for m in maps}
        assert not unused, f"неиспользованные выходы {unused}"

    def test_build_command_variants(self):
        base = dict(src=Path("/v/src.mp4"), start=12.5, duration=30, out=self.tmp / "o.mp4", workdir=self.tmp)
        variants = [
            {},
            {"ass_name": "clip1.ass", "fonts_dir": Path("/fonts")},
            {"filler_lavfi": True, "ass_name": "c.ass", "music_lavfi": 1},
            {"filler": Path("/f.mp4"), "filler_offset": 3.0, "framing": "blur", "music": Path("/m.mp3")},
            {"filler": Path("/f.mp4"), "ad": Path("/ad.png"), "ad_start": 13.5, "ad_duration": 3, "has_audio": False,
             "ass_name": "c.ass", "music": Path("/m.mp3")},
            {"ad": Path("/ad.mp4"), "ad_is_video": True, "ad_start": 5, "ad_duration": 2, "framing": "blur"},
        ]
        for v in variants:
            spec = renderer.RenderSpec(**base, **v)
            args = renderer.build_command(spec)
            fc = args[args.index("-filter_complex") + 1]
            maps = [args[i + 1] for i, a in enumerate(args) if a == "-map"]
            self._check_graph(fc, maps)
            n_inputs = args.count("-i")
            refs = {int(x) for x in re.findall(r"\[(\d+):[va]\]", fc)}
            self.assertEqual(refs, set(range(n_inputs)), (v, fc))   # каждый вход используется
            self.assertEqual(args[-1], str(spec.out))
            self.assertIn("720", fc)
            if v.get("ad"):
                self.assertIn("enable='between(t,", fc)
            if spec.filler_enabled:
                self.assertIn("vstack", fc)
                self.assertIn(f"{renderer.W}:{renderer.TOP_H}", fc)
            if v.get("ass_name"):
                self.assertIn("ass=", fc)
            if v.get("music") or v.get("music_lavfi"):
                self.assertIn("amix", fc)

    def test_ad_window_and_probe(self):
        self.assertEqual(renderer.ad_window(30, 3), (13.5, 3.0))
        self.assertEqual(renderer.ad_window(15, 5), (5.0, 5.0))  # 15 с клип: баннер ровно 5 с, 5–10 с
        self.assertEqual(renderer.ad_window(30, 5), (12.5, 5.0))
        self.assertEqual(renderer.ad_window(60, 5), (27.5, 5.0))
        self.assertEqual(renderer.ad_window(7, 5), (2.0, 3.0))   # слишком короткий клип: по 2 с видео вокруг
        info = ff.parse_probe({"format": {"duration": "61.5"}, "streams": [
            {"codec_type": "video", "width": 1280, "height": 720},
            {"codec_type": "audio"}]})
        self.assertEqual((info.duration, info.width, info.height, info.has_audio), (61.5, 1280, 720, True))
        info = ff.parse_probe({"format": {}, "streams": [{"codec_type": "video", "width": 1920, "height": 1080,
                                                          "duration": "5", "side_data_list": [{"rotation": -90}]}]})
        self.assertEqual((info.width, info.height, info.has_audio), (1080, 1920, False))


# ----------------------------------------------------------------- очередь + конвейер (полный прогон)
class FakeNotifier:
    def __init__(self):
        self.statuses: list[tuple] = []
        self.edits: list[tuple] = []
        self.videos: list[tuple] = []
        self.admin: list[str] = []
        self.deleted: list[tuple] = []
        self._mid = 100

    async def send_status(self, chat_id, text, task_id=None, final=False):
        self._mid += 1
        self.statuses.append((chat_id, text, task_id, final))
        return self._mid

    async def edit_status(self, chat_id, message_id, text, task_id=None, final=False):
        self.edits.append((chat_id, message_id, text, task_id, final))
        return True

    async def send_video(self, chat_id, path, thumb, caption, duration):
        assert Path(path).exists(), "видео должно существовать в момент отправки"
        self.videos.append((chat_id, Path(path).name, caption, duration))

    async def notify_admins(self, text):
        self.admin.append(text)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class FakeTranscriber:
    def __init__(self):
        self.calls = 0

    async def transcribe(self, wav, language=None, cancelled=lambda: False):
        self.calls += 1
        await asyncio.sleep(0.01)
        return [(0.2, 0.6, "Привет"), (0.6, 1.0, "мир"), (1.5, 2.0, "это"), (2.0, 2.6, "NYSHORTS")], "ru"


class PipelineQueueTests(TmpMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.settings.progress_interval = 0.05
        self.settings.max_parallel_tasks = 2
        self.settings.task_max_attempts = 2
        self.orig = {
            "download": pl.downloader.download, "probe": pl.ff.probe, "energy": pl.highlights.audio_energy,
            "run_ffmpeg": pl.ff.run_ffmpeg, "render": pl.render_clip, "thumb": pl.make_thumbnail, "fit": pl.fit_size,
            "dl_delay": pl.DOWNLOAD_RETRY_DELAY, "r_delay": pl.RENDER_RETRY_DELAY,
            "resolve": pl.downloader.resolve_streams, "segment": pl.downloader.download_segment,
        }
        self.streams_ok = False          # по умолчанию прямых ссылок нет → полный режим
        self.segment_fail_all = False
        self.segment_calls: list = []
        self.full_downloads = 0
        self.energy_inputs: list = []

        async def fake_resolve(url):
            if not self.streams_ok:
                raise pl.downloader.StreamsUnavailable("no direct urls")
            return pl.downloader.StreamInfo(video_id="x", title="T", duration=600, video_url="https://v/vid",
                                            audio_url="https://v/aud", analysis_url="https://v/light",
                                            heatmap=[{"start": 300, "end": 320, "value": 1.0}])

        async def fake_segment(streams, start, duration, out, token, on_progress=None):
            self.segment_calls.append((round(start, 2), round(duration, 2)))
            if self.segment_fail_all:
                raise RuntimeError("403")
            out.write_bytes(b"s" * 500)
            if on_progress:
                on_progress(1.0)
            return out
        pl.DOWNLOAD_RETRY_DELAY = 0.01
        pl.RENDER_RETRY_DELAY = 0.01
        self.render_specs: list = []
        self.render_full: list = []
        self.download_failures = 0
        self.render_delay = 0.02
        self.fail_render_with_subs = False
        self.always_fail = False

        async def fake_download(url, video_id, cache_dir, token, on_progress):
            if self.download_failures > 0:
                self.download_failures -= 1
                raise RuntimeError("network glitch")
            if self.always_fail:
                raise RuntimeError("permanent bug")
            self.full_downloads += 1
            on_progress(0.5, "видео: 5 МБ")
            p = cache_dir / f"{video_id}.mp4"
            p.write_bytes(b"x" * 1000)
            on_progress(1.0, "готово")
            return p

        async def fake_probe(path):
            return ff.MediaInfo(duration=600, width=1280, height=720, has_audio=True, has_video=True)

        async def fake_energy(src, token, duration, on_progress=None, input_args=None):
            self.energy_inputs.append((str(src), input_args))
            n = int(duration / highlights.HOP)
            e = np.full(n, -40, dtype=np.float32)
            for p in (50, 150, 300, 420, 550):
                e[int(p / highlights.HOP):int((p + 20) / highlights.HOP)] = -10
            if on_progress:
                on_progress(1.0)
            return e

        async def fake_run_ffmpeg(args, token=None, duration=0.0, on_progress=None, cwd=None):
            if token:
                token.raise_if_cancelled()
            Path(args[-1]).write_bytes(b"RIFF")

        async def fake_render(spec, token, on_progress=None):
            self.render_specs.append((spec.ass_name, spec.filler_lavfi, spec.music_lavfi, spec.ad))
            self.render_full.append(spec)
            if self.fail_render_with_subs and spec.ass_name:
                raise ff.FFmpegError("libass error")
            assert spec.ass_name is None or (spec.workdir / spec.ass_name).exists()
            steps = 4
            for i in range(steps):
                await asyncio.sleep(self.render_delay / steps)
                token.raise_if_cancelled()
                if on_progress:
                    on_progress((i + 1) / steps)
            spec.out.write_bytes(b"\x00" * 2048)
            return spec.out

        async def fake_thumb(video, thumb, at, token):
            return None

        async def fake_fit(video, duration, max_bytes, preset, threads, token):
            return video

        pl.downloader.download = fake_download
        pl.ff.probe = fake_probe
        pl.highlights.audio_energy = fake_energy
        pl.ff.run_ffmpeg = fake_run_ffmpeg
        pl.render_clip = fake_render
        pl.make_thumbnail = fake_thumb
        pl.fit_size = fake_fit
        pl.downloader.resolve_streams = fake_resolve
        pl.downloader.download_segment = fake_segment

    def tearDown(self):
        o = self.orig
        pl.downloader.download, pl.ff.probe, pl.highlights.audio_energy = o["download"], o["probe"], o["energy"]
        pl.ff.run_ffmpeg, pl.render_clip, pl.make_thumbnail, pl.fit_size = (o["run_ffmpeg"], o["render"],
                                                                             o["thumb"], o["fit"])
        pl.DOWNLOAD_RETRY_DELAY, pl.RENDER_RETRY_DELAY = o["dl_delay"], o["r_delay"]
        pl.downloader.resolve_streams, pl.downloader.download_segment = o["resolve"], o["segment"]
        super().tearDown()

    async def _env(self):
        db = Database(self.settings.db_path)
        await db.init()
        notifier = FakeNotifier()
        assets = Assets(self.settings, db)
        pipe = pl.Pipeline(self.settings, db, FakeTranscriber(), assets)
        mgr = TaskManager(self.settings, db, pipe, notifier)
        mgr.requeue_delay = 0.05
        return db, notifier, assets, pipe, mgr

    async def _submit(self, db, mgr, uid, vid="abcdefghijk", clip_len=30):
        user = await db.ensure_user(uid, f"u{uid}")
        tariff = db.effective_tariff(user)
        info = {"id": vid, "title": f"Видео {uid}", "duration": 600, "is_live": False}
        opts = {"subs": user["subs"], "music": user["music"], "filler": user["filler"], "framing": user["framing"]}
        return await mgr.submit(user, tariff, uid, f"https://youtu.be/{vid}", info, clip_len, opts)

    async def _wait(self, db, task_ids, statuses=("done", "failed", "cancelled"), timeout=15):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            rows = [await db.get_task(t) for t in task_ids]
            if all(r["status"] in statuses for r in rows):
                return rows
            await asyncio.sleep(0.02)
        raise AssertionError(f"timeout: {[ (r['id'], r['status']) for r in rows]}")

    def test_full_flow_three_users(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            await db.ensure_user(2)
            await db.set_tariff(2, "pro", 30)       # приоритетный пользователь
            shutil.copy(ROOT / "assets/ad/default_banner.png", self.settings.ad_dir / "default_banner.png")
            ids = [await self._submit(db, mgr, uid, vid=f"vid{uid:08d}") for uid in (1, 2, 3)]
            self.assertEqual(mgr.position(ids[1]), 1)   # PRO обгоняет Free в очереди
            await mgr.start()
            rows = await self._wait(db, ids)
            await mgr.stop()
            for r, n in zip(rows, (5, 8, 5)):          # VIP получает 8 Shorts вместо 5
                self.assertEqual(r["status"], "done", r)
                self.assertEqual(r["clips_sent"], n)
                self.assertEqual(json.loads(r["sent_idx"]), list(range(1, n + 1)))
            self.assertEqual(len(notifier.videos), 18)
            caption = notifier.videos[0][2]
            self.assertIn("Момент #", caption)
            finals = [s for s in notifier.statuses if s[3]]
            self.assertEqual(len(finals), 3)
            self.assertTrue(all("Готово" in s[1] for s in finals))
            # прогресс отображался, временные папки удалены
            self.assertTrue(any("%" in e[2] for e in notifier.edits))
            self.assertEqual(list(self.settings.tmp_dir.iterdir()), [])
            # субтитры, процедурная залипалка, встроенная музыка и баннер (Free) реально передавались в рендер
            self.assertTrue(all(s[0] for s in self.render_specs))
            self.assertTrue(all(s[1] for s in self.render_specs))
            self.assertTrue(all(s[2] in (1, 2) for s in self.render_specs))
            self.assertEqual(sum(1 for s in self.render_specs if s[3] is not None), 10)  # 2 Free × 5 клипов
            self.assertEqual((await db.get_user(1))["total_shorts"], 5)
            await db.close()
        run(t())

    def test_segments_mode_downloads_only_moments(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.streams_ok = True
            tid = await self._submit(db, mgr, 1)
            await mgr.start()
            rows = await self._wait(db, [tid])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "done")
            self.assertEqual(rows[0]["clips_sent"], 5)
            self.assertEqual(self.full_downloads, 0)                 # видео целиком НЕ скачивалось
            self.assertEqual(len(self.segment_calls), 5)             # только 5 отрезков
            self.assertTrue(all(d == 32.0 for _, d in self.segment_calls))   # 30 с + по 1 с запаса
            self.assertTrue(all(sp.start == 1.0 for sp in self.render_full))  # рендер от начала фрагмента
            self.assertTrue(all(sp.src.name.startswith("seg") for sp in self.render_full))
            self.assertEqual(self.energy_inputs[0][0], "https://v/light")     # анализ — лёгкий аудиопоток
            self.assertIn("-reconnect", self.energy_inputs[0][1])
            final = [s[1] for s in notifier.statuses if s[3]][0]
            self.assertIn("только фрагменты", final)
            self.assertEqual(list(self.settings.tmp_dir.iterdir()), [])
            self.assertEqual(list(self.settings.cache_dir.glob("*.mp4")), [])
            await db.close()
        run(t())

    def test_segment_failure_falls_back_to_full(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.streams_ok = True
            self.segment_fail_all = True             # YouTube отдаёт 403 на фрагменты
            tid = await self._submit(db, mgr, 1)
            await mgr.start()
            rows = await self._wait(db, [tid])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "done")
            self.assertEqual(rows[0]["clips_sent"], 5)
            self.assertEqual(self.full_downloads, 1)                 # один полный откат на всю задачу
            self.assertTrue(all(sp.src.suffix == ".mp4" and not sp.src.name.startswith("seg")
                                for sp in self.render_full))
            await db.close()
        run(t())

    def test_full_mode_setting(self):
        async def t():
            self.settings.download_mode = "full"
            db, notifier, assets, pipe, mgr = await self._env()
            self.streams_ok = True
            tid = await self._submit(db, mgr, 1)
            await mgr.start()
            rows = await self._wait(db, [tid])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "done")
            self.assertEqual((self.full_downloads, len(self.segment_calls)), (1, 0))
            await db.close()
        run(t())

    def test_banner_5s_bot_ad_and_user_banner(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.streams_ok = True
            shutil.copy(ROOT / "assets/ad/default_banner.png", self.settings.ad_dir / "default_banner.png")
            await db.ensure_user(2)
            await db.set_tariff(2, "plus", 30)        # «Безлимит + Баннер»
            own = self.settings.user_banner_dir / "2.png"
            shutil.copy(ROOT / "assets/ad/default_banner.png", own)
            await db.update_user(2, own_banner=str(own), banner_on=1)
            t1 = await self._submit(db, mgr, 1, vid="aaaaaaaaaaa", clip_len=15)
            t2 = await self._submit(db, mgr, 2, vid="bbbbbbbbbbb", clip_len=15)
            await mgr.start()
            await self._wait(db, [t1, t2])
            await mgr.stop()
            self.assertEqual(len(self.render_full), 10)
            for sp in self.render_full:
                self.assertIsNotNone(sp.ad)
                self.assertEqual((sp.ad_start, sp.ad_duration), (5.0, 5.0))   # 5 секунд в середине
            self.assertEqual(sum(1 for sp in self.render_full if sp.ad == own), 5)   # 100 ⭐ — свой баннер
            u2 = await db.get_user(2)
            self.assertIsNone(await assets.banner_for(TARIFFS["start"], u2, 5))      # 50 ⭐ — без баннера
            self.assertEqual((await assets.banner_for(TARIFFS["pro"], u2, 5)).path, own)  # VIP — свой баннер
            await db.update_user(2, banner_on=0)
            self.assertIsNone(await assets.banner_for(TARIFFS["pro"], await db.get_user(2), 5))
            await db.close()
        run(t())

    def test_settings_respected_and_degradation(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            await db.ensure_user(5)
            await db.update_user(5, music=0, filler=0)
            self.fail_render_with_subs = True        # libass «ломается» → клип собирается без субтитров
            tid = await self._submit(db, mgr, 5)
            await mgr.start()
            rows = await self._wait(db, [tid])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "done")
            self.assertEqual(rows[0]["clips_sent"], 5)
            ok_specs = [s for s in self.render_specs if s[0] is None]
            self.assertEqual(len(ok_specs), 5)
            self.assertTrue(all(not s[1] and s[2] == 0 for s in self.render_specs))  # без залипалки и музыки
            await db.close()
        run(t())

    def test_cancel_running_and_queued(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.settings.max_parallel_tasks = 1
            self.render_delay = 0.5
            t1 = await self._submit(db, mgr, 1)
            t2 = await self._submit(db, mgr, 2, vid="zzzzzzzzzzz")
            self.assertEqual(await mgr.cancel(t1, 999), "forbidden")
            await mgr.start()
            for _ in range(200):
                if t1 in mgr.running:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(await mgr.cancel(t2, 2), "cancelled")      # из очереди
            self.assertEqual(await mgr.cancel(t1, 1), "cancelling")     # во время работы
            rows = await self._wait(db, [t1, t2])
            await mgr.stop()
            self.assertEqual([r["status"] for r in rows], ["cancelled", "cancelled"])
            self.assertTrue(any("отменена" in s[1] for s in notifier.statuses if s[3]))
            self.assertEqual(await db.count_today_tasks(2), 0)   # лимит не списан
            self.assertEqual(list(self.settings.tmp_dir.iterdir()), [])
            await db.close()
        run(t())

    def test_retries_and_failures(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.download_failures = 2               # сеть «моргнула» дважды — повторы спасают
            t1 = await self._submit(db, mgr, 1)
            await mgr.start()
            rows = await self._wait(db, [t1])
            self.assertEqual(rows[0]["status"], "done")
            self.always_fail = True                  # постоянная ошибка → перезапуск задачи → failed + админ
            t2 = await self._submit(db, mgr, 2, vid="zzzzzzzzzzz")
            rows = await self._wait(db, [t2])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "failed")
            self.assertEqual(rows[0]["attempts"], self.settings.task_max_attempts)
            self.assertTrue(notifier.admin)
            self.assertTrue(any("перезапуск" in e[2] for e in notifier.edits))
            await db.close()
        run(t())

    def test_recovery_after_restart_and_resume(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            await db.ensure_user(1)
            # задача «зависла» в running после падения процесса, 2 ролика уже были отправлены
            tid = await db.create_task(1, 1, "https://youtu.be/abcdefghijk", "abcdefghijk", "T", 600, 30,
                                       {"subs": 1, "music": 1, "filler": 1, "framing": "crop"}, 0)
            await db.update_task(tid, status="running", attempts=1, sent_idx="[1, 2]", clips_sent=2)
            await mgr.start()
            rows = await self._wait(db, [tid])
            await mgr.stop()
            self.assertEqual(rows[0]["status"], "done")
            self.assertEqual(rows[0]["clips_sent"], 5)
            self.assertEqual(len(notifier.videos), 3)     # повторно отправлены только недостающие
            self.assertTrue(any("перезапущен" in s[1] for s in notifier.statuses))
            await db.close()
        run(t())

    def test_graceful_shutdown_requeues(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            self.render_delay = 2.0
            tid = await self._submit(db, mgr, 1)
            await mgr.start()
            for _ in range(300):
                if tid in mgr.running and mgr.running[tid].progress.stage == "clips":
                    break
                await asyncio.sleep(0.01)
            await mgr.stop()
            row = await db.get_task(tid)
            self.assertEqual(row["status"], "queued")     # будет восстановлена при следующем запуске
            self.assertEqual(row["attempts"], 0)
            await db.close()
        run(t())

    def test_limits(self):
        async def t():
            db, notifier, assets, pipe, mgr = await self._env()
            await self._submit(db, mgr, 1, vid="aaaaaaaaaaa")
            with self.assertRaises(LimitError):           # Free: 1 активная задача
                await self._submit(db, mgr, 1, vid="bbbbbbbbbbb")
            for v in "cdef":                               # Free: всего 5 видео в сутки
                await db.q("UPDATE tasks SET status='done' WHERE user_id=1")
                await self._submit(db, mgr, 1, vid=v * 11)
            await db.q("UPDATE tasks SET status='done' WHERE user_id=1")
            self.assertEqual(await db.count_today_tasks(1), 5)
            with self.assertRaises(LimitError):
                await self._submit(db, mgr, 1, vid="ggggggggggg")
            # безлимит 50 ⭐: лимит в сутки не действует
            await db.set_tariff(1, "start", 30)
            for v in "hijklm":
                await self._submit(db, mgr, 1, vid=v * 11)
                await db.q("UPDATE tasks SET status='done' WHERE user_id=1")
            self.assertEqual(await db.count_today_tasks(1), 11)
            user = await db.ensure_user(9)
            with self.assertRaises(LimitError):           # длительность исходника
                await mgr.submit(user, TARIFFS["free"], 9, "u", {"id": "x" * 11, "title": "t",
                                                                 "duration": 3600, "is_live": False}, 30, {})
            await db.close()
        run(t())


# ----------------------------------------------------------------- прочее
class MiscTests(TmpMixin, unittest.TestCase):
    def test_janitor(self):
        tmp, cache = self.settings.tmp_dir, self.settings.cache_dir
        old, active, fresh = tmp / "task_1", tmp / "task_2", tmp / "task_3"
        for d in (old, active, fresh):
            d.mkdir()
            (d / "f.bin").write_bytes(b"0" * 1000)
        past = time.time() - 10 * 3600
        for d in (old, active):
            os.utime(d, (past, past))
        (cache / "oldvid.mp4").write_bytes(b"0" * 5000)
        os.utime(cache / "oldvid.mp4", (past, past))
        (cache / "busyvid.mp4").write_bytes(b"0" * 5000)
        os.utime(cache / "busyvid.mp4", (past, past))
        j = Janitor(tmp, cache, 3, 2, 0, lambda: {2}, lambda: {"busyvid"})
        freed = j.clean_once()
        self.assertGreater(freed, 0)
        self.assertFalse(old.exists())
        self.assertTrue(active.exists() and fresh.exists())
        self.assertFalse((cache / "oldvid.mp4").exists())
        self.assertTrue((cache / "busyvid.mp4").exists())
        j.clean_once(force=True)
        self.assertFalse(fresh.exists())
        self.assertTrue(active.exists())

    def test_scheduler(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            await db.ensure_user(1)
            await db.ensure_user(2)
            await db.set_tariff(1, "start", 30)
            await db.q("UPDATE users SET tariff_until=? WHERE user_id=1", (now() + 3600,))
            await db.set_tariff(2, "pro", 30)
            await db.q("UPDATE users SET tariff_until=? WHERE user_id=2", (now() - 5,))
            sent = []

            async def send(uid, text):
                sent.append((uid, text))
            sch = Scheduler(db, send)
            await sch.tick()
            await sch.tick()  # повторно не уведомляет
            self.assertEqual(sorted(u for u, _ in sent), [1, 2])
            self.assertEqual((await db.get_user(2))["tariff"], "free")
            await db.close()
        run(t())

    def test_assets_ad_and_music(self):
        async def t():
            db = Database(self.settings.db_path)
            await db.init()
            a = Assets(self.settings, db)
            self.assertIsNone(await a.ad_for(TARIFFS["free"]))    # нет файла
            shutil.copy(ROOT / "assets/ad/default_banner.png", self.settings.ad_dir / "default_banner.png")
            ad = await a.ad_for(TARIFFS["free"])
            self.assertIsNotNone(ad)
            self.assertFalse(ad.is_video)
            self.assertIsNone(await a.ad_for(TARIFFS["pro"]))     # платные — без рекламы
            await db.set_setting("ad_mode", "all")
            self.assertIsNotNone(await a.ad_for(TARIFFS["pro"]))
            await db.set_setting("ad_enabled", "0")
            self.assertIsNone(await a.ad_for(TARIFFS["free"]))
            (self.settings.music_dir / "a.mp3").write_bytes(b"1")
            (self.settings.music_dir / "readme.txt").write_text("x")
            self.assertEqual([p.name for p in a.list_music()], ["a.mp3"])
            await db.close()
        run(t())

    def test_retry_and_cancel_token(self):
        async def t():
            calls = {"n": 0}

            async def flaky():
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError("x")
                return 42
            self.assertEqual(await retry_async(flaky, attempts=3, base_delay=0.001), 42)

            async def user_err():
                calls["n"] += 1
                raise UserFacingError("private")
            calls["n"] = 0
            with self.assertRaises(UserFacingError):
                await retry_async(user_err, attempts=3, base_delay=0.001)
            self.assertEqual(calls["n"], 1)   # пользовательские ошибки не повторяются
            tok = CancelToken()
            tok.cancel("user")
            with self.assertRaises(TaskCancelled):
                await retry_async(flaky, token=tok)
        run(t())

    def test_progress_render(self):
        p = Progress(1, "Тест <b>", 125)
        p.set_stage("download")
        p.set_download(0.5, "видео: 10 МБ")
        self.assertAlmostEqual(p.overall(), 0.125)
        p.set_stage("clips")
        p.clips_total = 5
        p.set_clip(1, 1.0)
        txt = p.render()
        self.assertIn("&lt;b&gt;", txt)
        self.assertIn("%", txt)


if __name__ == "__main__":
    unittest.main()
