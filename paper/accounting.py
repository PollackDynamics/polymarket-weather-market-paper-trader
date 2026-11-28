"""Book accounting, banker's rounding, side labels, and month-end withdrawals.

See HANDOFF sections 3 (allocations/equity), 10 (withdrawals), and 11 (state keys).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import logging
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING

from . import slack
from .util import et

if TYPE_CHECKING:
    from .config import BookCfg, Config, Sleeve
    from .db import DB
    from .engine import Engine

log = logging.getLogger("paper.engine")

MIN_WITHDRAWAL_USD = 0.01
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


def update_peak(eng: Engine, book: str) -> tuple[float, float]:
    """Update peak total value in state and return ``(peak_total, drawdown_fraction)``."""
    tv = eng.total_value(book)
    peak = max(float(eng.sget(book, "peak_total", tv)), tv)
    eng.sset(book, "peak_total", peak)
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
    if amount >= MIN_WITHDRAWAL_USD:
        eng.db.set_many({
            eng.k(b.id, "cash"): round(cur_cash - amount, 6),
            eng.k(b.id, "withdrawn"): round(eng.withdrawn(b.id) + amount, 6),
        })
    else:
        amount = 0.0
    tv_after = cents(eng.equity(b.id) + eng.withdrawn(b.id))
    if tv_after > hwm:
        eng.sset(b.id, "hwm", tv_after)  # HWM ratchets to month-end total value
    note = (
        "no new profit above high-water mark"
        if new_profit <= 0
        else "capped by free cash above the 10% buffer (positions not closed)"
        if capped
        else f"{share*100:g}% of new profit above HWM"
    )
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
