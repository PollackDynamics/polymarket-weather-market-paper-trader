"""SQLite persistence (survives restarts). Schema v3 (strategy v3: weather + rain; rain_gates table and trades.gates added 2026-11-26)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS markets (
  slug TEXT PRIMARY KEY, sleeve TEXT, series_id INTEGER, event_slug TEXT, market_id TEXT,
  question TEXT, title TEXT, category TEXT, fee_coef REAL, window_start REAL, window_end REAL, status TEXT,
  first_seen REAL, last_seen REAL);
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, ts REAL, sleeve TEXT, slug TEXT, side TEXT,
  best_ask REAL, best_bid REAL, vwap REAL, contracts INTEGER, action TEXT, reason TEXT, book_source TEXT);
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, sleeve TEXT, slug TEXT, event_slug TEXT, question TEXT, title TEXT,
  side TEXT, side_label TEXT, entry_ts REAL, window_end REAL,
  contracts INTEGER, vwap REAL, best_ask REAL, best_bid REAL, mid REAL, spread REAL,
  cost REAL, fee REAL, fee_gross REAL, fee_coef REAL, levels TEXT, stake REAL, equity_at_entry REAL, book_source TEXT,
  official_high REAL, cli_product TEXT, cli_issued REAL,
  status TEXT DEFAULT 'OPEN', provisional TEXT,
  settle_ts REAL, settlement REAL, payout REAL, proceeds REAL, pnl REAL);
CREATE TABLE IF NOT EXISTS settlements (
  id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, trade_id INTEGER, slug TEXT, ts REAL,
  settlement_long REAL, payout_per_contract REAL, proceeds REAL, pnl REAL, won INTEGER);
CREATE TABLE IF NOT EXISTS halts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, et_date TEXT, ts REAL, trade_id INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS equity_snapshots (
  book TEXT, ts REAL, cash REAL, open_cost REAL, equity REAL, withdrawn REAL, total_value REAL,
  peak_total REAL, drawdown REAL, open_positions INTEGER, ws_connected INTEGER, requests INTEGER);
CREATE TABLE IF NOT EXISTS withdrawals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, ts REAL, month TEXT, total_value REAL, hwm_before REAL,
  new_profit REAL, amount REAL, capped INTEGER, cash_after REAL, note TEXT);
CREATE TABLE IF NOT EXISTS rain_gates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sleeve TEXT, event_slug TEXT, rule TEXT, status TEXT, detail TEXT,
  gates TEXT);
CREATE TABLE IF NOT EXISTS cash_flows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, book TEXT,
  type TEXT CHECK(type IN ('deposit', 'manual_withdrawal', 'auto_withdrawal')),
  amount REAL, profit_part REAL, capital_part REAL, cash_after REAL, note TEXT);
CREATE INDEX IF NOT EXISTS ix_markets_sleeve ON markets(sleeve, window_end);
CREATE INDEX IF NOT EXISTS ix_trades_book_status ON trades(book, status);
"""

_SCHEMA_MIGRATIONS = (
    ("markets", "fee_coef", "REAL"),
    ("trades", "fee_coef", "REAL"),
    ("trades", "p_model", "REAL"),
    ("trades", "model_note", "TEXT"),
    ("trades", "gates", "TEXT"),
)
_UPSERT_STATE_SQL = (
    "INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
)


def _sync_trade_sequence(conn: sqlite3.Connection) -> int:
    """Raise the ``trades`` AUTOINCREMENT counter to the highest trade id ever seen and return it.

    The floor is the largest of: the persisted high-water mark (stored in the SQLite header field
    ``PRAGMA user_version`` so it stays out of the ``state`` table and the golden-master dumps),
    the current ``sqlite_sequence`` value, ``MAX(trades.id)`` and any ``trade_id`` still referenced by
    ``settlements`` or ``halts``. It never lowers the counter. This keeps trade numbers unique and
    increasing even if ``sqlite_sequence`` is reset or rows are renumbered by hand. The caller owns
    the transaction (no commit here).
    """
    floor = int(conn.execute("PRAGMA user_version").fetchone()[0])
    seq_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='trades'").fetchone()
    seq = int(seq_row[0]) if seq_row else 0
    floor = max(floor, seq)
    for sql in (
        "SELECT MAX(id) FROM trades",
        "SELECT MAX(trade_id) FROM settlements",
        "SELECT MAX(trade_id) FROM halts",
    ):
        val = conn.execute(sql).fetchone()[0]
        if val is not None:
            floor = max(floor, int(val))
    if seq_row is None:
        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('trades',?)", (floor,))
    elif seq < floor:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='trades'", (floor,))
    _set_trade_hwm(conn, floor)
    return floor


def _set_trade_hwm(conn: sqlite3.Connection, tid: int) -> None:
    """Persist the highest trade id handed out so far (``PRAGMA user_version``; transactional)."""
    conn.execute(f"PRAGMA user_version={int(tid)}")


class _StateTxn:
    """Transaction-scoped state/SQL helper yielded by ``DB.state_txn()``."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get(self, key: str, default: Any = None) -> Any:
        """Read a JSON-encoded value from ``state`` inside the active transaction."""
        row = self._conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        """Upsert a JSON-encoded key/value pair into ``state`` without committing."""
        self._conn.execute(_UPSERT_STATE_SQL, (key, json.dumps(value)))

    def execute(self, sql: str, args: Sequence[Any] = ()) -> sqlite3.Cursor:
        """Execute a SQL statement on the active transaction connection without committing."""
        return self._conn.execute(sql, args)

    def query(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """Run a read query on the active transaction connection and return all rows."""
        return self._conn.execute(sql, args).fetchall()


class DB:
    """Thread-safe SQLite WAL persistence wrapper for schema v3."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = DATA_DIR / "paper.db" if path is None else path
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self.lock:
            ver: str | None = None
            try:
                row = self.conn.execute("SELECT value FROM state WHERE key='schema_version'").fetchone()
                ver = row[0] if row else None
            except sqlite3.OperationalError:
                pass
            if ver is not None and ver not in ("3", '"3"'):
                raise RuntimeError(
                    f"{self.path} is an old (schema {ver}) oil/gas database. Archive it and start fresh."
                )
            self.conn.executescript(SCHEMA)
            for table, col, col_type in _SCHEMA_MIGRATIONS:
                existing_cols = [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]
                if col not in existing_cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
            self.conn.execute("INSERT OR REPLACE INTO state(key,value) VALUES('schema_version','3')")
            _sync_trade_sequence(self.conn)
            self.conn.commit()

    def q(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """Run a read query and return all resulting rows."""
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def x(self, sql: str, args: Sequence[Any] = ()) -> int:
        """Execute a write statement, commit, and return ``lastrowid``."""
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    def insert_trade(self, sql: str, args: Sequence[Any] = ()) -> int:
        """Insert one ``trades`` row and return its new id, which is always larger than any id used before.

        Runs in a single ``BEGIN IMMEDIATE`` transaction: first raises the AUTOINCREMENT counter to the
        persisted high-water mark (``PRAGMA user_version``), inserts, then records the new id as the
        high-water mark. Ids are never reused, even after settled, canceled or deleted rows, a reset of
        ``sqlite_sequence`` or a manual renumber.
        """
        with self.state_txn() as tx:
            _sync_trade_sequence(tx._conn)
            tid = int(tx.execute(sql, args).lastrowid)
            _set_trade_hwm(tx._conn, tid)
        return tid

    # ---- key/value state ----
    def get(self, key: str, default: Any = None) -> Any:
        """Read a JSON-encoded value from the ``state`` table, or ``default`` if missing."""
        rows = self.q("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set(self, key: str, value: Any) -> None:
        """Upsert a single JSON-encoded key/value pair into ``state``."""
        self.x(_UPSERT_STATE_SQL, (key, json.dumps(value)))

    def set_many(self, items: dict[str, Any]) -> None:
        """Atomically upsert multiple JSON-encoded key/value pairs into ``state``."""
        with self.lock:
            try:
                for key, val in items.items():
                    self.conn.execute(_UPSERT_STATE_SQL, (key, json.dumps(val)))
                self.conn.commit()
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    @contextmanager
    def state_txn(self) -> Iterator[_StateTxn]:
        """Run an atomic ``BEGIN IMMEDIATE`` transaction while holding ``self.lock``.

        Yields a helper with ``get(key, default=None)``, ``set(key, value)``,
        ``execute(sql, args=())``, and ``query(sql, args=())``. Commits on normal
        exit and rolls back on exception.
        """
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield _StateTxn(self.conn)
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise
            else:
                self.conn.commit()

    # ---- markets ----
    def upsert_market(self, m: dict[str, Any]) -> None:
        """Insert or update a discovered market row."""
        now = time.time()
        self.x(
            """INSERT INTO markets(slug,sleeve,series_id,event_slug,market_id,question,title,category,fee_coef,
                                   window_start,window_end,status,first_seen,last_seen)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET status=excluded.status, last_seen=excluded.last_seen,
                 window_end=excluded.window_end, window_start=excluded.window_start, title=excluded.title,
                 fee_coef=excluded.fee_coef""",
            (
                m["slug"],
                m["sleeve"],
                m.get("series_id"),
                m.get("event_slug"),
                m.get("market_id"),
                m.get("question"),
                m.get("title"),
                m.get("category"),
                m.get("fee_coef"),
                m.get("window_start"),
                m["window_end"],
                m.get("status"),
                now,
                now,
            ),
        )

    def open_trades(self, book: str | None = None) -> list[sqlite3.Row]:
        """Return OPEN trade rows ordered by ``entry_ts``, optionally filtered by ``book``."""
        if book is None:
            return self.q("SELECT * FROM trades WHERE status='OPEN' ORDER BY entry_ts")
        return self.q("SELECT * FROM trades WHERE status='OPEN' AND book=? ORDER BY entry_ts", (book,))
