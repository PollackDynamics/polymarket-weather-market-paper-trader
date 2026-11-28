"""Book accounting, banker's rounding, side labels, external cash flows, and month-end withdrawals.

See HANDOFF sections 3 (allocations/equity), 10 (withdrawals & cash flows), and 11 (state keys).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from . import slack
from .util import et

if TYPE_CHECKING:
    from .config import BookCfg, Config, Sleeve
    from .db import DB, _StateTxn
    from .engine import Engine

log = logging.getLogger("paper.engine")

MIN_WITHDRAWAL_USD = 0.01
MIN_CASH_FLOW_USD = 0.01
MIN_DEPOSIT_USD = MIN_CASH_FLOW_USD
MAX_CASH_FLOW_USD = 1_000_000.0
MAX_DEPOSIT_USD = MAX_CASH_FLOW_USD
CASH_FLOW_TYPES = ("deposit", "manual_withdrawal", "auto_withdrawal")
CAPPED_EPS = 1e-12


def cents(x: float) -> float:
    """Round a dollar amount to $0.01 using banker's rounding (ROUND_HALF_EVEN)."""
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def side_label(sleeve: Sleeve | None, side: str) -> str:
    """Human-readable side label ('Yes'/'No' for weather/rain; 'Up'/'Down' otherwise)."""
    if sleeve is not None and (sleeve.is_weather or sleeve.is_rain):
        return "Yes" if side == "up" else "No"
    return "Up" if side == "up" else "Down"


def book_key(book: str, key: str) -> str:
    """State table key namespace for a paper book (HANDOFF section 11)."""
    return f"book.{book}.{key}"


def init_books(cfg: Config, db: DB, now: float) -> bool:
    """Initialise any uninitialised paper books in ``state``.

    Returns True if at least one book was freshly created. On a fresh start at or after
    the daily summary hour, stamps ``last_daily`` (and ``last_weekly`` on the weekly day)
    so an empty initial summary is not posted immediately.
    """
    fresh = False
    for b in cfg.books:
        if db.get(book_key(b.id, "cash")) is None:
            fresh = True
            db.set_many({
                book_key(b.id, "cash"): b.start_equity,
                book_key(b.id, "withdrawn"): 0.0,
                book_key(b.id, "hwm"): b.start_equity,
                book_key(b.id, "peak_total"): b.start_equity,
                book_key(b.id, "start_ts"): now,
                book_key(b.id, "start_equity"): b.start_equity,
                book_key(b.id, "last_withdraw_month"): et(now).strftime("%Y-%m"),
            })
            log.info("initialised paper book %s (%s) with $%.2f", b.id, b.name, b.start_equity)
    if fresh:
        n = et(now)
        rep = cfg["reporting"]
        if n.hour >= int(rep["daily_hour"]):
            db.set("last_daily", n.date().isoformat())
            if n.weekday() == int(rep["weekly_weekday"]):
                db.set("last_weekly", n.date().isoformat())
    return fresh


def cash(db: DB, book: str) -> float:
    return float(db.get(book_key(book, "cash")))


def withdrawn(db: DB, book: str) -> float:
    return float(db.get(book_key(book, "withdrawn"), 0.0))


def open_cost(db: DB, book: str) -> float:
    r = db.q("SELECT COALESCE(SUM(cost),0) c FROM trades WHERE status='OPEN' AND book=?", (book,))
    return float(r[0]["c"])


def equity(db: DB, book: str) -> float:
    """Cash + open positions marked at cost (same marking as the backtest, HANDOFF section 3)."""
    return cash(db, book) + open_cost(db, book)


def total_value(db: DB, book: str) -> float:
    return equity(db, book) + withdrawn(db, book)


def contributed(db: DB, book: str, default: float = 0.0) -> float:
    """Return total contributed capital (start equity plus deposits) for ``book``.

    Falls back to the book's ``start_equity`` state key when ``contributed`` has not been
    written yet, and finally to ``default``.
    """
    val = db.get(book_key(book, "contributed"))
    if val is not None:
        return float(val)
    start = db.get(book_key(book, "start_equity"))
    if start is not None:
        return float(start)
    return float(default)


def total_deposits(db: DB, book: str) -> float:
    """Return the cumulative sum of recorded deposits for ``book``."""
    r = db.q("SELECT COALESCE(SUM(amount),0) s FROM cash_flows WHERE book=? AND type='deposit'", (book,))
    return round(float(r[0]["s"]), 6)


def cash_flow_summary(db: DB, book: str) -> dict[str, Any]:
    """Return external cash-flow totals and contributed capital for ``book``."""
    row = db.q(
        "SELECT "
        "COALESCE(SUM(CASE WHEN type='deposit' THEN amount ELSE 0 END), 0) AS deposits_total, "
        "COALESCE(SUM(CASE WHEN type='manual_withdrawal' THEN amount ELSE 0 END), 0) AS manual_withdrawals_total, "
        "COALESCE(SUM(CASE WHEN type='manual_withdrawal' THEN profit_part ELSE 0 END), 0) AS manual_profit_total, "
        "COALESCE(SUM(CASE WHEN type='manual_withdrawal' THEN capital_part ELSE 0 END), 0) AS manual_capital_total, "
        "COALESCE(SUM(CASE WHEN type='auto_withdrawal' THEN amount ELSE 0 END), 0) AS auto_withdrawals_total, "
        "COALESCE(SUM(CASE WHEN type IN ('deposit', 'manual_withdrawal') THEN 1 ELSE 0 END), 0) AS n_flows "
        "FROM cash_flows WHERE book=?",
        (book,),
    )[0]
    deposits_total = round(float(row["deposits_total"]), 6)
    manual_withdrawals_total = round(float(row["manual_withdrawals_total"]), 6)
    manual_profit_total = round(float(row["manual_profit_total"]), 6)
    manual_capital_total = round(float(row["manual_capital_total"]), 6)
    auto_withdrawals_total = round(float(row["auto_withdrawals_total"]), 6)
    net_deposits = round(deposits_total - manual_capital_total, 6)
    return {
        "deposits_total": deposits_total,
        "manual_withdrawals_total": manual_withdrawals_total,
        "manual_profit_total": manual_profit_total,
        "manual_capital_total": manual_capital_total,
        "auto_withdrawals_total": auto_withdrawals_total,
        "net_deposits": net_deposits,
        "contributed": round(contributed(db, book, 0.0), 6),
        "n_flows": int(row["n_flows"]),
    }


def _txn_open_cost(tx: _StateTxn, book: str) -> float:
    rows = tx.query("SELECT COALESCE(SUM(cost),0) c FROM trades WHERE status='OPEN' AND book=?", (book,))
    return float(rows[0]["c"])


def _txn_flow_totals(tx: _StateTxn, book: str) -> tuple[float, float]:
    """Return ``(deposits_total, net_deposits)`` inside an active transaction."""
    row = tx.query(
        "SELECT "
        "COALESCE(SUM(CASE WHEN type='deposit' THEN amount ELSE 0 END), 0) AS dep, "
        "COALESCE(SUM(CASE WHEN type='manual_withdrawal' THEN capital_part ELSE 0 END), 0) AS cap "
        "FROM cash_flows WHERE book=?",
        (book,),
    )[0]
    dep = round(float(row["dep"]), 6)
    cap = round(float(row["cap"]), 6)
    return dep, round(dep - cap, 6)


def _insert_cash_flow(
    tx: _StateTxn,
    ts: float,
    book: str,
    flow_type: str,
    amount: float,
    profit_part: float,
    capital_part: float,
    cash_after: float,
    note: str,
) -> int:
    if flow_type not in CASH_FLOW_TYPES:
        raise ValueError(f"invalid cash flow type {flow_type!r}; expected one of {CASH_FLOW_TYPES}")
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("cash flow amount must be positive and finite")
    cur = tx.execute(
        "INSERT INTO cash_flows(ts,book,type,amount,profit_part,capital_part,cash_after,note)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (ts, book, flow_type, amount, profit_part, capital_part, cash_after, note),
    )
    return int(cur.lastrowid)


def parse_cash_flow_amount(amount: float | int | Decimal | str, label: str = "amount") -> float:
    """Validate and round a cash-flow amount or balance to $0.01 using banker's rounding."""
    if isinstance(amount, bool):
        raise ValueError(f"{label} must be a positive number")
    if isinstance(amount, Decimal):
        dec = amount
    elif isinstance(amount, (int, float)):
        if not math.isfinite(float(amount)):
            raise ValueError(f"{label} must be finite")
        dec = Decimal(str(amount))
    elif isinstance(amount, str):
        raw = amount.strip()
        if not raw:
            raise ValueError(f"{label} must not be empty")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"invalid {label}: {amount!r}") from exc
    else:
        raise ValueError(f"invalid {label} type: {type(amount).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{label} must be finite")
    if dec <= 0:
        raise ValueError(f"{label} must be positive")
    if dec > Decimal(str(MAX_CASH_FLOW_USD)):
        raise ValueError(f"{label} exceeds maximum of ${MAX_CASH_FLOW_USD:,.2f}")
    rounded = float(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))
    if rounded < MIN_CASH_FLOW_USD:
        raise ValueError(f"{label} must be at least ${MIN_CASH_FLOW_USD:.2f} after rounding")
    if rounded > MAX_CASH_FLOW_USD:
        raise ValueError(f"{label} exceeds maximum of ${MAX_CASH_FLOW_USD:,.2f}")
    return rounded


def parse_deposit_amount(amount: float | int | Decimal | str) -> float:
    """Validate and round a deposit amount to $0.01 using banker's rounding."""
    return parse_cash_flow_amount(amount, label="deposit amount")


def _calc_max_withdrawable(cash_now: float, open_c: float, buf: float) -> float:
    """Compute max withdrawable cash respecting ``cash_after >= buf * equity_after``, floored to cents."""
    d_cash = Decimal(str(round(cash_now, 6)))
    d_open = Decimal(str(round(open_c, 6)))
    d_eq = d_cash + d_open
    d_buf = Decimal(str(buf))
    if d_buf >= Decimal("1"):
        return 0.0
    d_raw = min(d_cash, (d_cash - d_buf * d_eq) / (Decimal("1") - d_buf))
    if d_raw <= 0:
        return 0.0
    return float(d_raw.quantize(Decimal("0.01"), rounding=ROUND_FLOOR))


def max_withdrawable(db: DB, book_cfg: BookCfg) -> float:
    """Return the maximum manual withdrawal currently permitted for ``book_cfg`` (floored to cents)."""
    with db.state_txn() as tx:
        cash_val = tx.get(book_key(book_cfg.id, "cash"))
        if cash_val is None:
            raise ValueError(f"book {book_cfg.id!r} is not initialised")
        cash_now = float(cash_val)
        open_c = _txn_open_cost(tx, book_cfg.id)
    return _calc_max_withdrawable(cash_now, open_c, float(book_cfg.cash_buffer_pct))


def _read_book_state_in_txn(tx: _StateTxn, book: str, cfg_start: float) -> dict[str, float]:
    cash_val = tx.get(book_key(book, "cash"))
    if cash_val is None:
        raise ValueError(f"book {book!r} is not initialised")
    cash_now = float(cash_val)
    wd_now = float(tx.get(book_key(book, "withdrawn"), 0.0))
    open_c = _txn_open_cost(tx, book)
    eq_now = round(cash_now + open_c, 6)
    tv_now = round(eq_now + wd_now, 6)
    start_val = tx.get(book_key(book, "start_equity"))
    contrib_val = tx.get(book_key(book, "contributed"))
    if contrib_val is not None:
        contrib_now = float(contrib_val)
    elif start_val is not None:
        contrib_now = float(start_val)
    else:
        contrib_now = float(cfg_start)
    hwm_val = tx.get(book_key(book, "hwm"))
    if hwm_val is not None:
        hwm_now = float(hwm_val)
    elif start_val is not None:
        hwm_now = float(start_val)
    else:
        hwm_now = tv_now
    peak_val = tx.get(book_key(book, "peak_total"))
    peak_now = float(peak_val) if peak_val is not None else tv_now
    return {
        "cash": cash_now,
        "open_cost": open_c,
        "equity": eq_now,
        "withdrawn": wd_now,
        "total_value": tv_now,
        "contributed": contrib_now,
        "hwm": hwm_now,
        "peak_total": peak_now,
    }


def _plan_manual_withdrawal(
    st: dict[str, float],
    buf: float,
    *,
    amount: float | None = None,
    target_balance: float | None = None,
) -> dict[str, Any]:
    """Validate guards and compute profit/capital split and post-withdrawal balances."""
    cash_now = st["cash"]
    open_c = st["open_cost"]
    eq_now = st["equity"]
    wd_now = st["withdrawn"]
    tv_before = st["total_value"]
    contrib_now = st["contributed"]
    hwm_now = st["hwm"]
    peak_now = st["peak_total"]
    a_max = _calc_max_withdrawable(cash_now, open_c, buf)

    if target_balance is not None:
        if target_balance >= eq_now:
            raise ValueError(f"equity is already ${eq_now:.2f}, nothing to withdraw")
        amt = cents(eq_now - target_balance)
        if amt < MIN_CASH_FLOW_USD:
            raise ValueError(f"equity is already ${eq_now:.2f}, nothing to withdraw")
        if amt > MAX_CASH_FLOW_USD:
            raise ValueError(f"withdrawal amount exceeds maximum of ${MAX_CASH_FLOW_USD:,.2f}")
    else:
        assert amount is not None
        amt = float(amount)

    d_amt = Decimal(str(round(amt, 6)))
    d_cash = Decimal(str(round(cash_now, 6)))
    d_open = Decimal(str(round(open_c, 6)))
    d_eq = d_cash + d_open
    d_buf = Decimal(str(buf))

    exceeds_cash = d_amt > d_cash
    breaches_floor = (d_cash - d_amt) < d_buf * (d_eq - d_amt)
    if exceeds_cash or breaches_floor:
        floor_detail = f"cash floor keeps {buf * 100:g}% of equity as cash; open positions use ${open_c:.2f}"
        if target_balance is not None:
            lowest_bal = max(0.0, round(eq_now - a_max, 2))
            raise ValueError(
                f"cannot withdraw to ${target_balance:.2f} (needs ${amt:.2f}): "
                f"max withdrawable now is ${a_max:.2f}, lowest reachable balance is ${lowest_bal:.2f} "
                f"({floor_detail})"
            )
        if exceeds_cash:
            raise ValueError(
                f"cannot withdraw ${amt:.2f}: exceeds available cash ${cash_now:.2f}; "
                f"max withdrawable now is ${a_max:.2f} ({floor_detail})"
            )
        raise ValueError(
            f"cannot withdraw ${amt:.2f}: max withdrawable now is ${a_max:.2f} ({floor_detail})"
        )

    unharvested = max(0.0, eq_now - contrib_now)
    pp = round(min(amt, unharvested), 6)
    if pp <= 0.0:
        pp = 0.0
    cp = round(amt - pp, 6)
    if cp <= 0.0:
        cp = 0.0

    new_cash = round(cash_now - amt, 6)
    if abs(new_cash) < 1e-9:
        new_cash = 0.0
    new_wd = round(wd_now + pp, 6)
    unpaid_profit = max(0.0, tv_before - hwm_now)
    hwm_profit_bump = min(pp, unpaid_profit)
    new_hwm = max(0.0, round(hwm_now + hwm_profit_bump - cp, 6))
    new_peak = max(0.0, round(peak_now - cp, 6))
    new_contributed = max(0.0, round(contrib_now - cp, 6))
    new_equity = round(new_cash + open_c, 6)
    new_tv = round(new_equity + new_wd, 6)

    return {
        "amount": amt,
        "profit_part": pp,
        "capital_part": cp,
        "pp": pp,
        "cp": cp,
        "max_withdrawable": a_max,
        "before": dict(st),
        "after": {
            "cash": new_cash,
            "open_cost": open_c,
            "equity": new_equity,
            "withdrawn": new_wd,
            "total_value": new_tv,
            "contributed": new_contributed,
            "hwm": new_hwm,
            "peak_total": new_peak,
        },
    }


def preview_manual_withdrawal(
    db: DB,
    book_cfg: BookCfg,
    amount: float | int | Decimal | str,
) -> dict[str, Any]:
    """Validate and preview a manual withdrawal without writing to the database."""
    amt = parse_cash_flow_amount(amount, label="withdrawal amount")
    with db.state_txn() as tx:
        st = _read_book_state_in_txn(tx, book_cfg.id, book_cfg.start_equity)
    return _plan_manual_withdrawal(st, float(book_cfg.cash_buffer_pct), amount=amt)


def preview_withdraw_to(
    db: DB,
    book_cfg: BookCfg,
    balance: float | int | Decimal | str,
) -> dict[str, Any]:
    """Validate and preview a withdraw-to-balance operation without writing to the database."""
    target = parse_cash_flow_amount(balance, label="target balance")
    with db.state_txn() as tx:
        st = _read_book_state_in_txn(tx, book_cfg.id, book_cfg.start_equity)
    return _plan_manual_withdrawal(st, float(book_cfg.cash_buffer_pct), target_balance=target)


def _withdraw_manual_txn(
    db: DB,
    book_cfg: BookCfg,
    *,
    amount: float | None = None,
    target_balance: float | None = None,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Execute a manual withdrawal (by amount or target equity balance) inside one BEGIN IMMEDIATE txn."""
    book = book_cfg.id
    buf = float(book_cfg.cash_buffer_pct)
    ts = time.time() if now is None else float(now)
    note_text = str(note or "")

    with db.state_txn() as tx:
        st = _read_book_state_in_txn(tx, book, book_cfg.start_equity)
        plan = _plan_manual_withdrawal(st, buf, amount=amount, target_balance=target_balance)
        after = plan["after"]
        amt = plan["amount"]
        pp = plan["profit_part"]
        cp = plan["capital_part"]

        tx.set(book_key(book, "cash"), after["cash"])
        tx.set(book_key(book, "withdrawn"), after["withdrawn"])
        tx.set(book_key(book, "contributed"), after["contributed"])
        tx.set(book_key(book, "hwm"), after["hwm"])
        tx.set(book_key(book, "peak_total"), after["peak_total"])

        flow_id = _insert_cash_flow(
            tx,
            ts,
            book,
            "manual_withdrawal",
            amt,
            pp,
            cp,
            after["cash"],
            note_text,
        )
        tot_dep, net_dep = _txn_flow_totals(tx, book)

    log.info(
        "manual withdrawal $%.2f recorded for book %s (profit $%.2f, capital $%.2f; cash $%.2f, contributed $%.2f)",
        amt,
        book,
        pp,
        cp,
        after["cash"],
        after["contributed"],
    )
    return {
        "id": flow_id,
        "book": book,
        "type": "manual_withdrawal",
        "ts": ts,
        "amount": amt,
        "profit_part": pp,
        "capital_part": cp,
        "pp": pp,
        "cp": cp,
        "note": note_text,
        "cash": after["cash"],
        "cash_after": after["cash"],
        "equity": after["equity"],
        "withdrawn": after["withdrawn"],
        "total_value": after["total_value"],
        "contributed": after["contributed"],
        "hwm": after["hwm"],
        "peak_total": after["peak_total"],
        "total_deposits": tot_dep,
        "net_deposits": net_dep,
    }


def withdraw_manual(
    db: DB,
    book_cfg: BookCfg,
    amount: float | int | Decimal | str,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Record a manual cash withdrawal atomically, harvesting unharvested profit first then capital.

    Allowed while a book is halted and while positions are open, subject to ``amount <= cash``
    and the book's cash buffer (``cash_after >= cash_buffer_pct * equity_after``). Logs one
    INFO line via ``paper.engine`` and never posts to Slack.
    """
    amt = parse_cash_flow_amount(amount, label="withdrawal amount")
    return _withdraw_manual_txn(db, book_cfg, amount=amt, note=note, now=now)


def withdraw_to(
    db: DB,
    book_cfg: BookCfg,
    balance: float | int | Decimal | str,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Withdraw enough cash to reduce book equity to ``balance``, subject to the cash floor guard.

    Computes ``amount = equity - balance`` inside the ``BEGIN IMMEDIATE`` transaction using
    current ``cash + open_cost``. Allowed while halted and with open positions.
    """
    target = parse_cash_flow_amount(balance, label="target balance")
    return _withdraw_manual_txn(db, book_cfg, target_balance=target, note=note, now=now)


def deposit(
    db: DB,
    cfg_or_book_ids: Config | Iterable[str],
    book: str,
    amount: float | int | Decimal | str,
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Record a cash deposit atomically so it is never counted as trading profit.

    In a single ``BEGIN IMMEDIATE`` transaction, adds the rounded amount to ``cash``,
    ``contributed``, ``hwm``, and ``peak_total``, and appends a row to ``cash_flows``.
    Lifting ``hwm`` and ``peak_total`` by the exact deposit amount ensures a deposit
    never triggers a month-end profit withdrawal and never masks a dollar drawdown.

    Deposits are allowed while a book is halted (a halt only pauses new entries for the
    rest of the ET day after a loss; cash is still cash) and while positions are open.
    Logs one INFO line via ``paper.engine`` and never posts to Slack.
    """
    if hasattr(cfg_or_book_ids, "books"):
        valid_books = {b.id for b in cfg_or_book_ids.books}
        book_cfg = cfg_or_book_ids.book(book) if hasattr(cfg_or_book_ids, "book") else None
        cfg_start = book_cfg.start_equity if book_cfg is not None else 0.0
    elif isinstance(cfg_or_book_ids, str):
        valid_books = {cfg_or_book_ids}
        cfg_start = 0.0
    else:
        valid_books = {b.id if hasattr(b, "id") else str(b) for b in cfg_or_book_ids}
        cfg_start = 0.0
    if book not in valid_books:
        raise ValueError(f"unknown book {book!r} (configured: {sorted(valid_books)})")

    amt = parse_cash_flow_amount(amount, label="deposit amount")
    ts = time.time() if now is None else float(now)
    note_text = str(note or "")

    with db.state_txn() as tx:
        st = _read_book_state_in_txn(tx, book, cfg_start)
        new_cash = round(st["cash"] + amt, 6)
        new_contributed = round(st["contributed"] + amt, 6)
        new_hwm = round(st["hwm"] + amt, 6)
        new_peak = round(st["peak_total"] + amt, 6)

        tx.set(book_key(book, "cash"), new_cash)
        tx.set(book_key(book, "contributed"), new_contributed)
        tx.set(book_key(book, "hwm"), new_hwm)
        tx.set(book_key(book, "peak_total"), new_peak)

        dep_id = _insert_cash_flow(
            tx,
            ts,
            book,
            "deposit",
            amt,
            0.0,
            amt,
            new_cash,
            note_text,
        )
        tot_dep, net_dep = _txn_flow_totals(tx, book)

    new_equity = round(new_cash + st["open_cost"], 6)
    new_tv = round(new_equity + st["withdrawn"], 6)
    log.info("deposit $%.2f recorded for book %s (contributed $%.2f)", amt, book, new_contributed)
    return {
        "id": dep_id,
        "book": book,
        "type": "deposit",
        "ts": ts,
        "amount": amt,
        "profit_part": 0.0,
        "capital_part": amt,
        "pp": 0.0,
        "cp": amt,
        "note": note_text,
        "cash": new_cash,
        "cash_after": new_cash,
        "equity": new_equity,
        "withdrawn": st["withdrawn"],
        "total_value": new_tv,
        "contributed": new_contributed,
        "hwm": new_hwm,
        "peak_total": new_peak,
        "total_deposits": tot_dep,
        "net_deposits": net_dep,
    }


def update_peak(eng: Engine, book: str) -> tuple[float, float]:
    """Update peak total value in state and return ``(peak_total, drawdown_fraction)``."""
    tv = eng.total_value(book)
    with eng.db.state_txn() as tx:
        peak_now = float(tx.get(eng.k(book, "peak_total"), tv))
        peak = max(peak_now, tv)
        tx.set(eng.k(book, "peak_total"), peak)
    return peak, (1 - tv / peak) if peak > 0 else 0.0


def check_month_end(eng: Engine, now: float) -> None:
    """Trigger month-end profit withdrawal once on the first step after an ET month rollover (HANDOFF section 10)."""
    if not eng.cfg["withdrawals"].get("enabled", True):
        return
    cur = et(now).strftime("%Y-%m")
    for b in eng.cfg.books:
        last = eng.sget(b.id, "last_withdraw_month")
        if last and cur != last:
            eng.withdraw(b, last, now)
            eng.sset(b.id, "last_withdraw_month", cur)


def withdraw(eng: Engine, b: BookCfg, month: str, now: float) -> None:
    """Withdraw ``share_of_new_profit`` (50%) of new total-value profit above HWM, respecting the cash buffer.

    Withdrawing ``a`` reduces both cash and equity by ``a``, so keeping post-withdrawal
    ``cash - a >= buf * (eq - a)`` requires ``a <= (cash - buf * eq) / (1 - buf)``.
    See HANDOFF section 10.
    """
    share = float(eng.cfg["withdrawals"]["share_of_new_profit"])
    buf = b.cash_buffer_pct
    eq, cur_cash = eng.equity(b.id), eng.cash(b.id)
    tv, hwm = cents(eq + eng.withdrawn(b.id)), float(eng.sget(b.id, "hwm"))
    new_profit = cents(max(0.0, tv - hwm))
    desired = cents(new_profit * share)
    slack_cash = cur_cash - buf * eq
    amount = cents(min(slack_cash / (1.0 - buf), cur_cash, desired)) if (slack_cash > 0 and desired > 0) else 0.0
    amount = max(0.0, amount)
    capped = 1 if desired >= MIN_WITHDRAWAL_USD and amount < desired - CAPPED_EPS else 0
    note = (
        "no new profit above high-water mark"
        if new_profit <= 0
        else "capped by free cash above the 10% buffer (positions not closed)"
        if capped
        else f"{share*100:g}% of new profit above HWM"
    )
    with eng.db.state_txn() as tx:
        cash_now = float(tx.get(eng.k(b.id, "cash")))
        wd_now = float(tx.get(eng.k(b.id, "withdrawn"), 0.0))
        if amount >= MIN_WITHDRAWAL_USD:
            cash_after = round(cash_now - amount, 6)
            wd_after = round(wd_now + amount, 6)
            tx.set(eng.k(b.id, "cash"), cash_after)
            tx.set(eng.k(b.id, "withdrawn"), wd_after)
            _insert_cash_flow(
                tx,
                now,
                b.id,
                "auto_withdrawal",
                amount,
                amount,
                0.0,
                cash_after,
                f"{month}: {note}",
            )
        else:
            amount = 0.0
            cash_after = cash_now
            wd_after = wd_now
        open_c = _txn_open_cost(tx, b.id)
        tv_after = cents(cash_after + open_c + wd_after)
        hwm_now = float(tx.get(eng.k(b.id, "hwm"), hwm))
        if tv_after > hwm_now:
            tx.set(eng.k(b.id, "hwm"), max(hwm_now, tv_after))  # HWM ratchets to month-end total value
    eng.db.x(
        "INSERT INTO withdrawals(book,ts,month,total_value,hwm_before,new_profit,amount,capped,cash_after,note)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (b.id, now, month, tv, hwm, new_profit, amount, capped, eng.cash(b.id), note),
    )
    msg = (
        f":moneybag: {b.tag} PAPER month-end withdrawal for {month}: ${amount:.2f} "
        f"(new profit above HWM ${new_profit:.2f}; {note}). Withdrawn to date ${eng.withdrawn(b.id):.2f}, "
        f"equity ${eng.equity(b.id):.2f}"
    )
    log.info(msg)
    slack.post(msg, eng.dry_slack)
