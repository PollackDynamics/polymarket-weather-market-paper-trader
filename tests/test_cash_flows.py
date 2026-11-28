"""Offline tests for external cash flows (deposits, manual withdrawals, auto withdrawals),
atomic state transactions, reports, heartbeat, and CLI.

Hard rules enforced:
- Offline only (no HTTP, no Slack posts).
- Temp DBs only; tests/fixtures/dev_paper.db is copied to tmp_path before use and never modified.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

for _v in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
    os.environ.pop(_v, None)

from paper import accounting, reports, slack  # noqa: E402
from paper.config import CONFIG_PATH, Config, load_config  # noqa: E402
from paper.db import DB  # noqa: E402
from paper.engine import Engine  # noqa: E402
from paper.util import et  # noqa: E402
from paper.w1 import lst_day_start  # noqa: E402

DEV_DB_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "dev_paper.db"


class _FakeRest:
    def __init__(self) -> None:
        self.request_count = 0


class _FakeStream:
    def __init__(self) -> None:
        self.enabled = False
        self.connected = False
        self.subscribed: set[str] = set()
        self.consecutive_failures = 0
        self.last_error = ""

    def set_desired(self, slugs: set[str]) -> None:
        self.subscribed = set(slugs)


def _load_test_cfg(tmp_path: Path) -> Config:
    cfg_text = CONFIG_PATH.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace("old_bot_guard = true", "old_bot_guard = false")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    return load_config(cfg_path)


def _make_engine(tmp_path: Path, seed_from_dev: bool = False) -> Engine:
    cfg = _load_test_cfg(tmp_path)
    db_path = tmp_path / "paper.db"
    if seed_from_dev:
        assert DEV_DB_FIXTURE.exists()
        shutil.copy2(DEV_DB_FIXTURE, db_path)
    db = DB(db_path)
    eng = Engine(cfg, db, _FakeRest(), _FakeStream(), dry_slack=True)
    eng.metar.last_fetch = 9e9
    eng.rain_metar.last_fetch = 9e9
    return eng


def _insert_open_trade(eng: Engine, cost: float, now: float, slug: str = "s1", event_slug: str = "ev1") -> None:
    eng.db.x(
        """INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,
           contracts,vwap,best_ask,cost,fee,fee_gross,fee_coef,levels,stake,equity_at_entry,book_source,status)
           VALUES('W','nyc_high',?,?,'54 to 55','down','No',?,?,10,0.95,0.95,?,0.01,0.04,0.11,'[]',?,50.0,'rest','OPEN')""",
        (slug, event_slug, now - 60, now + 3600, cost, cost),
    )


# --------------------------------------------------------------------------- 1. Deposit math & ledger
def test_deposit_math_rounding_open_positions_and_halt(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = _make_engine(tmp_path)
    try:
        slack_calls: list[str] = []
        monkeypatch.setattr(slack, "post", lambda text, dry_run=False: (slack_calls.append(text), True)[1])

        now = 1_796_000_000.0
        _insert_open_trade(eng, 9.50, now)
        eng.sset("W", "cash", 40.49)
        eng.db.x(
            "INSERT INTO halts(book,et_date,ts,trade_id,reason) VALUES(?,?,?,?,?)",
            ("W", et(now).date().isoformat(), now, 1, "test halt"),
        )
        assert eng.halted("W", now) == "test halt"

        cash_before = eng.cash("W")
        eq_before = eng.equity("W")
        tv_before = eng.total_value("W")
        hwm_before = float(eng.sget("W", "hwm"))
        peak_before = float(eng.sget("W", "peak_total"))
        contrib_before = accounting.contributed(eng.db, "W")
        assert contrib_before == pytest.approx(50.0)

        # Banker's rounding: 10.005 -> 10.00 per cents()
        with caplog.at_level(logging.INFO, logger="paper.engine"):
            res = accounting.deposit(eng.db, eng.cfg, "W", 10.005, "bankers round", now)

        assert res["id"] == 1
        assert res["type"] == "deposit"
        assert res["amount"] == 10.00
        assert res["profit_part"] == 0.0 and res["pp"] == 0.0
        assert res["capital_part"] == 10.00 and res["cp"] == 10.00
        assert res["cash"] == pytest.approx(cash_before + 10.00)
        assert res["cash_after"] == pytest.approx(res["cash"])
        assert res["equity"] == pytest.approx(eq_before + 10.00)
        assert res["withdrawn"] == pytest.approx(0.0)
        assert res["total_value"] == pytest.approx(tv_before + 10.00)
        assert res["contributed"] == pytest.approx(contrib_before + 10.00)
        assert res["hwm"] == pytest.approx(hwm_before + 10.00)
        assert res["peak_total"] == pytest.approx(peak_before + 10.00)
        assert res["total_deposits"] == pytest.approx(10.00)
        assert res["net_deposits"] == pytest.approx(10.00)

        # Verify DB state and cash_flows row match returned balances.
        assert eng.cash("W") == pytest.approx(res["cash"])
        assert eng.equity("W") == pytest.approx(res["equity"])
        assert eng.total_value("W") == pytest.approx(res["total_value"])
        assert accounting.contributed(eng.db, "W") == pytest.approx(60.00)
        assert accounting.total_deposits(eng.db, "W") == pytest.approx(10.00)
        assert float(eng.sget("W", "hwm")) == pytest.approx(hwm_before + 10.00)
        assert float(eng.sget("W", "peak_total")) == pytest.approx(peak_before + 10.00)

        rows = eng.db.q("SELECT * FROM cash_flows ORDER BY id")
        assert len(rows) == 1
        assert rows[0]["book"] == "W"
        assert rows[0]["type"] == "deposit"
        assert rows[0]["amount"] == pytest.approx(10.00)
        assert rows[0]["profit_part"] == pytest.approx(0.0)
        assert rows[0]["capital_part"] == pytest.approx(10.00)
        assert rows[0]["cash_after"] == pytest.approx(res["cash"])
        assert rows[0]["note"] == "bankers round"
        assert rows[0]["ts"] == pytest.approx(now)

        # One INFO log via paper.engine and zero Slack posts.
        assert any("deposit $10.00 recorded for book W (contributed $60.00)" in r.getMessage() for r in caplog.records)
        assert slack_calls == []

        # Second deposit: banker's rounding 10.015 -> 10.02
        res2 = accounting.deposit(eng.db, ["W"], "W", Decimal("10.015"), "second", now + 60)
        assert res2["id"] == 2
        assert res2["amount"] == 10.02
        assert res2["contributed"] == pytest.approx(70.02)
        assert res2["total_deposits"] == pytest.approx(20.02)
        assert res2["cash_after"] == pytest.approx(res["cash"] + 10.02)

        # Ensure legacy deposits table does not exist and CHECK constraint rejects invalid type.
        tables = {r["name"] for r in eng.db.q("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "deposits" not in tables
        assert "cash_flows" in tables
        with pytest.raises(sqlite3.IntegrityError):
            eng.db.x(
                "INSERT INTO cash_flows(ts,book,type,amount,profit_part,capital_part,cash_after,note)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (now, "W", "invalid_type", 1.0, 0.0, 1.0, 1.0, "bad"),
            )
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 2. Deposit never skimmed + auto_withdrawal ledger
def test_deposit_never_skimmed_by_month_end_withdrawal(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_101_205.0

        # Deposit $100 with zero trading gains -> month-end withdrawal must be $0 and write NO auto_withdrawal row.
        accounting.deposit(eng.db, eng.cfg, "W", 100.0, "top up", now - 60)
        eng.withdraw(book_w, "2026-11", now)

        wd_rows = eng.db.q("SELECT * FROM withdrawals WHERE book='W' ORDER BY id")
        assert len(wd_rows) == 1
        assert wd_rows[0]["amount"] == 0.0
        assert wd_rows[0]["new_profit"] == 0.0
        assert wd_rows[0]["note"] == "no new profit above high-water mark"
        assert eng.withdrawn("W") == 0.0
        assert eng.cash("W") == pytest.approx(150.0)
        assert float(eng.sget("W", "hwm")) == pytest.approx(150.0)
        assert eng.db.q("SELECT * FROM cash_flows WHERE type='auto_withdrawal'") == []

        # Add a real simulated trading gain of $20 (cash by hand like scenario d03) plus another $50 deposit.
        eng.sset("W", "cash", round(eng.cash("W") + 20.0, 6))
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "second top up", now + 100)
        # Total value is now 220, HWM is 150 + 50 = 200 -> new profit is $20, withdrawal is 50% = $10.
        eng.withdraw(book_w, "2026-12", now + 200)

        wd_rows = eng.db.q("SELECT * FROM withdrawals WHERE book='W' ORDER BY id")
        assert len(wd_rows) == 2
        assert wd_rows[1]["new_profit"] == pytest.approx(20.0)
        assert wd_rows[1]["amount"] == pytest.approx(10.0)
        assert eng.withdrawn("W") == pytest.approx(10.0)
        assert eng.cash("W") == pytest.approx(210.0)
        assert float(eng.sget("W", "hwm")) == pytest.approx(220.0)

        # Verify auto_withdrawal row recorded in cash_flows with exact matching amount and cash_after.
        auto_rows = eng.db.q("SELECT * FROM cash_flows WHERE type='auto_withdrawal' ORDER BY id")
        assert len(auto_rows) == 1
        assert auto_rows[0]["amount"] == pytest.approx(10.0)
        assert auto_rows[0]["profit_part"] == pytest.approx(10.0)
        assert auto_rows[0]["capital_part"] == pytest.approx(0.0)
        assert auto_rows[0]["cash_after"] == pytest.approx(210.0)
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 3. Deposit peak & drawdown
def test_deposit_peak_and_drawdown(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        peak0, dd0 = eng.update_peak("W")
        assert peak0 == pytest.approx(50.0) and dd0 == pytest.approx(0.0)
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "at peak", 1_796_000_000.0)
        peak1, dd1 = eng.update_peak("W")
        assert peak1 == pytest.approx(100.0)
        assert dd1 == pytest.approx(0.0)

        eng.sset("W", "cash", 90.0)
        peak_before, dd_before = eng.update_peak("W")
        assert peak_before == pytest.approx(100.0)
        assert dd_before == pytest.approx(0.10)
        dollar_dd_before = peak_before - eng.total_value("W")
        assert dollar_dd_before == pytest.approx(10.0)

        accounting.deposit(eng.db, eng.cfg, "W", 100.0, "in drawdown", 1_796_000_100.0)
        peak_after, dd_after = eng.update_peak("W")
        assert peak_after == pytest.approx(peak_before + 100.0)
        assert (peak_after - eng.total_value("W")) == pytest.approx(dollar_dd_before)
        assert dd_after == pytest.approx(dollar_dd_before / peak_after)
        assert dd_after > 0.0
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 4. Contributed default on fixture
def test_contributed_default_on_existing_db_fixture(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, seed_from_dev=True)
    try:
        assert eng.sget("W", "contributed") is None
        start_eq = float(eng.sget("W", "start_equity"))
        assert accounting.contributed(eng.db, "W") == pytest.approx(start_eq)
        assert accounting.total_deposits(eng.db, "W") == 0.0

        accounting.deposit(eng.db, eng.cfg, "W", 25.0, "seed test", 1_796_000_000.0)
        assert accounting.contributed(eng.db, "W") == pytest.approx(start_eq + 25.0)
        assert accounting.total_deposits(eng.db, "W") == pytest.approx(25.0)
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 5. Manual withdrawal & withdraw_to math
def test_deposit_then_withdraw_to_50(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_000_000.0

        # Start 50, deposit 50 -> cash=100, contrib=100, hwm=100, peak=100.
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "top up", now)
        # Gain 20 by hand -> equity=120, tv=120; update_peak sets peak=120 (drawdown=0).
        eng.sset("W", "cash", 120.0)
        peak_before, dd_before = eng.update_peak("W")
        assert peak_before == pytest.approx(120.0)
        assert dd_before == pytest.approx(0.0)

        # Withdraw to 50 -> A=70, pp=20, cp=50.
        res = accounting.withdraw_to(eng.db, book_w, 50.0, "reset to 50", now + 60)
        assert res["amount"] == pytest.approx(70.0)
        assert res["profit_part"] == pytest.approx(20.0) and res["pp"] == pytest.approx(20.0)
        assert res["capital_part"] == pytest.approx(50.0) and res["cp"] == pytest.approx(50.0)
        assert res["cash"] == pytest.approx(50.0) and res["cash_after"] == pytest.approx(50.0)
        assert res["equity"] == pytest.approx(50.0)
        assert res["withdrawn"] == pytest.approx(20.0)
        assert res["contributed"] == pytest.approx(50.0)
        assert res["total_value"] == pytest.approx(70.0)
        assert res["hwm"] == pytest.approx(70.0)
        assert res["peak_total"] == pytest.approx(70.0)
        assert res["net_deposits"] == pytest.approx(0.0)

        peak_after, dd_after = eng.update_peak("W")
        assert peak_after == pytest.approx(70.0)
        assert dd_after == pytest.approx(0.0)

        rows = eng.db.q("SELECT * FROM cash_flows ORDER BY id")
        assert len(rows) == 2
        assert rows[0]["type"] == "deposit"
        assert rows[0]["cash_after"] == pytest.approx(100.0)
        assert rows[1]["type"] == "manual_withdrawal"
        assert rows[1]["amount"] == pytest.approx(70.0)
        assert rows[1]["profit_part"] == pytest.approx(20.0)
        assert rows[1]["capital_part"] == pytest.approx(50.0)
        assert rows[1]["cash_after"] == pytest.approx(50.0)
        assert rows[1]["note"] == "reset to 50"
    finally:
        eng.db.conn.close()


def test_manual_withdrawal_spanning_profit_and_capital_halted_and_open_positions(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        slack_calls: list[str] = []
        monkeypatch.setattr(slack, "post", lambda text, dry_run=False: (slack_calls.append(text), True)[1])

        now = 1_796_000_000.0
        # Start 50, open position cost 20, cash 45 -> equity 65 (unharvested profit H=15), tv=65.
        _insert_open_trade(eng, 20.0, now)
        eng.sset("W", "cash", 45.0)
        eng.update_peak("W")  # peak = 65
        eng.db.x(
            "INSERT INTO halts(book,et_date,ts,trade_id,reason) VALUES(?,?,?,?,?)",
            ("W", et(now).date().isoformat(), now, 1, "test halt"),
        )
        assert eng.halted("W", now) == "test halt"

        # Withdraw $25: pp=15 (profit), cp=10 (capital).
        # After: cash=20, open=20, eq=40 -> 10% of 40 = 4 <= 20 (passes buffer!).
        with caplog.at_level(logging.INFO, logger="paper.engine"):
            res = accounting.withdraw_manual(eng.db, book_w, 25.0, "partial harvest + trim", now)

        assert res["amount"] == pytest.approx(25.0)
        assert res["pp"] == pytest.approx(15.0)
        assert res["cp"] == pytest.approx(10.0)
        assert res["cash"] == pytest.approx(20.0)
        assert res["equity"] == pytest.approx(40.0)
        assert res["withdrawn"] == pytest.approx(15.0)
        assert res["total_value"] == pytest.approx(55.0)
        assert res["contributed"] == pytest.approx(40.0)
        # hwm: 50 + min(15, 65-50) - 10 = 55; peak: 65 - 10 = 55.
        assert res["hwm"] == pytest.approx(55.0)
        assert res["peak_total"] == pytest.approx(55.0)
        assert res["net_deposits"] == pytest.approx(-10.0)

        assert any("manual withdrawal $25.00 recorded for book W" in r.getMessage() for r in caplog.records)
        assert slack_calls == []
    finally:
        eng.db.conn.close()


def test_manual_withdrawal_profit_only_unpaid_vs_retained_hwm(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_000_000.0

        # Month 1: gain 20 -> cash=70, tv=70, hwm=50, peak=70.
        eng.sset("W", "cash", 70.0)
        eng.update_peak("W")
        # Month 1 end auto split takes 50% = $10 -> cash=60, wd=10, tv=70, hwm=70, peak=70.
        # Notice $10 of profit is retained in cash/equity (equity 60 - contrib 50 = 10), ALREADY below hwm=70.
        eng.withdraw(book_w, "2026-11", now)
        assert eng.cash("W") == pytest.approx(60.0)
        assert eng.withdrawn("W") == pytest.approx(10.0)
        assert float(eng.sget("W", "hwm")) == pytest.approx(70.0)

        # Month 2: gain $8 -> cash=68, wd=10, tv=78, hwm=70, peak=78.
        # Unharvested H = 68 - 50 = 18 ($10 retained below hwm + $8 unpaid above hwm).
        eng.sset("W", "cash", 68.0)
        eng.update_peak("W")

        # Manual withdraw $5 (within unpaid $8): tv=78 unchanged, peak=78 unchanged, hwm rises 70 -> 75.
        r1 = accounting.withdraw_manual(eng.db, book_w, 5.0, "harvest part of unpaid", now + 60)
        assert r1["pp"] == pytest.approx(5.0) and r1["cp"] == pytest.approx(0.0)
        assert r1["total_value"] == pytest.approx(78.0)
        assert r1["peak_total"] == pytest.approx(78.0)
        assert r1["hwm"] == pytest.approx(75.0)
        assert r1["contributed"] == pytest.approx(50.0)

        # Manual withdraw $7: consumes remaining $3 of unpaid profit (hwm 75 -> 78) plus $4 of retained profit
        # already below hwm (leaves hwm at 78, NOT 82!).
        r2 = accounting.withdraw_manual(eng.db, book_w, 7.0, "harvest rest + retained", now + 120)
        assert r2["pp"] == pytest.approx(7.0) and r2["cp"] == pytest.approx(0.0)
        assert r2["total_value"] == pytest.approx(78.0)
        assert r2["peak_total"] == pytest.approx(78.0)
        assert r2["hwm"] == pytest.approx(78.0)
        assert r2["withdrawn"] == pytest.approx(22.0)
        assert r2["cash"] == pytest.approx(56.0)
    finally:
        eng.db.conn.close()


def test_manual_withdrawal_capital_part_keeps_dollar_drawdown_and_clamps(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_000_000.0

        # Deposit 50 -> contrib=100, cash=100, peak=100, hwm=100.
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "dep", now)
        # Drop $10 -> tv=90, peak=100, dollar drawdown=$10.
        eng.sset("W", "cash", 90.0)
        peak_before, _ = eng.update_peak("W")
        dollar_dd_before = peak_before - eng.total_value("W")
        assert dollar_dd_before == pytest.approx(10.0)

        # Withdraw $20 (pure capital since equity 90 < contrib 100).
        res = accounting.withdraw_manual(eng.db, book_w, 20.0, "trim capital", now + 60)
        assert res["pp"] == pytest.approx(0.0) and res["cp"] == pytest.approx(20.0)
        assert res["contributed"] == pytest.approx(80.0)
        assert res["hwm"] == pytest.approx(80.0)
        assert res["peak_total"] == pytest.approx(80.0)
        assert res["total_value"] == pytest.approx(70.0)
        assert (res["peak_total"] - res["total_value"]) == pytest.approx(dollar_dd_before)

        # Verify clamping at >= 0 if state hwm/peak/contributed are smaller than cp.
        eng.sset("W", "hwm", 5.0)
        eng.sset("W", "peak_total", 5.0)
        eng.sset("W", "contributed", 70.0)
        res2 = accounting.withdraw_manual(eng.db, book_w, 10.0, "clamp check", now + 120)
        assert res2["cp"] == pytest.approx(10.0)
        assert res2["hwm"] == 0.0
        assert res2["peak_total"] == 0.0
        assert res2["contributed"] == pytest.approx(60.0)
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 6. Guards & max_withdrawable
def test_max_withdrawable_exact_and_boundary(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_000_000.0

        # No open positions: exact tricky floats & sub-cent floor.
        eng.sset("W", "cash", 50.07)
        assert accounting.max_withdrawable(eng.db, book_w) == pytest.approx(50.07)
        eng.sset("W", "cash", 50.079)
        assert accounting.max_withdrawable(eng.db, book_w) == pytest.approx(50.07)

        # Open positions = $10, cash = $40, buf = 10% -> (40 - 0.1*50)/0.9 = 35/0.9 = 38.8888... -> $38.88.
        _insert_open_trade(eng, 10.0, now)
        eng.sset("W", "cash", 40.0)
        a_max = accounting.max_withdrawable(eng.db, book_w)
        assert a_max == pytest.approx(38.88)

        # $38.89 must fail; $38.88 must succeed!
        with pytest.raises(ValueError, match=r"max withdrawable now is \$38\.88"):
            accounting.withdraw_manual(eng.db, book_w, 38.89, "too much", now)
        res = accounting.withdraw_manual(eng.db, book_w, 38.88, "exact max", now)
        assert res["cash"] == pytest.approx(1.12)
        assert res["equity"] == pytest.approx(11.12)
        assert res["cash"] >= 0.10 * res["equity"] - 1e-12

        # Already below buffer -> max_withdrawable = 0.0.
        eng.sset("W", "cash", 0.50)
        assert accounting.max_withdrawable(eng.db, book_w) == 0.0
    finally:
        eng.db.conn.close()


@pytest.mark.parametrize(
    "bad_amount",
    [
        0,
        0.0,
        -10.0,
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("Infinity"),
        accounting.MAX_CASH_FLOW_USD + 0.01,
        accounting.MAX_DEPOSIT_USD + 0.01,
        1_000_001,
        0.004,
        0.005,  # banker's rounds to 0.00 < 0.01
        "not-a-number",
        "",
        True,
    ],
)
def test_validation_rejects_bad_amounts_and_writes_nothing(tmp_path: Path, bad_amount: Any) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        state_before = {r["key"]: r["value"] for r in eng.db.q("SELECT key, value FROM state")}

        with pytest.raises(ValueError):
            accounting.deposit(eng.db, eng.cfg, "W", bad_amount, "bad", 1_796_000_000.0)
        with pytest.raises(ValueError):
            accounting.withdraw_manual(eng.db, book_w, bad_amount, "bad", 1_796_000_000.0)
        with pytest.raises(ValueError):
            accounting.withdraw_to(eng.db, book_w, bad_amount, "bad", 1_796_000_000.0)

        state_after = {r["key"]: r["value"] for r in eng.db.q("SELECT key, value FROM state")}
        assert state_after == state_before
        assert eng.db.q("SELECT * FROM cash_flows") == []
    finally:
        eng.db.conn.close()


def test_withdrawal_guard_refusals_and_uninitialised_book(tmp_path: Path) -> None:
    cfg = _load_test_cfg(tmp_path)
    book_w = cfg.book("W")
    assert book_w is not None
    now = 1_796_000_000.0

    # Uninitialised book checks
    db_u = DB(tmp_path / "uninit.db")
    try:
        with pytest.raises(ValueError, match="not initialised"):
            accounting.deposit(db_u, cfg, "W", 25.0, "uninit", now)
        with pytest.raises(ValueError, match="not initialised"):
            accounting.withdraw_manual(db_u, book_w, 10.0, "uninit", now)
        with pytest.raises(ValueError, match="not initialised"):
            accounting.withdraw_to(db_u, book_w, 10.0, "uninit", now)
        with pytest.raises(ValueError, match="not initialised"):
            accounting.max_withdrawable(db_u, book_w)
        assert db_u.q("SELECT * FROM state WHERE key LIKE 'book.%'") == []
        assert db_u.q("SELECT * FROM cash_flows") == []

        # Unknown book on deposit
        accounting.init_books(cfg, db_u, now)
        state_before = {r["key"]: r["value"] for r in db_u.q("SELECT key, value FROM state")}
        with pytest.raises(ValueError, match="unknown book"):
            accounting.deposit(db_u, cfg, "NOPE", 25.0, "unknown", now)
        assert {r["key"]: r["value"] for r in db_u.q("SELECT key, value FROM state")} == state_before
        assert db_u.q("SELECT * FROM cash_flows") == []
    finally:
        db_u.conn.close()

    # Guard refusals with open positions: cash=30, open=20 -> eq=50, a_max = floor((30 - 5)/0.9) = 27.77.
    guards_dir = tmp_path / "guards"
    guards_dir.mkdir()
    eng = _make_engine(guards_dir)
    try:
        _insert_open_trade(eng, 20.0, now)
        eng.sset("W", "cash", 30.0)
        state_before = {r["key"]: r["value"] for r in eng.db.q("SELECT key, value FROM state")}

        # 1. Amount > cash
        with pytest.raises(ValueError, match=r"max withdrawable now is \$27\.77.*open positions use \$20\.00"):
            accounting.withdraw_manual(eng.db, book_w, 35.0, "over cash", now)

        # 2. Cash floor breach (28 <= cash 30, but breaches 10% buffer)
        with pytest.raises(ValueError, match=r"max withdrawable now is \$27\.77.*open positions use \$20\.00"):
            accounting.withdraw_manual(eng.db, book_w, 28.0, "buffer breach", now)

        # 3. withdraw_to above or equal to equity
        with pytest.raises(ValueError, match=r"equity is already \$50\.00, nothing to withdraw"):
            accounting.withdraw_to(eng.db, book_w, 50.0, "equal", now)
        with pytest.raises(ValueError, match=r"equity is already \$50\.00, nothing to withdraw"):
            accounting.withdraw_to(eng.db, book_w, 60.0, "above", now)

        # 4. withdraw_to blocked by open positions (target 20 needs 30 > 27.77; lowest reachable = 50 - 27.77 = 22.23)
        with pytest.raises(
            ValueError,
            match=r"max withdrawable now is \$27\.77, lowest reachable balance is \$22\.23",
        ):
            accounting.withdraw_to(eng.db, book_w, 20.0, "blocked", now)

        assert {r["key"]: r["value"] for r in eng.db.q("SELECT key, value FROM state")} == state_before
        assert eng.db.q("SELECT * FROM cash_flows") == []
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 7. No double skim after manual harvest
def test_month_end_after_manual_harvest_no_double_skim(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path)
    try:
        book_w = eng.cfg.book("W")
        assert book_w is not None
        now = 1_796_101_205.0

        # Start 50, deposit 50 (contrib=100, hwm=100), then gain 20 (cash=120, tv=120).
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "dep", now - 300)
        eng.sset("W", "cash", 120.0)

        # Harvest all $20 of this period's profit by hand -> cash=100, wd=20, tv=120, hwm=120.
        r = accounting.withdraw_manual(eng.db, book_w, 20.0, "manual harvest all", now - 200)
        assert r["pp"] == pytest.approx(20.0) and r["cp"] == pytest.approx(0.0)
        assert r["hwm"] == pytest.approx(120.0)

        # Month-end immediately after -> amount 0, NO double skim, NO auto_withdrawal row!
        eng.withdraw(book_w, "2026-11", now - 100)
        wd_rows = eng.db.q("SELECT * FROM withdrawals ORDER BY id")
        assert len(wd_rows) == 1
        assert wd_rows[0]["amount"] == 0.0
        assert wd_rows[0]["note"] == "no new profit above high-water mark"
        assert eng.db.q("SELECT * FROM cash_flows WHERE type='auto_withdrawal'") == []

        # Next month: gain a NEW $10 (cash=110, wd=20, tv=130, hwm=120).
        # Month-end skims 50% of ONLY the newer $10 = $5!
        eng.sset("W", "cash", 110.0)
        eng.withdraw(book_w, "2026-12", now)
        wd_rows = eng.db.q("SELECT * FROM withdrawals ORDER BY id")
        assert len(wd_rows) == 2
        assert wd_rows[1]["new_profit"] == pytest.approx(10.0)
        assert wd_rows[1]["amount"] == pytest.approx(5.0)
        assert eng.cash("W") == pytest.approx(105.0)
        assert eng.withdrawn("W") == pytest.approx(25.0)
        assert float(eng.sget("W", "hwm")) == pytest.approx(130.0)

        # Check all cash_flows rows, cash_after, and summary.
        cf_rows = eng.db.q("SELECT * FROM cash_flows ORDER BY id")
        assert [(row["type"], row["amount"], row["profit_part"], row["capital_part"], row["cash_after"]) for row in cf_rows] == [
            ("deposit", 50.0, 0.0, 50.0, 100.0),
            ("manual_withdrawal", 20.0, 20.0, 0.0, 100.0),
            ("auto_withdrawal", 5.0, 5.0, 0.0, 105.0),
        ]
        summary = accounting.cash_flow_summary(eng.db, "W")
        assert summary == {
            "deposits_total": 50.0,
            "manual_withdrawals_total": 20.0,
            "manual_profit_total": 20.0,
            "manual_capital_total": 0.0,
            "auto_withdrawals_total": 5.0,
            "net_deposits": 50.0,
            "contributed": 100.0,
            "n_flows": 2,
        }
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 8. Reports
def test_reports_return_on_contributed_and_cash_flows_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rep_dir = tmp_path / "reports"
    rep_dir.mkdir()
    monkeypatch.setattr(reports, "REPORT_DIR", rep_dir)

    day = "2026-11-26"
    now = lst_day_start(day, -5) + 20 * 3600

    # Zero deposit/manual flows (even with an auto-withdrawal!): no Cash flows line or table.
    zero_dir = tmp_path / "zero"
    zero_dir.mkdir()
    eng0 = _make_engine(zero_dir)
    try:
        eng0.sset("W", "cash", 60.0)
        eng0.withdraw(eng0.cfg.books[0], "2026-10", now - 7200)
        st0 = reports._state(eng0, eng0.cfg.books[0], now)
        assert st0["start"] == pytest.approx(50.0)
        assert st0["contributed"] == pytest.approx(50.0)
        assert st0["deposits"] == pytest.approx(0.0)
        assert st0["n_flows"] == 0
        assert st0["auto_withdrawals"] == pytest.approx(5.0)

        daily0 = reports.daily_summary(eng0, now)
        weekly0, md_path0 = reports.weekly_report(eng0, now)
        md0 = md_path0.read_text(encoding="utf-8")
        assert "Cash flows to date:" not in daily0
        assert "Cash flows to date:" not in weekly0
        assert "### Cash flows" not in md0
        assert "| Month | Withdrawn | New profit above HWM | Note |" in md0
    finally:
        eng0.db.conn.close()

    # With deposit + manual withdrawal + auto withdrawal:
    # Start 50, deposit 50 (contrib=100), gain 15 (cash=115), manual withdraw 25 (pp=15, cp=10 -> cash=90, wd=15, contrib=90, tv=105).
    # Then gain 10 (cash=100, wd=15, tv=115), auto withdraw 50% of 10 = 5 (cash=95, wd=20, tv=115).
    # Return on contributed = (115 / 90 - 1) * 100 = +27.78% -> +27.8% in reports.
    dep_dir = tmp_path / "with_flows"
    dep_dir.mkdir()
    eng1 = _make_engine(dep_dir)
    try:
        book_w = eng1.cfg.books[0]
        accounting.deposit(eng1.db, eng1.cfg, "W", 50.0, "nov top up", now - 3600)
        eng1.sset("W", "cash", 115.0)
        accounting.withdraw_manual(eng1.db, book_w, 25.0, "harvest and trim", now - 1800)
        eng1.sset("W", "cash", 100.0)
        eng1.withdraw(book_w, "2026-10", now - 900)

        st1 = reports._state(eng1, book_w, now)
        assert st1["start"] == pytest.approx(50.0)
        assert st1["contributed"] == pytest.approx(90.0)
        assert st1["deposits"] == pytest.approx(50.0)
        assert st1["manual_withdrawals"] == pytest.approx(25.0)
        assert st1["manual_profit"] == pytest.approx(15.0)
        assert st1["manual_capital"] == pytest.approx(10.0)
        assert st1["auto_withdrawals"] == pytest.approx(5.0)
        assert st1["n_flows"] == 2
        assert st1["tv"] == pytest.approx(115.0)

        expected_line = (
            "Cash flows to date: deposits $50.00, manual withdrawals $25.00 "
            "(profit $15.00, capital $10.00), contributed capital $90.00"
        )
        daily1 = reports.daily_summary(eng1, now)
        weekly1, md_path1 = reports.weekly_report(eng1, now)
        md1 = md_path1.read_text(encoding="utf-8")

        assert "total $115.00 (+27.8%)" in daily1
        assert expected_line in daily1

        assert "total $115.00 (+27.8%)" in weekly1
        assert expected_line in weekly1

        assert "total $115.00 (+27.8%)" in md1
        assert f"- {expected_line}" in md1
        assert "### Cash flows" in md1
        assert "| Date (ET) | Type | Amount | Profit part | Capital part | Cash after | Note |" in md1
        assert "| deposit | $50.00 | $0.00 | $50.00 | $100.00 | nov top up |" in md1
        assert "| manual_withdrawal | $25.00 | $15.00 | $10.00 | $90.00 | harvest and trim |" in md1
        # Auto withdrawal stays in the withdrawals table, NOT in the Cash flows table.
        assert "auto_withdrawal" not in md1
        assert "| 2026-10 | $5.00 |" in md1
    finally:
        eng1.db.conn.close()


# --------------------------------------------------------------------------- 9. Heartbeat top-level cash_flows
def test_heartbeat_top_level_cash_flows(tmp_path: Path) -> None:
    from paper import telemetry

    eng = _make_engine(tmp_path)
    try:
        hb_path = tmp_path / "heartbeat.json"
        now = 1_796_000_000.0
        eng.last_heartbeat = 0.0
        telemetry.heartbeat(eng, now, heartbeat_path=hb_path)
        hb0 = json.loads(hb_path.read_text(encoding="utf-8"))
        assert "cash_flows" not in hb0
        orig_book_keys = set(hb0["books"]["W"].keys())

        # Record a deposit and a manual withdrawal; heartbeat gains top-level cash_flows while books stays unchanged.
        accounting.deposit(eng.db, eng.cfg, "W", 50.0, "dep", now + 10)
        eng.sset("W", "cash", 110.0)
        accounting.withdraw_manual(eng.db, eng.cfg.books[0], 15.0, "wd", now + 20)
        eng.last_heartbeat = 0.0
        telemetry.heartbeat(eng, now + 120, heartbeat_path=hb_path)
        hb1 = json.loads(hb_path.read_text(encoding="utf-8"))

        assert set(hb1["books"]["W"].keys()) == orig_book_keys
        assert hb1["cash_flows"] == {
            "W": {
                "contributed": 95.0,
                "net_deposits": 45.0,
                "deposits_total": 50.0,
                "manual_withdrawals_total": 15.0,
                "manual_profit_total": 10.0,
                "manual_capital_total": 5.0,
                "auto_withdrawals_total": 0.0,
            }
        }

        # Verify heartbeat emits top-level cash_flows when only auto_withdrawal exists (n_flows == 0).
        auto_dir = tmp_path / "auto_only"
        auto_dir.mkdir()
        eng_auto = _make_engine(auto_dir)
        try:
            eng_auto.sset("W", "cash", 60.0)
            eng_auto.withdraw(eng_auto.cfg.books[0], "2026-10", now)
            hb_auto_path = auto_dir / "heartbeat.json"
            eng_auto.last_heartbeat = 0.0
            telemetry.heartbeat(eng_auto, now + 120, heartbeat_path=hb_auto_path)
            hb_auto = json.loads(hb_auto_path.read_text(encoding="utf-8"))
            assert hb_auto["cash_flows"] == {
                "W": {
                    "contributed": 50.0,
                    "net_deposits": 0.0,
                    "deposits_total": 0.0,
                    "manual_withdrawals_total": 0.0,
                    "manual_profit_total": 0.0,
                    "manual_capital_total": 0.0,
                    "auto_withdrawals_total": 5.0,
                }
            }
        finally:
            eng_auto.db.conn.close()
    finally:
        eng.db.conn.close()


# --------------------------------------------------------------------------- 10. Atomicity & rollback
def test_state_txn_concurrent_deposit_and_bot_cash_updates_no_lost_update(tmp_path: Path) -> None:
    cfg = _load_test_cfg(tmp_path)
    db_path = tmp_path / "concurrent_dep.db"
    db_main = DB(db_path)
    accounting.init_books(cfg, db_main, 1_796_000_000.0)
    db_worker = DB(db_path)

    n_ops = 40
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _deposit_worker() -> None:
        try:
            barrier.wait()
            for i in range(n_ops):
                accounting.deposit(db_worker, cfg, "W", 10.00, f"dep-{i}", 1_796_000_000.0 + i)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_deposit_worker)
    t.start()
    try:
        barrier.wait()
        for _ in range(n_ops):
            with db_main.state_txn() as tx:
                cash_now = float(tx.get(accounting.book_key("W", "cash")))
                tx.set(accounting.book_key("W", "cash"), round(cash_now - 1.25, 6))
        t.join(timeout=30)
        assert not t.is_alive()
        assert errors == []

        expected_cash = round(50.0 + n_ops * 10.00 - n_ops * 1.25, 6)
        assert accounting.cash(db_main, "W") == pytest.approx(expected_cash)
        assert accounting.total_deposits(db_main, "W") == pytest.approx(n_ops * 10.00)
        assert accounting.contributed(db_main, "W") == pytest.approx(50.0 + n_ops * 10.00)
        assert len(db_main.q("SELECT * FROM cash_flows WHERE type='deposit'")) == n_ops
    finally:
        db_worker.conn.close()
        db_main.conn.close()


def test_state_txn_concurrent_manual_withdrawal_and_bot_cash_updates_no_lost_update(tmp_path: Path) -> None:
    cfg = _load_test_cfg(tmp_path)
    book_w = cfg.book("W")
    assert book_w is not None
    db_path = tmp_path / "concurrent_wd.db"
    db_main = DB(db_path)
    accounting.init_books(cfg, db_main, 1_796_000_000.0)
    # Seed ample cash so 40 manual withdrawals of $2.00 never hit the cash floor.
    accounting.deposit(db_main, cfg, "W", 500.00, "seed", 1_796_000_000.0)
    db_worker = DB(db_path)

    n_ops = 40
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _withdraw_worker() -> None:
        try:
            barrier.wait()
            for i in range(n_ops):
                accounting.withdraw_manual(db_worker, book_w, 2.00, f"wd-{i}", 1_796_000_100.0 + i)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_withdraw_worker)
    t.start()
    try:
        barrier.wait()
        for _ in range(n_ops):
            # Mirror settlement.py's atomic cash credit inside state_txn.
            with db_main.state_txn() as tx:
                cash_now = float(tx.get(accounting.book_key("W", "cash")))
                tx.set(accounting.book_key("W", "cash"), round(cash_now + 1.50, 6))
        t.join(timeout=30)
        assert not t.is_alive()
        assert errors == []

        expected_cash = round(550.0 - n_ops * 2.00 + n_ops * 1.50, 6)
        assert accounting.cash(db_main, "W") == pytest.approx(expected_cash)
        summary = accounting.cash_flow_summary(db_main, "W")
        assert summary["manual_withdrawals_total"] == pytest.approx(n_ops * 2.00)
        assert len(db_main.q("SELECT * FROM cash_flows WHERE type='manual_withdrawal'")) == n_ops
    finally:
        db_worker.conn.close()
        db_main.conn.close()


def test_state_txn_rolls_back_on_exception(tmp_path: Path) -> None:
    cfg = _load_test_cfg(tmp_path)
    db = DB(tmp_path / "rollback.db")
    try:
        accounting.init_books(cfg, db, 1_796_000_000.0)
        cash_before = accounting.cash(db, "W")
        with pytest.raises(RuntimeError, match="boom"):
            with db.state_txn() as tx:
                tx.set(accounting.book_key("W", "cash"), cash_before + 999.0)
                tx.execute(
                    "INSERT INTO cash_flows(ts,book,type,amount,profit_part,capital_part,cash_after,note)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (1_796_000_000.0, "W", "deposit", 999.0, 0.0, 999.0, cash_before + 999.0, "should rollback"),
                )
                raise RuntimeError("boom")
        assert accounting.cash(db, "W") == pytest.approx(cash_before)
        assert db.q("SELECT * FROM cash_flows") == []
        assert not db.conn.in_transaction
    finally:
        db.conn.close()


# --------------------------------------------------------------------------- 11. CLI (--deposit, --withdraw, --withdraw-to, --status)
def test_cli_cash_flows_and_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import paper.db as paper_db
    import run_paper

    cfg = _load_test_cfg(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "paper.db"
    hb_path = data_dir / "heartbeat.json"
    stop_path = data_dir / "STOP"

    db_init = DB(db_path)
    accounting.init_books(cfg, db_init, 1_796_000_000.0)
    db_init.conn.close()

    monkeypatch.setattr(paper_db, "DATA_DIR", data_dir)
    monkeypatch.setattr(run_paper, "HEARTBEAT_PATH", hb_path)
    monkeypatch.setattr(run_paper, "STOP_FLAG", stop_path)
    monkeypatch.setattr(run_paper, "load_config", lambda: cfg)
    monkeypatch.setattr(run_paper, "setup_logging", lambda console=False: logging.getLogger("paper"))

    # Stale heartbeat to confirm --status reads cash-flow metrics from DB, not heartbeat.
    hb_path.write_text(
        json.dumps(
            {
                "ts": 1_796_000_000.0,
                "pid": 1234,
                "ws_connected": False,
                "markets_tracked": 0,
                "rest_requests": 0,
                "rain_enabled": True,
                "rain": {},
                "metar": {},
                "books": {
                    "W": {
                        "name": cfg.books[0].name,
                        "equity": 50.0,
                        "cash": 50.0,
                        "withdrawn": 0.0,
                        "total_value": 50.0,
                        "open_positions": 0,
                        "split": cfg.books[0].split_text(cfg),
                        "halted": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. --status with zero flows: no Cash flows line.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--status"])
    assert run_paper.main() == 0
    out_status0 = capsys.readouterr().out
    assert "Book W" in out_status0
    assert "Cash flows:" not in out_status0

    # 2. --deposit abort on "no" -> exit 1, nothing written.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--deposit", "25", "--note", "abort-me"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": "no")
    assert run_paper.main() == 1
    out_abort = capsys.readouterr().out
    assert "Before:" in out_abort
    assert "aborted" in out_abort.lower()

    # 3. --deposit 50 --note x --yes -> exit 0, prints balances incl. net deposits & return on contributed.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--deposit", "50", "--note", "x", "--yes"])
    assert run_paper.main() == 0
    out_dep = capsys.readouterr().out
    assert "Recorded deposit #1 of $50.00" in out_dep
    assert "Cash:" in out_dep and "$100.00" in out_dep
    assert "Net deposits:" in out_dep
    assert "Contributed capital:" in out_dep
    assert "Return on contributed:" in out_dep
    assert "High-water mark:" in out_dep
    assert "Peak total value:" in out_dep

    # Add $20 simulated trading gain -> cash=120, contrib=100.
    db_gain = DB(db_path)
    try:
        db_gain.set(accounting.book_key("W", "cash"), 120.0)
    finally:
        db_gain.conn.close()

    # 4. --withdraw 30 without --yes and answering "no": prints amount, profit/capital split, Before/After; exit 1.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--withdraw", "30", "--note", "abort-wd"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": "no")
    assert run_paper.main() == 1
    out_wd_abort = capsys.readouterr().out
    assert "$30.00" in out_wd_abort
    assert "profit $20.00, capital $10.00" in out_wd_abort
    assert "Before:" in out_wd_abort
    assert "After:" in out_wd_abort
    assert "aborted" in out_wd_abort.lower()

    # 5. --withdraw 30 --note harvest --yes -> exit 0, prints balances (cash 90, wd 20, tv 110, contrib 90, net dep 40).
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--withdraw", "30", "--note", "harvest", "--yes"])
    assert run_paper.main() == 0
    out_wd_ok = capsys.readouterr().out
    assert "Recorded manual withdrawal #2 of $30.00 (profit $20.00, capital $10.00)" in out_wd_ok
    assert "Cash:" in out_wd_ok and "$90.00" in out_wd_ok
    assert "Net deposits:" in out_wd_ok and "$40.00" in out_wd_ok
    assert "Contributed capital:" in out_wd_ok and "$90.00" in out_wd_ok
    assert "Return on contributed: +22.22%" in out_wd_ok

    # 6. --withdraw-to 50 confirmed with "yes" -> withdraws 40 (pure capital), exit 0.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--withdraw-to", "50", "--note", "back to 50"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": "yes")
    assert run_paper.main() == 0
    out_wto = capsys.readouterr().out
    assert "Split:  profit $0.00, capital $40.00" in out_wto
    assert "Recorded manual withdrawal #3 of $40.00 (profit $0.00, capital $40.00)" in out_wto
    assert "Return on contributed: +40.00%" in out_wto

    # 7. --status with flows: prints exact Cash flows line right after Book line from DB.
    # Total deposits = 50, manual withdrawals = 70 (profit 20, capital 50), net deposits = 0, contributed = 50, tv = 70 -> +40.00%.
    monkeypatch.setattr(sys, "argv", ["run_paper.py", "--status"])
    assert run_paper.main() == 0
    out_status1 = capsys.readouterr().out
    lines = out_status1.splitlines()
    book_idx = next(i for i, ln in enumerate(lines) if "  Book W " in ln)
    assert lines[book_idx + 1] == (
        "    Cash flows: deposits $50.00, manual withdrawals $70.00 "
        "(profit $20.00, capital $50.00), net deposits $0.00, "
        "contributed capital $50.00, return on contributed +40.00%"
    )

    # 8. Refusals -> exit 2, one-line error on stderr, nothing written.
    for argv in (
        ["run_paper.py", "--deposit", "-10", "--yes"],
        ["run_paper.py", "--deposit", "0.004", "--yes"],
        ["run_paper.py", "--withdraw", "999", "--yes"],
        ["run_paper.py", "--withdraw", "0", "--yes"],
        ["run_paper.py", "--withdraw-to", "50", "--yes"],  # equity already 50
        ["run_paper.py", "--withdraw-to", "80", "--yes"],  # above equity
        ["run_paper.py", "--withdraw", "10", "--book", "NOPE", "--yes"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        assert run_paper.main() == 2
        captured = capsys.readouterr()
        assert captured.err.strip()
        assert len(captured.err.strip().splitlines()) == 1

    # 9. Mutual exclusion via argparse -> SystemExit(2).
    for argv in (
        ["run_paper.py", "--deposit", "10", "--withdraw", "5", "--yes"],
        ["run_paper.py", "--deposit", "10", "--withdraw-to", "50", "--yes"],
        ["run_paper.py", "--withdraw", "5", "--withdraw-to", "50", "--yes"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            run_paper.main()
        assert exc_info.value.code == 2
        capsys.readouterr()

    # 10. Combining cash flow flags with other mode flags -> exit 2.
    for flow_flag in (["--deposit", "10"], ["--withdraw", "10"], ["--withdraw-to", "20"]):
        for extra in (["--minutes", "1"], ["--discover"], ["--report", "daily"], ["--status"]):
            monkeypatch.setattr(sys, "argv", ["run_paper.py", *flow_flag, "--yes", *extra])
            assert run_paper.main() == 2
            capsys.readouterr()

    # Verify DB unchanged after all rejected CLI calls.
    db_final = DB(db_path)
    try:
        assert accounting.cash(db_final, "W") == pytest.approx(50.0)
        assert len(db_final.q("SELECT * FROM cash_flows")) == 3
    finally:
        db_final.conn.close()


# --------------------------------------------------------------------------- 12. Missing baseline commit skip
def test_backtest_parity_skips_when_baseline_commit_missing() -> None:
    from tests import test_backtest_parity as tbp

    missing_rev = "0000000000000000000000000000000000000000"
    assert tbp.baseline_commit_available(missing_rev) is False
    with pytest.raises(pytest.skip.Exception, match=missing_rev):
        tbp._require_baseline_commit(missing_rev)
