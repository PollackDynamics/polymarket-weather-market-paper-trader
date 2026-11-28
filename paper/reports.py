"""Daily / weekly summaries (Slack text + weekly markdown/CSV in reports\\)."""
from __future__ import annotations

import csv
import statistics
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import accounting, config as _config
from .util import et, fmt_et

if TYPE_CHECKING:
    from .config import BookCfg
    from .engine import Engine

_DEFAULT_REPORT_DIR = _config.REPORT_DIR
REPORT_DIR = _DEFAULT_REPORT_DIR


def _money(x: float) -> str:
    return f"-${abs(x):.2f}" if x < 0 else f"${x:.2f}"


def _pct(x: float) -> str:
    return f"{round(x * 100, 2):g}%"


def _sleeve_pnl(eng: Engine, book: BookCfg, since: float | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sleeve in eng.cfg.sleeves:
        alloc = book.alloc.get(sleeve.name, 0.0)
        if alloc <= 0:
            continue
        if not eng.cfg.sleeve_enabled(sleeve):
            continue  # hide switched-off sleeves (e.g. rain_enabled = false)
        args: list[Any] = [book.id, sleeve.name]
        cond = ""
        if since is not None:
            cond = " AND t.settle_ts >= ?"
            args.append(since)
        row = eng.db.q(
            "SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN t.payout >= 0.999 THEN 1 ELSE 0 END),0) w, "
            "COALESCE(SUM(t.pnl),0) pnl FROM trades t "
            f"WHERE t.status='SETTLED' AND t.book=? AND t.sleeve=?{cond}",
            args,
        )[0]
        out[sleeve.name] = {
            "label": sleeve.label,
            "alloc": alloc,
            "n": row["n"],
            "w": row["w"],
            "l": row["n"] - row["w"],
            "pnl": row["pnl"],
            "enabled": eng.cfg.sleeve_enabled(sleeve),
        }
    return out


def _state(eng: Engine, book: BookCfg, now: float) -> dict[str, Any]:
    peak, dd = eng.update_peak(book.id)
    start = float(eng.sget(book.id, "start_equity", book.start_equity))
    contrib = accounting.contributed(eng.db, book.id, start)
    cf = accounting.cash_flow_summary(eng.db, book.id)
    return {
        "eq": eng.equity(book.id),
        "cash": eng.cash(book.id),
        "tv": eng.total_value(book.id),
        "wd": eng.withdrawn(book.id),
        "peak": peak,
        "dd": dd,
        "start": start,
        "contributed": contrib,
        "deposits": cf["deposits_total"],
        "manual_withdrawals": cf["manual_withdrawals_total"],
        "manual_profit": cf["manual_profit_total"],
        "manual_capital": cf["manual_capital_total"],
        "auto_withdrawals": cf["auto_withdrawals_total"],
        "net_deposits": cf["net_deposits"],
        "n_flows": cf["n_flows"],
        "start_ts": float(eng.sget(book.id, "start_ts", now)),
    }


def _return_pct(st: dict[str, Any]) -> float:
    contrib = st["contributed"]
    return (st["tv"] / contrib - 1) * 100 if contrib > 0 else 0.0


def _cash_flows_line(st: dict[str, Any]) -> str:
    return (
        f"Cash flows to date: deposits {_money(st['deposits'])}, "
        f"manual withdrawals {_money(st['manual_withdrawals'])} "
        f"(profit {_money(st['manual_profit'])}, capital {_money(st['manual_capital'])}), "
        f"contributed capital {_money(st['contributed'])}"
    )


def _open_lines(eng: Engine, book: BookCfg) -> list[str]:
    return [
        f"• #{t['id']} {t['sleeve']}: {t['side_label']}"
        f"{' ' + t['title'] if t['title'] and t['side_label'] in ('Yes', 'No') else ''}"
        f" {t['contracts']} @ {t['vwap']*100:.1f}¢ (${t['cost']:.2f}), closes {fmt_et(t['window_end'])}"
        + (f" [provisional {t['provisional']}]" if t["provisional"] else "")
        for t in eng.db.open_trades(book.id)
    ]


def _settled(eng: Engine, book_id: str, since: float | None = None) -> list[Any]:
    if since is None:
        return eng.db.q("SELECT * FROM trades WHERE status='SETTLED' AND book=? ORDER BY settle_ts", (book_id,))
    return eng.db.q(
        "SELECT * FROM trades WHERE status='SETTLED' AND book=? AND settle_ts >= ? ORDER BY settle_ts",
        (book_id, since),
    )


def _wl(rows: list[Any]) -> tuple[int, int, int, float, float | None]:
    count = len(rows)
    wins = sum(1 for t in rows if (t["payout"] or 0) >= 0.999)
    return count, wins, count - wins, sum(t["pnl"] or 0 for t in rows), (wins / count if count else None)


def _rain_line(eng: Engine) -> str:
    if eng.cfg.rain_enabled:
        return "Rain sleeves: ON (series 582 RAINCLI: LAX/SFO/PHL R1+R2, NYC/Midway R1 only; no Miami; 10% per city)"
    return "Rain sleeves: OFF (rain_enabled = false)"


def _format_book_weekly(eng: Engine, book: BookCfg, now: float, week_start: float) -> tuple[list[str], str]:
    """Build weekly markdown section lines and the corresponding Slack summary line for one book."""
    st = _state(eng, book, now)
    entered = eng.db.q("SELECT * FROM trades WHERE book=? AND entry_ts >= ? ORDER BY entry_ts", (book.id, week_start))
    all_settled = _settled(eng, book.id)
    slips = [(t["vwap"] - t["mid"]) * 100 for t in entered if t["mid"] is not None]
    sleeve_stats = _sleeve_pnl(eng, book)

    md = [
        f"## Book {book.id}: {book.name}",
        "",
        f"Split: {book.split_text(eng.cfg)}",
        "",
        f"- Running since {fmt_et(st['start_ts'])}",
        f"- Equity {_money(st['eq'])} (cash {_money(st['cash'])}), withdrawn {_money(st['wd'])}, total "
        f"{_money(st['tv'])} ({_return_pct(st):+.1f}%), drawdown {st['dd']*100:.1f}% "
        f"(peak {_money(st['peak'])})",
    ]
    if st["n_flows"] > 0:
        md.append(f"- {_cash_flows_line(st)}")
    md += [
        "",
        "| Sleeve | Alloc | Settled | W-L | Loss rate | Realized P&L |",
        "|---|---|---|---|---|---|",
    ]
    for stats in sleeve_stats.values():
        loss_rate = f"{stats['l']/stats['n']*100:.1f}%" if stats["n"] else "-"
        md.append(
            f"| {stats['label']}{'' if stats['enabled'] else ' (OFF)'} | {_pct(stats['alloc'])} | {stats['n']} | "
            f"{stats['w']}-{stats['l']} | {loss_rate} | {_money(stats['pnl'])} |"
        )
    halts = eng.db.q("SELECT * FROM halts WHERE book=? AND ts >= ? ORDER BY ts", (book.id, week_start))
    md += [
        "",
        f"- Entries this week: {len(entered)}",
        "- Slippage, fill VWAP vs mid: "
        + (f"avg {statistics.mean(slips):.2f}¢ (n={len(slips)})" if slips else "n/a"),
        f"- Same-day halts this week: {len(halts)}"
        + "".join(f"\n  - {h['et_date']}: {h['reason']}" for h in halts),
        "",
    ]
    withdrawals = eng.db.q("SELECT * FROM withdrawals WHERE book=? ORDER BY ts", (book.id,))
    if withdrawals:
        md += ["| Month | Withdrawn | New profit above HWM | Note |", "|---|---|---|---|"]
        md += [
            f"| {w['month']} | {_money(w['amount'])} | {_money(max(w['new_profit'],0))} | {w['note']} |"
            for w in withdrawals
        ]
    else:
        md.append("Withdrawals: none yet (first at the end of the current ET month).")
    flow_rows = eng.db.q(
        "SELECT * FROM cash_flows WHERE book=? AND type IN ('deposit', 'manual_withdrawal') ORDER BY ts, id",
        (book.id,),
    )
    if flow_rows:
        md += [
            "",
            "### Cash flows",
            "",
            "| Date (ET) | Type | Amount | Profit part | Capital part | Cash after | Note |",
            "|---|---|---|---|---|---|---|",
        ]
        md += [
            f"| {fmt_et(r['ts'])} | {r['type']} | {_money(r['amount'])} | "
            f"{_money(r['profit_part'])} | {_money(r['capital_part'])} | "
            f"{_money(r['cash_after'])} | {r['note'] or ''} |"
            for r in flow_rows
        ]
    md += ["", "Open positions:"] + (_open_lines(eng, book) or ["None"]) + [""]

    n7, w7, l7, p7, _ = _wl(_settled(eng, book.id, week_start))
    _, wa, la, _, wra = _wl(all_settled)
    slack_line = (
        f"*Book {book.id}*: week {n7} settled {w7}W-{l7}L {_money(p7)} · since start {wa}W-{la}L"
        + (f" ({wra*100:.1f}% win)" if wra is not None else "")
        + f" · equity {_money(st['eq'])} · total {_money(st['tv'])} ({_return_pct(st):+.1f}%)"
        f" · drawdown {st['dd']*100:.1f}%\n"
        + (f"   {_cash_flows_line(st)}\n" if st["n_flows"] > 0 else "")
        + "   sleeves W-L: "
        + ", ".join(f"{k} {v['w']}-{v['l']}" for k, v in sleeve_stats.items())
    )
    return md, slack_line


def _write_trades_csv(eng: Engine, csv_path: Path) -> None:
    """Export all trades ordered by ``(book, entry_ts)`` with ET entry/settle timestamps."""
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        rows = eng.db.q("SELECT * FROM trades ORDER BY book, entry_ts")
        writer = csv.writer(fh)
        cols = rows[0].keys() if rows else ["book", "id"]
        writer.writerow(list(cols) + ["entry_time_et", "settle_time_et"])
        for row in rows:
            writer.writerow(list(row) + [fmt_et(row["entry_ts"]), fmt_et(row["settle_ts"]) if row["settle_ts"] else ""])


def daily_summary(eng: Engine, now: float | None = None) -> str:
    """Build the daily Slack summary text across all configured books."""
    now = now or time.time()
    day_start = et(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    lines = [f"*Polymarket US paper bot: daily summary {et(now).strftime('%a %b %d')}* (PAPER ONLY)"]
    for book in eng.cfg.books:
        st = _state(eng, book, now)
        entries = eng.db.q("SELECT COUNT(*) n FROM trades WHERE book=? AND entry_ts >= ?", (book.id, day_start))[0]["n"]
        n, w, l, pnl, _ = _wl(_settled(eng, book.id, day_start))
        halt = eng.halted(book.id, now)
        lines += [
            f"*Book {book.id}: {book.name}* ({book.split_text(eng.cfg)})",
            f"Today: {entries} entered, {n} settled ({w}W / {l}L), realized {_money(pnl)}"
            + (f" · HALTED today ({halt})" if halt else ""),
            f"Equity {_money(st['eq'])} (cash {_money(st['cash'])}) · withdrawn {_money(st['wd'])} · "
            f"total {_money(st['tv'])} ({_return_pct(st):+.1f}%) · drawdown {st['dd']*100:.1f}%",
        ]
        if st["n_flows"] > 0:
            lines.append(_cash_flows_line(st))
        today, total = _sleeve_pnl(eng, book, day_start), _sleeve_pnl(eng, book)
        lines.append(
            "Sleeves (today / since start, W-L): "
            + "; ".join(
                f"{name} {_money(today[name]['pnl'])} / {_money(v['pnl'])} ({v['w']}-{v['l']})"
                + ("" if v["enabled"] else " OFF")
                for name, v in total.items()
            )
        )
        opens = _open_lines(eng, book)
        lines.append("Open: " + ("none" if not opens else ""))
        lines += opens
    lines.append(_rain_line(eng))
    if not eng.stream.enabled:
        lines.append("_Websocket off (no API key); prices via REST polling._")
    return "\n".join(lines)


def weekly_report(eng: Engine, now: float | None = None) -> tuple[str, Path]:
    """Write ``weekly_<date>.md`` and ``trades_<date>.csv`` and return ``(slack_text, md_path)``."""
    now = now or time.time()
    week_start = now - 7 * 86400
    bt = eng.cfg.raw.get("backtest", {})
    stamp = et(now).strftime("%Y-%m-%d")
    md = [
        f"# Polymarket US paper bot: weekly report ({stamp})",
        "",
        "Strategy v3 (PAPER ONLY): SF + NYC daily-high weather (W1: No only, 10:00 LST until 1 min before "
        "LST-midnight close, 90-97c, METAR running max) and rain (series 582 RAINCLI; LAX/SFO/PHL R1+R2, "
        "NYC/Midway R1 only; no Miami). One position per sleeve per event, same-day halt after any loss, "
        "half-HWM month-end withdrawals.",
        "",
        _rain_line(eng),
        "",
    ]
    slack_books: list[str] = []
    for book in eng.cfg.books:
        book_md, book_slack = _format_book_weekly(eng, book, now, week_start)
        md += book_md
        slack_books.append(book_slack)
    if bt.get("backtest_note"):
        md += ["## Backtest context", "", bt["backtest_note"], ""]
    report_dir = REPORT_DIR if REPORT_DIR != _DEFAULT_REPORT_DIR else _config.REPORT_DIR
    path = report_dir / f"weekly_{stamp}.md"
    path.write_text("\n".join(md) + "\n", encoding="utf-8")
    _write_trades_csv(eng, report_dir / f"trades_{stamp}.csv")
    text = "\n".join(
        [f"*Polymarket US paper bot: weekly summary {et(now).strftime('%a %b %d')}*"]
        + slack_books
        + [_rain_line(eng), bt.get("backtest_note", "")]
    )
    return text, path
