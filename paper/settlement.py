"""Official settlement polling, provisional CLI loss detection, and same-day halts.

See HANDOFF sections 10 (settlement/provisional/halts), 14 (Slack formats), and 23 (D2, D13).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import slack
from .rain import cli_yes
from .util import et
from .weather import bin_contains, bin_text, climate_date, parse_bin

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("paper.engine")

SETTLE_GRACE_SEC = 20
UNSETTLED_ALERT_AFTER_SEC = 48 * 3600
WIN_PAYOUT_THRESHOLD = 0.999


def halted(eng: Engine, book: str, now: float) -> str | None:
    """Return halt reason if ``book`` is halted on ``now``'s ET calendar date (HANDOFF D13)."""
    if not eng.cfg.strategy.get("halt_after_loss", True):
        return None
    d = et(now).date().isoformat()
    r = eng.db.q("SELECT reason FROM halts WHERE book=? AND et_date=? ORDER BY ts LIMIT 1", (book, d))
    return r[0]["reason"] if r else None


def halt(eng: Engine, book: str, now: float, trade_id: int, reason: str) -> None:
    """Record a same-day halt (keyed by detection ET date, D13) and post the halt Slack alert once per trade."""
    d = et(now).date().isoformat()
    if eng.db.q("SELECT 1 FROM halts WHERE book=? AND et_date=? AND trade_id=?", (book, d, trade_id)):
        return
    eng.db.x(
        "INSERT INTO halts(book,et_date,ts,trade_id,reason) VALUES(?,?,?,?,?)",
        (book, d, now, trade_id, reason),
    )
    msg = (
        f":octagonal_sign: [Book {book}] PAPER loss on trade #{trade_id} ({reason}). "
        f"No new entries for the rest of {et(now).strftime('%a %b %d')} ET; normal size resumes tomorrow."
    )
    log.warning(msg)
    slack.post(msg, eng.dry_slack)


def check_provisional(eng: Engine, t, now: float) -> None:
    """Early loss detection via final NWS CLI before official Polymarket settlement posts (HANDOFF D2).

    Never modifies cash; only stamps ``trades.provisional`` once and triggers a halt on LOSS.
    """
    if t["provisional"]:
        return
    s = eng.cfg.sleeve(t["sleeve"])
    lost, why = None, ""
    if s is not None and s.is_rain:
        day = climate_date(t["event_slug"] or "")
        rec = eng.rain_cli.final(s.station, s.nws_location, day, s.tz, now=now) if day else None
        if rec is not None:
            yes = cli_yes(rec["precip"])
            lost = (not yes) if t["side"] == "up" else yes
            why = f"official {s.station} CLI precip {rec['precip']} in ({rec['product']})"
    elif s is not None and s.is_weather:
        day = climate_date(t["event_slug"] or "")
        rec = eng.cli.official(s.station, s.nws_location, day, s.tz, now=now) if day else None
        if rec is not None:
            inside = bin_contains(*parse_bin(t["title"] or ""), rec["high"])
            # We hold No: we lose if the official high is inside our bin.
            lost = inside if t["side"] == "down" else not inside
            why = f"official {s.station} high now {rec['high']}F ({rec['product']})"
    if lost is None:
        return
    eng.db.x("UPDATE trades SET provisional=? WHERE id=?", ("LOSS" if lost else "WIN", t["id"]))
    log.info("trade #%s provisional %s: %s", t["id"], "LOSS" if lost else "WIN", why)
    if lost and eng.cfg.strategy.get("halt_after_loss", True):
        eng.halt(t["book"], now, t["id"], f"provisional, {why}")


def settle(eng: Engine, now: float) -> None:
    """Poll Polymarket US official settlement for expired open trades (HANDOFF section 10, D2)."""
    poll = float(eng.api["settlement_poll_sec"])
    for t in eng.db.open_trades():
        if now < t["window_end"] + SETTLE_GRACE_SEC:
            continue
        if now - eng.settle_polled.get(t["id"], 0) < poll:
            continue
        eng.settle_polled[t["id"]] = now
        s = eng.rest.settlement(t["slug"])
        if s is None:
            try:
                eng._provisional(t, now)
            except Exception as exc:  # noqa: BLE001
                log.warning("provisional check failed for #%s: %s", t["id"], type(exc).__name__)
            if now - t["window_end"] > UNSETTLED_ALERT_AFTER_SEC and t["id"] not in eng.settle_alerted:
                eng.settle_alerted.add(t["id"])
                eng.alert(
                    "settle",
                    f":warning: Paper trade #{t['id']} ({t['slug']}) still has no official "
                    f"settlement 48h after close. Still polling.",
                )
            continue
        payout = s if t["side"] == "up" else 1 - s
        proceeds = round(t["contracts"] * payout, 6)
        pnl = round(proceeds - t["cost"] - t["fee"], 6)
        won = 1 if payout >= WIN_PAYOUT_THRESHOLD else 0
        eng.db.x(
            "UPDATE trades SET status='SETTLED', settle_ts=?, settlement=?, payout=?, proceeds=?, pnl=? "
            "WHERE id=?",
            (now, s, payout, proceeds, pnl, t["id"]),
        )
        bid = t["book"]
        eng.db.x(
            "INSERT INTO settlements(book,trade_id,slug,ts,settlement_long,payout_per_contract,proceeds,pnl,won)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (bid, t["id"], t["slug"], now, s, payout, proceeds, pnl, won),
        )
        with eng.db.state_txn() as tx:
            cash_now = float(tx.get(eng.k(bid, "cash")))
            tx.set(eng.k(bid, "cash"), round(cash_now + proceeds, 6))
        eng.update_peak(bid)
        sl = eng.cfg.sleeve(t["sleeve"])
        bc = eng.cfg.book(bid)
        what = (
            f"{t['side_label']} on {bin_text(parse_bin(t['title'] or ''))}"
            if sl is not None and sl.is_weather
            else t["side_label"]
        )
        icon = ":white_check_mark:" if won else ":x:"
        msg = (
            f"{icon} {bc.tag if bc else '[Book ' + str(bid) + ']'} PAPER {'WIN' if won else 'LOSS'} #{t['id']} "
            f"{sl.label if sl else t['sleeve']}: {what} {t['contracts']} @ {t['vwap']*100:.1f}¢ -> paid "
            f"${payout:.2f}/contract, P&L ${pnl:+.2f}. Book equity ${eng.equity(bid):.2f}, total "
            f"${eng.total_value(bid):.2f}"
        )
        log.info(msg)
        if eng.rep.get("post_settlements", True):
            slack.post(msg, eng.dry_slack)
        if not won and eng.cfg.strategy.get("halt_after_loss", True):
            eng.halt(bid, now, t["id"], "official settlement")
