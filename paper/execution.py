"""Position sizing, cash floor, open-risk cap, order-book fill simulation, and trade persistence.

See HANDOFF sections 3 (allocations/floor/cap), 4 (fees/D6), 9 (book walking & fills), and 14 (BUY Slack message).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING

from . import slack
from .accounting import cents, side_label
from .config import BookCfg, Sleeve
from .pricing import Book, taker_fee, walk
from .util import et, fmt_et
from .weather import bin_text, parse_bin

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("paper.engine")

PRICE_EPS = 1e-9


def try_enter(
    eng: Engine,
    b: BookCfg,
    s: Sleeve,
    alloc: float,
    m: dict,
    side: str,
    bk: Book,
    now: float,
    info: dict | None,
) -> bool:
    """Size and record a simulated taker fill against displayed book depth (PAPER ONLY)."""
    lo, hi = s.min_price, s.max_price
    asks, bids = bk.side(side)
    best_ask = asks[0][0]
    best_bid = bids[0][0] if bids else None
    eq, cur_cash = eng.equity(b.id), eng.cash(b.id)
    avail = cents(cur_cash - b.cash_buffer_pct * eq)
    stake = alloc * eq
    cap = eng.cfg.strategy.get("open_risk_cap_pct")
    note = ""
    if cap:
        # Rain positions count until settled (the backtest held them to next-day ~2 PM ET resolution).
        live_cost = sum(
            t["cost"]
            for t in eng.db.open_trades(b.id)
            if t["window_end"] > now or eng.is_rain(t["sleeve"])
        )
        room = float(cap) * eq - live_cost
        if room < stake:
            stake, note = max(0.0, room), f" (open-risk cap {float(cap)*100:g}%)"
    budget = min(stake, avail)
    if budget < best_ask:
        eng._signal(
            b.id,
            s.name,
            m["slug"],
            side,
            best_ask,
            best_bid,
            None,
            0,
            "SKIP",
            f"insufficient free cash: budget ${budget:.2f}{note}",
            bk.source,
        )
        return False
    desired = int(math.floor(stake / best_ask + PRICE_EPS))
    filled, vwap, levels = walk(asks, int(math.floor(budget / best_ask + PRICE_EPS)), hi)
    fday = et(now).date()
    theta = eng.fee_theta(m)
    while filled >= 1:
        gross, net = taker_fee(levels, eng.cfg["fees"], fday, theta)
        if cents(filled * vwap) + net <= avail + PRICE_EPS and filled * vwap + net <= budget + PRICE_EPS:
            break
        filled, vwap, levels = walk(asks, filled - 1, hi)
    if filled < 1 or vwap is None:
        eng._signal(
            b.id,
            s.name,
            m["slug"],
            side,
            best_ask,
            best_bid,
            None,
            0,
            "SKIP",
            "no executable depth within price limit",
            bk.source,
        )
        return False
    if not (lo - PRICE_EPS <= vwap <= hi + PRICE_EPS):
        eng._signal(
            b.id,
            s.name,
            m["slug"],
            side,
            best_ask,
            best_bid,
            vwap,
            filled,
            "SKIP",
            f"VWAP {vwap:.4f} outside range",
            bk.source,
        )
        return False
    gross, net = taker_fee(levels, eng.cfg["fees"], fday, theta)
    cost = round(filled * vwap, 6)
    mid = (best_ask + best_bid) / 2 if best_bid is not None else None
    spread = (best_ask - best_bid) if best_bid is not None else None
    partial = "" if filled >= desired else f" (partial: wanted {desired}, got {filled} <= {hi*100:.0f}c)"
    label = side_label(s, side)
    if s.is_weather:
        what = f"{label} on {bin_text(parse_bin(m.get('title') or ''))}"
    elif s.is_rain:
        rule = (info.get("rule") or "") if info else ""
        title = m.get("title") or ""
        what = " ".join(part for part in (label, f"({rule})" if rule else "", title) if part)
    else:
        what = label
    mins = (m["window_end"] - now) / 60
    info = info or {}
    cli_txt = f"; {info['note']}" if info.get("note") else ""
    if eng.dry_run:
        log.info(
            "DRY RUN would buy %s %s %d @ %.3f ($%.2f + $%.2f fee)%s",
            s.name,
            what,
            filled,
            vwap,
            cost,
            net,
            cli_txt,
        )
        return True
    tid = eng.db.insert_trade(
        """INSERT INTO trades(book,sleeve,slug,event_slug,question,title,side,side_label,entry_ts,window_end,contracts,
           vwap,best_ask,best_bid,mid,spread,cost,fee,fee_gross,fee_coef,levels,stake,equity_at_entry,book_source,
           p_model,model_note,gates,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN')""",
        (
            b.id,
            s.name,
            m["slug"],
            m["event_slug"],
            m.get("question"),
            m.get("title"),
            side,
            label,
            now,
            m["window_end"],
            filled,
            vwap,
            best_ask,
            best_bid,
            mid,
            spread,
            cost,
            net,
            gross,
            theta,
            json.dumps(levels),
            stake,
            eq,
            bk.source,
            info.get("p"),
            info.get("note"),
            json.dumps(info.get("gates"), default=str) if info.get("gates") else None,
        ),
    )
    with eng.db.state_txn() as tx:
        cash_now = float(tx.get(eng.k(b.id, "cash")))
        tx.set(eng.k(b.id, "cash"), round(cash_now - cost - net, 6))
    eng._signal(
        b.id,
        s.name,
        m["slug"],
        side,
        best_ask,
        best_bid,
        vwap,
        filled,
        "ENTER",
        "taker" + partial + note,
        bk.source,
    )
    msg = (
        f":large_green_circle: {b.tag} PAPER BUY #{tid} {s.label} ({m['event_slug']}): {what} {filled} @ "
        f"{vwap*100:.1f}¢ (${cost:.2f} + ${net:.2f} fee, θ {theta:g}){cli_txt}, {mins:.0f} min to close "
        f"{fmt_et(m['window_end'])}{partial}{note}"
    )
    log.info(msg)
    if eng.rep.get("post_entries", True):
        slack.post(msg, eng.dry_slack)
    return True
