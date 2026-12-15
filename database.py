"""SQLite-хранилище NYSHORTS (WAL, одно соединение, вызовы в пуле потоков)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import TARIFFS, Tariff

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT    DEFAULT '',
    first_name      TEXT    DEFAULT '',
    balance         INTEGER DEFAULT 0,
    tariff          TEXT    DEFAULT 'free',
    tariff_until    INTEGER DEFAULT 0,
    banned          INTEGER DEFAULT 0,
    clip_len        INTEGER DEFAULT 30,
    subs            INTEGER DEFAULT 1,
    music           INTEGER DEFAULT 1,
    filler          INTEGER DEFAULT 1,
    framing         TEXT    DEFAULT 'blur',
    notify          INTEGER DEFAULT 1,
    own_music       TEXT    DEFAULT '',
    own_banner      TEXT    DEFAULT '',
    banner_on       INTEGER DEFAULT 1,
    expiry_notified INTEGER DEFAULT 0,
    total_shorts    INTEGER DEFAULT 0,
    created_at      INTEGER DEFAULT 0,
    last_seen       INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    chat_id     INTEGER NOT NULL,
    url         TEXT    NOT NULL,
    video_id    TEXT    DEFAULT '',
    title       TEXT    DEFAULT '',
    duration    REAL    DEFAULT 0,
    clip_len    INTEGER DEFAULT 30,
    options     TEXT    DEFAULT '{}',
    status      TEXT    DEFAULT 'queued',
    stage       TEXT    DEFAULT '',
    error       TEXT    DEFAULT '',
    attempts    INTEGER DEFAULT 0,
    priority    INTEGER DEFAULT 0,
    message_id  INTEGER DEFAULT 0,
    clips_sent  INTEGER DEFAULT 0,
    sent_idx    TEXT    DEFAULT '[]',
    created_at  INTEGER DEFAULT 0,
    started_at  INTEGER DEFAULT 0,
    finished_at INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, created_at);
CREATE TABLE IF NOT EXISTS promocodes (
    code        TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,          -- balance | tariff
    amount      INTEGER DEFAULT 0,
    tariff      TEXT    DEFAULT '',
    days        INTEGER DEFAULT 0,
    max_uses    INTEGER DEFAULT 0,      -- 0 = без ограничений
    used        INTEGER DEFAULT 0,
    expires_at  INTEGER DEFAULT 0,      -- 0 = бессрочно
    created_at  INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS promo_uses (
    code    TEXT    NOT NULL,
    user_id INTEGER NOT NULL,
    used_at INTEGER DEFAULT 0,
    PRIMARY KEY (code, user_id)
);
CREATE TABLE IF NOT EXISTS payments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    amount     INTEGER NOT NULL,
    currency   TEXT    DEFAULT 'XTR',
    charge_id  TEXT    UNIQUE,
    payload    TEXT    DEFAULT '',
    refunded   INTEGER DEFAULT 0,
    created_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS purchases (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    tariff     TEXT    NOT NULL,
    price      INTEGER NOT NULL,
    days       INTEGER NOT NULL,
    created_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Миграции для баз, созданных предыдущими версиями
USER_MIGRATIONS = {
    "own_banner": "ALTER TABLE users ADD COLUMN own_banner TEXT DEFAULT ''",
    "banner_on": "ALTER TABLE users ADD COLUMN banner_on INTEGER DEFAULT 1",
}

USER_SETTING_FIELDS = {"clip_len", "subs", "music", "filler", "framing", "notify", "own_music", "own_banner", "banner_on",
                       "expiry_notified", "username", "first_name"}
TASK_FIELDS = {"video_id", "title", "duration", "status", "stage", "error", "attempts", "message_id",
               "clips_sent", "sent_idx", "started_at", "finished_at", "options", "priority"}
ACTIVE_STATUSES = ("queued", "running")


def now() -> int:
    return int(time.time())


def day_start(ts: float | None = None) -> int:
    lt = time.localtime(ts if ts is not None else time.time())
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))


class PromoError(Exception):
    pass


class BalanceError(Exception):
    pass


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ---------- низкий уровень ----------
    def _connect(self) -> sqlite3.Connection:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _init_sync(self) -> None:
        self._conn = self._connect()
        with self._lock:
            self._conn.executescript(SCHEMA)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(users)").fetchall()}
            for name, ddl in USER_MIGRATIONS.items():
                if name not in cols:
                    self._conn.execute(ddl)
            # Однократно: всем переключаем кадр на «размытый фон» (видно всё видео, размытые полосы сверху и снизу)
            done = self._conn.execute("SELECT value FROM settings WHERE key='migr_blur_default'").fetchone()
            if not done:
                if "framing" in cols:
                    self._conn.execute("UPDATE users SET framing='blur'")
                self._conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('migr_blur_default', '1')")
            self._conn.commit()

    async def init(self) -> None:
        await asyncio.to_thread(self._init_sync)

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await asyncio.to_thread(conn.close)

    def _run(self, sql: str, params: tuple | list = (), fetch: str | None = None) -> Any:
        assert self._conn is not None, "Database.init() не вызван"
        with self._lock:
            cur = self._conn.execute(sql, params)
            if fetch == "one":
                row = cur.fetchone()
                return dict(row) if row else None
            if fetch == "all":
                return [dict(r) for r in cur.fetchall()]
            if fetch == "val":
                row = cur.fetchone()
                return row[0] if row else None
            if fetch == "id":
                return cur.lastrowid
            return cur.rowcount

    async def q(self, sql: str, params: tuple | list = (), fetch: str | None = None) -> Any:
        return await asyncio.to_thread(self._run, sql, params, fetch)

    def _tx_sync(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        assert self._conn is not None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return result

    async def tx(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        return await asyncio.to_thread(self._tx_sync, fn)

    # ---------- пользователи ----------
    async def get_user(self, user_id: int) -> dict | None:
        return await self.q("SELECT * FROM users WHERE user_id=?", (user_id,), "one")

    async def ensure_user(self, user_id: int, username: str = "", first_name: str = "") -> dict:
        ts = now()
        await self.q(
            "INSERT INTO users(user_id, username, first_name, created_at, last_seen) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name, "
            "last_seen=excluded.last_seen",
            (user_id, username or "", first_name or "", ts, ts),
        )
        return await self.get_user(user_id)  # type: ignore[return-value]

    async def update_user(self, user_id: int, **fields: Any) -> None:
        bad = set(fields) - USER_SETTING_FIELDS
        if bad:
            raise ValueError(f"Недопустимые поля: {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await self.q(f"UPDATE users SET {cols} WHERE user_id=?", (*fields.values(), user_id))

    async def set_banned(self, user_id: int, banned: bool) -> bool:
        return await self.q("UPDATE users SET banned=? WHERE user_id=?", (int(banned), user_id)) > 0

    async def add_balance(self, user_id: int, amount: int) -> int:
        def fn(c: sqlite3.Connection) -> int:
            row = c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                raise BalanceError("Пользователь не найден")
            new = row[0] + amount
            if new < 0:
                new = 0
            c.execute("UPDATE users SET balance=? WHERE user_id=?", (new, user_id))
            return new
        return await self.tx(fn)

    async def all_user_ids(self, include_banned: bool = False) -> list[int]:
        sql = "SELECT user_id FROM users" + ("" if include_banned else " WHERE banned=0")
        return [r["user_id"] for r in await self.q(sql, (), "all")]

    @staticmethod
    def effective_tariff(user: dict | None) -> Tariff:
        if not user:
            return TARIFFS["free"]
        code = user.get("tariff") or "free"
        if code != "free" and int(user.get("tariff_until") or 0) < now():
            return TARIFFS["free"]
        return TARIFFS.get(code, TARIFFS["free"])

    @staticmethod
    def _grant_tariff(c: sqlite3.Connection, user_id: int, code: str, days: int) -> int:
        row = c.execute("SELECT tariff, tariff_until FROM users WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            raise BalanceError("Пользователь не найден")
        base = now()
        if row["tariff"] == code and int(row["tariff_until"] or 0) > base:
            base = int(row["tariff_until"])
        until = base + days * 86400
        c.execute("UPDATE users SET tariff=?, tariff_until=?, expiry_notified=0 WHERE user_id=?",
                  (code, until, user_id))
        return until

    async def buy_tariff(self, user_id: int, code: str) -> dict:
        tariff = TARIFFS.get(code)
        if tariff is None or tariff.price <= 0:
            raise BalanceError("Тариф недоступен для покупки")

        def fn(c: sqlite3.Connection) -> dict:
            row = c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                raise BalanceError("Пользователь не найден")
            if row[0] < tariff.price:
                raise BalanceError(f"Недостаточно средств: нужно {tariff.price}, на балансе {row[0]}")
            c.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (tariff.price, user_id))
            until = self._grant_tariff(c, user_id, code, tariff.days)
            c.execute("INSERT INTO purchases(user_id, tariff, price, days, created_at) VALUES(?,?,?,?,?)",
                      (user_id, code, tariff.price, tariff.days, now()))
            return {"until": until, "balance": row[0] - tariff.price}
        return await self.tx(fn)

    async def set_tariff(self, user_id: int, code: str, days: int) -> int:
        if code not in TARIFFS:
            raise BalanceError("Неизвестный тариф")
        if code == "free":
            await self.q("UPDATE users SET tariff='free', tariff_until=0 WHERE user_id=?", (user_id,))
            return 0
        return await self.tx(lambda c: self._grant_tariff(c, user_id, code, days))

    async def pay_tariff(self, user_id: int, code: str, amount: int, charge_id: str, payload: str,
                         currency: str = "XTR") -> dict | None:
        """Оплата тарифа звёздами напрямую: платёж + выдача тарифа одной транзакцией.
        Возвращает {"until": ...} или None, если платёж уже был учтён (повторное уведомление)."""
        tariff = TARIFFS.get(code)
        if tariff is None or tariff.price <= 0:
            raise BalanceError("Тариф недоступен для покупки")

        def fn(c: sqlite3.Connection) -> dict | None:
            if c.execute("SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)).fetchone():
                return None
            c.execute("INSERT INTO payments(user_id, amount, currency, charge_id, payload, created_at) "
                      "VALUES(?,?,?,?,?,?)", (user_id, amount, currency, charge_id, payload, now()))
            until = self._grant_tariff(c, user_id, code, tariff.days)
            c.execute("INSERT INTO purchases(user_id, tariff, price, days, created_at) VALUES(?,?,?,?,?)",
                      (user_id, code, amount, tariff.days, now()))
            return {"until": until}
        return await self.tx(fn)

    async def find_user(self, ref: str) -> dict | None:
        """Поиск по ID или @username."""
        ref = ref.strip()
        if ref.lstrip("-").isdigit():
            return await self.get_user(int(ref))
        name = ref.lstrip("@").lower()
        if not name:
            return None
        return await self.q("SELECT * FROM users WHERE lower(username)=? ORDER BY last_seen DESC LIMIT 1",
                            (name,), "one")

    async def premium_users(self, limit: int = 50) -> list[dict]:
        return await self.q("SELECT * FROM users WHERE tariff!='free' AND tariff_until>? ORDER BY tariff_until DESC "
                            "LIMIT ?", (now(), limit), "all")

    async def users_expiring(self, within_seconds: int) -> list[dict]:
        ts = now()
        return await self.q(
            "SELECT * FROM users WHERE tariff!='free' AND expiry_notified=0 AND tariff_until>? AND tariff_until<=?",
            (ts, ts + within_seconds), "all")

    async def expire_tariffs(self) -> list[dict]:
        ts = now()
        rows = await self.q("SELECT * FROM users WHERE tariff!='free' AND tariff_until<=?", (ts,), "all")
        if rows:
            await self.q("UPDATE users SET tariff='free', tariff_until=0, expiry_notified=0 "
                         "WHERE tariff!='free' AND tariff_until<=?", (ts,))
        return rows

    # ---------- задачи ----------
    async def create_task(self, user_id: int, chat_id: int, url: str, video_id: str, title: str,
                          duration: float, clip_len: int, options: dict, priority: int) -> int:
        return await self.q(
            "INSERT INTO tasks(user_id, chat_id, url, video_id, title, duration, clip_len, options, status, "
            "priority, created_at) VALUES(?,?,?,?,?,?,?,?,'queued',?,?)",
            (user_id, chat_id, url, video_id, title, duration, clip_len, json.dumps(options), priority, now()),
            "id")

    async def get_task(self, task_id: int) -> dict | None:
        return await self.q("SELECT * FROM tasks WHERE id=?", (task_id,), "one")

    async def update_task(self, task_id: int, **fields: Any) -> None:
        bad = set(fields) - TASK_FIELDS
        if bad:
            raise ValueError(f"Недопустимые поля: {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await self.q(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))

    async def mark_clip_sent(self, task_id: int, idx: int) -> None:
        def fn(c: sqlite3.Connection) -> None:
            row = c.execute("SELECT sent_idx, user_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return
            sent = set(json.loads(row["sent_idx"] or "[]"))
            if idx in sent:
                return
            sent.add(idx)
            c.execute("UPDATE tasks SET sent_idx=?, clips_sent=? WHERE id=?",
                      (json.dumps(sorted(sent)), len(sent), task_id))
            c.execute("UPDATE users SET total_shorts=total_shorts+1 WHERE user_id=?", (row["user_id"],))
        await self.tx(fn)

    async def count_today_tasks(self, user_id: int) -> int:
        return await self.q(
            "SELECT COUNT(*) FROM tasks WHERE user_id=? AND created_at>=? "
            "AND NOT (status IN ('failed','cancelled') AND clips_sent=0)",
            (user_id, day_start()), "val") or 0

    async def count_active_tasks(self, user_id: int) -> int:
        return await self.q("SELECT COUNT(*) FROM tasks WHERE user_id=? AND status IN ('queued','running')",
                            (user_id,), "val") or 0

    async def active_tasks(self, user_id: int | None = None) -> list[dict]:
        if user_id is None:
            return await self.q("SELECT * FROM tasks WHERE status IN ('queued','running') ORDER BY id", (), "all")
        return await self.q("SELECT * FROM tasks WHERE user_id=? AND status IN ('queued','running') ORDER BY id",
                            (user_id,), "all")

    async def unfinished_tasks(self) -> list[dict]:
        return await self.q("SELECT * FROM tasks WHERE status IN ('queued','running') ORDER BY id", (), "all")

    async def user_tasks(self, user_id: int, limit: int = 10) -> list[dict]:
        return await self.q("SELECT * FROM tasks WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit), "all")

    # ---------- промокоды ----------
    async def create_promo(self, code: str, kind: str, amount: int = 0, tariff: str = "", days: int = 0,
                           max_uses: int = 0, valid_days: int = 0) -> None:
        code = code.strip().upper()
        if kind not in ("balance", "tariff"):
            raise PromoError("Тип промокода: balance или tariff")
        if kind == "balance" and amount <= 0:
            raise PromoError("Сумма должна быть больше нуля")
        if kind == "tariff" and (tariff not in TARIFFS or tariff == "free" or days <= 0):
            raise PromoError("Укажите платный тариф и срок в днях")
        expires = now() + valid_days * 86400 if valid_days > 0 else 0
        try:
            await self.q("INSERT INTO promocodes(code, kind, amount, tariff, days, max_uses, expires_at, created_at) "
                         "VALUES(?,?,?,?,?,?,?,?)", (code, kind, amount, tariff, days, max_uses, expires, now()))
        except sqlite3.IntegrityError:
            raise PromoError("Такой промокод уже существует") from None

    async def delete_promo(self, code: str) -> bool:
        return await self.q("DELETE FROM promocodes WHERE code=?", (code.strip().upper(),)) > 0

    async def list_promos(self) -> list[dict]:
        return await self.q("SELECT * FROM promocodes ORDER BY created_at DESC LIMIT 50", (), "all")

    async def redeem_promo(self, user_id: int, code: str) -> dict:
        code = code.strip().upper()

        def fn(c: sqlite3.Connection) -> dict:
            p = c.execute("SELECT * FROM promocodes WHERE code=?", (code,)).fetchone()
            if p is None:
                raise PromoError("Промокод не найден")
            if p["expires_at"] and p["expires_at"] < now():
                raise PromoError("Срок действия промокода истёк")
            if p["max_uses"] and p["used"] >= p["max_uses"]:
                raise PromoError("Промокод уже использован максимальное количество раз")
            if c.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, user_id)).fetchone():
                raise PromoError("Вы уже активировали этот промокод")
            if c.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone() is None:
                raise PromoError("Пользователь не найден")
            c.execute("INSERT INTO promo_uses(code, user_id, used_at) VALUES(?,?,?)", (code, user_id, now()))
            c.execute("UPDATE promocodes SET used=used+1 WHERE code=?", (code,))
            if p["kind"] == "balance":
                c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (p["amount"], user_id))
                return {"kind": "balance", "amount": p["amount"]}
            until = self._grant_tariff(c, user_id, p["tariff"], p["days"])
            return {"kind": "tariff", "tariff": p["tariff"], "days": p["days"], "until": until}
        return await self.tx(fn)

    # ---------- платежи ----------
    async def add_payment(self, user_id: int, amount: int, charge_id: str, payload: str,
                          currency: str = "XTR") -> int | None:
        """Идемпотентно зачисляет платёж. Возвращает новый баланс или None, если платёж уже учтён."""
        def fn(c: sqlite3.Connection) -> int | None:
            if c.execute("SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)).fetchone():
                return None
            c.execute("INSERT INTO payments(user_id, amount, currency, charge_id, payload, created_at) "
                      "VALUES(?,?,?,?,?,?)", (user_id, amount, currency, charge_id, payload, now()))
            c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, user_id))
            return c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()[0]
        return await self.tx(fn)

    async def get_payment(self, charge_id: str) -> dict | None:
        return await self.q("SELECT * FROM payments WHERE charge_id=?", (charge_id,), "one")

    async def mark_refunded(self, charge_id: str) -> dict | None:
        def fn(c: sqlite3.Connection) -> dict | None:
            p = c.execute("SELECT * FROM payments WHERE charge_id=? AND refunded=0", (charge_id,)).fetchone()
            if p is None:
                return None
            c.execute("UPDATE payments SET refunded=1 WHERE charge_id=?", (charge_id,))
            if str(p["payload"] or "").startswith("tariff:"):
                # тариф, купленный звёздами напрямую, при возврате отключается
                c.execute("UPDATE users SET tariff='free', tariff_until=0 WHERE user_id=? AND tariff=?",
                          (p["user_id"], str(p["payload"]).split(":")[1]))
            else:
                c.execute("UPDATE users SET balance=MAX(0, balance-?) WHERE user_id=?", (p["amount"], p["user_id"]))
            return dict(p)
        return await self.tx(fn)

    # ---------- настройки ----------
    async def get_setting(self, key: str, default: str = "") -> str:
        v = await self.q("SELECT value FROM settings WHERE key=?", (key,), "val")
        return default if v is None else str(v)

    async def set_setting(self, key: str, value: Any) -> None:
        await self.q("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, str(value)))

    # ---------- статистика ----------
    async def stats(self) -> dict:
        def fn(c: sqlite3.Connection) -> dict:
            ts_day = day_start()
            v = lambda sql, p=(): c.execute(sql, p).fetchone()[0] or 0  # noqa: E731
            s: dict[str, Any] = {
                "users": v("SELECT COUNT(*) FROM users"),
                "users_today": v("SELECT COUNT(*) FROM users WHERE created_at>=?", (ts_day,)),
                "active_today": v("SELECT COUNT(*) FROM users WHERE last_seen>=?", (ts_day,)),
                "banned": v("SELECT COUNT(*) FROM users WHERE banned=1"),
                "paid_users": v("SELECT COUNT(*) FROM users WHERE tariff!='free' AND tariff_until>?", (now(),)),
                "tasks": v("SELECT COUNT(*) FROM tasks"),
                "tasks_today": v("SELECT COUNT(*) FROM tasks WHERE created_at>=?", (ts_day,)),
                "done": v("SELECT COUNT(*) FROM tasks WHERE status='done'"),
                "failed": v("SELECT COUNT(*) FROM tasks WHERE status='failed'"),
                "cancelled": v("SELECT COUNT(*) FROM tasks WHERE status='cancelled'"),
                "queued": v("SELECT COUNT(*) FROM tasks WHERE status='queued'"),
                "running": v("SELECT COUNT(*) FROM tasks WHERE status='running'"),
                "shorts": v("SELECT COALESCE(SUM(clips_sent),0) FROM tasks"),
                "shorts_today": v("SELECT COALESCE(SUM(clips_sent),0) FROM tasks WHERE created_at>=?", (ts_day,)),
                "stars": v("SELECT COALESCE(SUM(amount),0) FROM payments WHERE refunded=0"),
                "stars_today": v("SELECT COALESCE(SUM(amount),0) FROM payments WHERE refunded=0 AND created_at>=?",
                                 (ts_day,)),
                "purchases": v("SELECT COUNT(*) FROM purchases"),
                "avg_time": v("SELECT AVG(finished_at-started_at) FROM tasks WHERE status='done' "
                              "AND started_at>0 AND finished_at>=started_at"),
                "promo_uses": v("SELECT COUNT(*) FROM promo_uses"),
            }
            s["tariffs"] = {r[0]: r[1] for r in c.execute(
                "SELECT tariff, COUNT(*) FROM users WHERE tariff='free' OR tariff_until>? GROUP BY tariff",
                (now(),)).fetchall()}
            return s
        return await self.tx(fn)
