"""Polymarket US PAPER trading bot (strategy v3: SF/NYC daily-high weather + rain) - entry point.

  pythonw run_paper.py                 # normal background run (what Task Scheduler starts)
  python  run_paper.py --minutes 5     # foreground test run with console output
  python  run_paper.py --discover      # DRY RUN: list current markets per sleeve, METAR/W1 model, live prices and
                                       #   whether each would qualify now (uses a throwaway DB, records nothing)
  python  run_paper.py --discover --any-time   # same, but evaluates events even outside their entry window
  python  run_paper.py --status        # heartbeat, equity, open positions
  python  run_paper.py --report daily|weekly [--post]
  python  run_paper.py --deposit 500 [--note TEXT] [--book ID] [--yes]
  python  run_paper.py --withdraw 100 [--note TEXT] [--book ID] [--yes]
  python  run_paper.py --withdraw-to 50 [--note TEXT] [--book ID] [--yes]

PAPER ONLY: this program never calls an order create/modify/cancel endpoint (there is no order code).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

from paper.config import HEARTBEAT_PATH, STOP_FLAG, load_config, load_env
from paper.transition_guard import EXIT_OLD_BOT_RUNNING, TransitionGuard
from paper.util import InstanceLock, fmt_et, setup_logging


def build(console: bool, dry_slack: bool = False, use_ws: bool | None = None, dry_run: bool = False):
    from paper.db import DB
    from paper.engine import Engine
    from paper.rest import RestClient
    from paper.ws import MarketStream

    cfg = load_config()
    api = cfg["api"]
    rest = RestClient(api["gateway"], float(api["max_requests_per_sec"]))
    stream = MarketStream(api["ws_url"], enabled=api.get("use_websocket", True) if use_ws is None else use_ws)
    db = DB(Path(tempfile.mkdtemp()) / "dryrun.db") if dry_run else DB()
    return Engine(cfg, db, rest, stream, dry_slack=dry_slack, dry_run=dry_run)


def cmd_discover(any_time: bool) -> int:
    eng = build(console=True, use_ws=False, dry_run=True)
    n = eng.discover()
    now = time.time()
    cfg = eng.cfg
    print(f"Polymarket US discovery: {n} open market rows at {fmt_et(now)} (DRY RUN, nothing recorded)")
    print(f"Rain sleeves: {'ON' if cfg.rain_enabled else 'OFF'} (config.toml [strategy] rain_enabled; no Miami)")
    for b in cfg.books:
        print(f"Book {b.id} '{b.name}': {b.split_text(cfg)}")
    if eng.rejected:
        print(f"Refused {len(eng.rejected)} market(s) by the compliance guard:")
        for r in eng.rejected[:20]:
            print("   ", r)
    for s in cfg.sleeves:
        on = s in cfg.active_sleeves()
        rule = (f"W1: No if p(Yes)<={s.p_max*100:g}%, {s.entry_start_lst_hour:g}:00 LST to close-{s.close_buffer_sec}s"
                if s.is_weather else
                f"rain {'/'.join(s.params.get('rules', [])).upper()} {s.station} (R2 from {s.params.get('r2_start_lst_hour', 12)}:00 LST),"
                f" to close-{s.close_buffer_sec}s")
        print(f"\n[{s.name}] {s.label} | series {s.series_ids} | {rule} | "
              f"{s.min_price*100:.0f}-{s.max_price*100:.0f}c | sides {s.sides} | {'ENABLED' if on else 'DISABLED'}")
        if not on:
            continue
        evs = eng.events_in_window(s, now, ignore_window=True)
        if not evs:
            print("    no open events listed")
            continue
        for i, (ev, mkts) in enumerate(evs.items()):
            m0 = min(mkts, key=lambda m: m["window_end"])
            wo, wc = eng.entry_bounds(s, m0)
            state = "IN ENTRY WINDOW NOW" if wo <= now < wc else (f"entry window {fmt_et(wo)} - {fmt_et(wc)}"
                                                                  if now < wo else "entry window over")
            print(f"  event {ev}: {len(mkts)} market(s), trading closes {fmt_et(m0['window_end'])} | {state}")
            if not (any_time or i == 0 or wo <= now < wc):
                continue
            res = eng.evaluate_event(s, ev, mkts, now)
            w = res.get("w1")
            if s.is_weather:
                print("    METAR: " + (f"running max {w['M']}F, latest {w['T']:.0f}F ({w['n']} obs, newest "
                                       f"{fmt_et(w['last_ts'])}, {w['source']}), LST hour {w['hr']:.2f}" if w
                                       else "no usable obs"))
            if s.is_rain and res.get("rain"):
                g = res["rain"]
                print(f"    rain gates: " + ", ".join(f"{k}={v}" for k, v in g.items() if k not in ("trigger_ob",)))
            for r in sorted(res["rows"], key=lambda r: r["market"].get("title") or ""):
                m = r["market"]
                px = " ".join(f"{k}_ask={r[k]*100:.0f}c" for k in ("up", "down") if r.get(k) is not None)
                tag = ""
                if s.is_weather and "p" in r:
                    tag = f"p(Yes)={r['p']*100:.2f}%" + (" <=1% -> No candidate" if r["ruled_out"] else "")
                    if r.get("ev") is not None:
                        tag += f" EV={r['ev']*100:.2f}c"
                print(f"      {m['slug']} [{m.get('title')}] {px} {tag} {r.get('note', '')}".rstrip())
            verdict = res["status"]
            if res["options"]:
                ask, side, m, _ = res["options"][0]
                verdict = f"SIGNAL: {side} @ {ask*100:.0f}c on {m['slug']}"
                if not (wo <= now < wc):
                    verdict += " (would only act inside the entry window)"
            elif res["detail"]:
                verdict += f": {res['detail']}"
            print(f"    => {verdict}")
    return 0


def _money(x: float) -> str:
    return f"-${abs(x):.2f}" if x < 0 else f"${x:.2f}"


def _print_flow_balances(res: dict) -> None:
    contrib = res["contributed"]
    ret_pct = ((res["total_value"] / contrib) - 1.0) * 100.0 if contrib > 0 else 0.0
    print(f"  Cash:                  {_money(res['cash'])}")
    print(f"  Equity:                {_money(res['equity'])}")
    print(f"  Withdrawn:             {_money(res['withdrawn'])}")
    print(f"  Total value:           {_money(res['total_value'])}")
    print(f"  Deposits to date:      {_money(res['total_deposits'])}")
    print(f"  Net deposits:          {_money(res['net_deposits'])}")
    print(f"  Contributed capital:   {_money(contrib)}")
    print(f"  Return on contributed: {ret_pct:+.2f}%")
    print(f"  High-water mark:       {_money(res['hwm'])}")
    print(f"  Peak total value:      {_money(res['peak_total'])}")


def cmd_status(db_path: Path | None = None) -> int:
    from paper import accounting
    from paper.db import DB

    db = DB(db_path)
    try:
        if HEARTBEAT_PATH.exists():
            hb = json.loads(HEARTBEAT_PATH.read_text())
            age = time.time() - hb["ts"]
            print(f"Heartbeat: {age:.0f}s ago (pid {hb['pid']}) -> {'RUNNING' if age < 180 else 'STALE / NOT RUNNING'}")
            print(f"  ws {'up' if hb['ws_connected'] else 'down/idle'}"
                  f" | markets {hb['markets_tracked']} | REST requests {hb.get('rest_requests')}")
            print(f"  Rain sleeves {'ON' if hb.get('rain_enabled') else 'OFF'} (series 582 RAINCLI; LAX/SFO/PHL R1+R2, NYC/MDW R1; no Miami)")
            for name, rv in (hb.get("rain") or {}).items():
                print(f"  RAIN {rv.get('station')} [{'/'.join(rv.get('rules') or []).upper()}] {rv.get('lst_day')} LST hr {rv.get('lst_hr')}:"
                      f" in-day {rv.get('in_day_precip_in', 0):.2f} in, {'WET' if rv.get('wet_today') else 'dry'} today,"
                      f" METAR {rv.get('metar_age_min')} min old -> {rv.get('status')} {rv.get('detail') or ''}".rstrip())
            for st, mv in (hb.get("metar") or {}).items():
                print(f"  METAR {st} ({mv.get('lst_day')} LST): running max {mv.get('running_max_f')}F, latest {mv.get('last_f')}F,"
                      f" {mv.get('n_obs')} obs, newest {mv.get('last_obs_utc')} via {mv.get('source')}")
            for bid, v in (hb.get("books") or {}).items():
                print(f"  Book {bid} ({v['name']}): equity ${v['equity']:.2f}  cash ${v['cash']:.2f}  "
                      f"withdrawn ${v['withdrawn']:.2f}  total ${v['total_value']:.2f}  open {v['open_positions']}"
                      f"{'  HALTED: ' + v['halted'] if v.get('halted') else ''}  [{v['split']}]")
                cf = accounting.cash_flow_summary(db, bid)
                if cf["n_flows"] > 0:
                    contrib = cf["contributed"]
                    has_cash = db.get(accounting.book_key(bid, "cash")) is not None
                    tv_db = accounting.total_value(db, bid) if has_cash else float(v["total_value"])
                    ret_pct = ((tv_db / contrib) - 1.0) * 100.0 if contrib > 0 else 0.0
                    print(
                        f"    Cash flows: deposits {_money(cf['deposits_total'])}, "
                        f"manual withdrawals {_money(cf['manual_withdrawals_total'])} "
                        f"(profit {_money(cf['manual_profit_total'])}, capital {_money(cf['manual_capital_total'])}), "
                        f"net deposits {_money(cf['net_deposits'])}, "
                        f"contributed capital {_money(contrib)}, "
                        f"return on contributed {ret_pct:+.2f}%"
                    )
        else:
            print("No heartbeat yet.")
        print("STOP flag present (bot will not run)" if STOP_FLAG.exists() else "STOP flag: not set")
        for t in db.open_trades():
            print(f"  OPEN #{t['id']} {t['sleeve']} {t['side_label']} {t['title'] or ''} {t['contracts']} @ {t['vwap']:.3f} "
                  f"closes {fmt_et(t['window_end'])}")
        for t in db.q("SELECT * FROM trades WHERE status='SETTLED' ORDER BY settle_ts DESC LIMIT 6"):
            print(f"  DONE #{t['id']} {t['sleeve']} {t['side_label']} {t['title'] or ''} {t['contracts']} @ {t['vwap']:.3f} "
                  f"pnl ${t['pnl']:+.2f}")
        return 0
    finally:
        db.conn.close()


def cmd_deposit(
    amount_str: str,
    book: str | None = None,
    note: str = "",
    yes: bool = False,
    db_path: Path | None = None,
) -> int:
    from paper import accounting
    from paper.db import DB

    try:
        amt = accounting.parse_cash_flow_amount(amount_str, label="deposit amount")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cfg = load_config()
    book_id = book if book is not None else cfg.books[0].id
    book_cfg = cfg.book(book_id)
    if book_cfg is None:
        known = ", ".join(b.id for b in cfg.books)
        print(f"Error: unknown book {book_id!r} (configured: {known})", file=sys.stderr)
        return 2

    db = DB(db_path)
    try:
        if db.get(accounting.book_key(book_id, "cash")) is None:
            print(f"Error: book {book_id!r} is not initialised in {db.path}", file=sys.stderr)
            return 2

        if not yes:
            cur_cash = accounting.cash(db, book_id)
            cur_eq = accounting.equity(db, book_id)
            cur_wd = accounting.withdrawn(db, book_id)
            cur_tv = accounting.total_value(db, book_id)
            cur_dep = accounting.total_deposits(db, book_id)
            cur_contrib = accounting.contributed(db, book_id, book_cfg.start_equity)
            cur_hwm = float(db.get(accounting.book_key(book_id, "hwm"), cur_tv))
            cur_peak = float(db.get(accounting.book_key(book_id, "peak_total"), cur_tv))
            print(
                f"Deposit {_money(amt)} into Book {book_id} ({book_cfg.name})"
                + (f" [note: {note}]" if note else "")
            )
            print(
                f"  Before: cash {_money(cur_cash)}  equity {_money(cur_eq)}  withdrawn {_money(cur_wd)}  "
                f"total {_money(cur_tv)}  deposits {_money(cur_dep)}  contributed {_money(cur_contrib)}  "
                f"hwm {_money(cur_hwm)}  peak {_money(cur_peak)}"
            )
            print(
                f"  After:  cash {_money(cur_cash + amt)}  equity {_money(cur_eq + amt)}  "
                f"withdrawn {_money(cur_wd)}  total {_money(cur_tv + amt)}  "
                f"deposits {_money(cur_dep + amt)}  contributed {_money(cur_contrib + amt)}  "
                f"hwm {_money(cur_hwm + amt)}  peak {_money(cur_peak + amt)}"
            )
            try:
                answer = input("Type 'yes' to confirm: ")
            except EOFError:
                answer = ""
            if answer.strip() != "yes":
                print("Deposit aborted (no changes written).")
                return 1

        try:
            res = accounting.deposit(
                db,
                cfg,
                book_id,
                Decimal(amount_str.strip()),
                note=note,
                now=time.time(),
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        print(f"Recorded deposit #{res['id']} of {_money(res['amount'])} for Book {book_id} ({book_cfg.name})")
        _print_flow_balances(res)
        return 0
    finally:
        db.conn.close()


def cmd_withdraw(
    amount_str: str | None = None,
    target_balance_str: str | None = None,
    book: str | None = None,
    note: str = "",
    yes: bool = False,
    db_path: Path | None = None,
) -> int:
    from paper import accounting
    from paper.db import DB

    if (amount_str is None) == (target_balance_str is None):
        print("Error: specify exactly one of --withdraw or --withdraw-to", file=sys.stderr)
        return 2

    try:
        if target_balance_str is not None:
            accounting.parse_cash_flow_amount(target_balance_str, label="target balance")
        else:
            assert amount_str is not None
            accounting.parse_cash_flow_amount(amount_str, label="withdrawal amount")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cfg = load_config()
    book_id = book if book is not None else cfg.books[0].id
    book_cfg = cfg.book(book_id)
    if book_cfg is None:
        known = ", ".join(b.id for b in cfg.books)
        print(f"Error: unknown book {book_id!r} (configured: {known})", file=sys.stderr)
        return 2

    db = DB(db_path)
    try:
        if db.get(accounting.book_key(book_id, "cash")) is None:
            print(f"Error: book {book_id!r} is not initialised in {db.path}", file=sys.stderr)
            return 2

        try:
            if target_balance_str is not None:
                plan = accounting.preview_withdraw_to(db, book_cfg, Decimal(target_balance_str.strip()))
            else:
                assert amount_str is not None
                plan = accounting.preview_manual_withdrawal(db, book_cfg, Decimal(amount_str.strip()))
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        if not yes:
            before = plan["before"]
            after = plan["after"]
            print(
                f"Manual withdrawal of {_money(plan['amount'])} from Book {book_id} ({book_cfg.name})"
                + (f" [note: {note}]" if note else "")
            )
            print(
                f"  Split:  profit {_money(plan['profit_part'])}, capital {_money(plan['capital_part'])}"
            )
            print(
                f"  Before: cash {_money(before['cash'])}  equity {_money(before['equity'])}  "
                f"withdrawn {_money(before['withdrawn'])}  total {_money(before['total_value'])}  "
                f"contributed {_money(before['contributed'])}  hwm {_money(before['hwm'])}  "
                f"peak {_money(before['peak_total'])}"
            )
            print(
                f"  After:  cash {_money(after['cash'])}  equity {_money(after['equity'])}  "
                f"withdrawn {_money(after['withdrawn'])}  total {_money(after['total_value'])}  "
                f"contributed {_money(after['contributed'])}  hwm {_money(after['hwm'])}  "
                f"peak {_money(after['peak_total'])}"
            )
            try:
                answer = input("Type 'yes' to confirm: ")
            except EOFError:
                answer = ""
            if answer.strip() != "yes":
                print("Withdrawal aborted (no changes written).")
                return 1

        try:
            if target_balance_str is not None:
                res = accounting.withdraw_to(
                    db,
                    book_cfg,
                    Decimal(target_balance_str.strip()),
                    note=note,
                    now=time.time(),
                )
            else:
                assert amount_str is not None
                res = accounting.withdraw_manual(
                    db,
                    book_cfg,
                    Decimal(amount_str.strip()),
                    note=note,
                    now=time.time(),
                )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        print(
            f"Recorded manual withdrawal #{res['id']} of {_money(res['amount'])} "
            f"(profit {_money(res['profit_part'])}, capital {_money(res['capital_part'])}) "
            f"for Book {book_id} ({book_cfg.name})"
        )
        _print_flow_balances(res)
        return 0
    finally:
        db.conn.close()


def cmd_report(kind: str, post: bool) -> int:
    from paper import reports, slack

    eng = build(console=True, use_ws=False)
    if kind == "daily":
        text = reports.daily_summary(eng)
    else:
        text, path = reports.weekly_report(eng)
        text += f"\n(file: {path})"
    print(text)
    if post:
        print("posted" if slack.post(text) else "not posted (SLACK_WEBHOOK_URL missing or failed)")
    return 0


def cmd_run(minutes: float | None, console: bool) -> int:
    log = setup_logging(console=console)
    cfg = load_config()
    guard = TransitionGuard.from_config(cfg)
    if guard.refuse_startup():
        return EXIT_OLD_BOT_RUNNING
    lock = InstanceLock()
    if not lock.acquire():
        log.info("another bot instance is already running; exiting")
        return 0
    try:
        from paper import slack

        prev = None
        if HEARTBEAT_PATH.exists():
            try:
                prev = json.loads(HEARTBEAT_PATH.read_text()).get("ts")
            except Exception:
                prev = None
        eng = build(console=console)
        log.info("starting Polymarket US paper bot v3 (lock ok); mode=PAPER, websocket=%s",
                 "on" if eng.stream.enabled else "off (REST polling)")
        if eng.fresh and minutes is None:
            b = eng.cfg.books[0]
            slack.post(f":rocket: Paper bot v3 started with a fresh ${b.start_equity:.0f} paper book (PAPER ONLY, no real "
                       f"orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. "
                       f"Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. "
                       f"Same-day halt after a loss; half-HWM monthly withdrawals.")
        elif prev and time.time() - prev > 600 and minutes is None:
            slack.post(f":arrows_counterclockwise: Paper bot restarted after {int((time.time()-prev)/60)} min without "
                       f"a heartbeat (PC asleep/off or crash).")
        eng.stream.start()
        backoff = 5
        deadline = None if minutes is None else time.time() + minutes * 60
        while True:
            try:
                remaining = None if deadline is None else max(0, deadline - time.time())
                eng.run(max_seconds=remaining)
                break
            except KeyboardInterrupt:
                log.info("interrupted")
                break
            except Exception as exc:  # supervisor: never die silently
                eng.record_error("main", exc)
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)
        eng.stream.stop()
        return 0
    finally:
        lock.release()


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, help="foreground run for N minutes with console logging")
    ap.add_argument("--discover", action="store_true", help="dry run: discovery + evaluation, records nothing")
    ap.add_argument("--any-time", action="store_true", help="with --discover: evaluate all listed events")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--report", choices=["daily", "weekly"])
    ap.add_argument("--post", action="store_true", help="with --report: also post to Slack")
    flow_grp = ap.add_mutually_exclusive_group()
    flow_grp.add_argument(
        "--deposit",
        type=str,
        metavar="AMOUNT",
        help="record a cash deposit of AMOUNT USD (never profit)",
    )
    flow_grp.add_argument(
        "--withdraw",
        type=str,
        metavar="AMOUNT",
        help="record a manual cash withdrawal of AMOUNT USD (profit first, then capital)",
    )
    flow_grp.add_argument(
        "--withdraw-to",
        type=str,
        metavar="BALANCE",
        help="withdraw cash to bring book equity down to BALANCE USD",
    )
    ap.add_argument(
        "--note",
        type=str,
        default="",
        help="with --deposit/--withdraw/--withdraw-to: optional note for the cash flow record",
    )
    ap.add_argument(
        "--book",
        type=str,
        default=None,
        help="with --deposit/--withdraw/--withdraw-to: target book id (default: first configured)",
    )
    ap.add_argument(
        "--yes",
        action="store_true",
        help="with --deposit/--withdraw/--withdraw-to: skip the confirmation prompt",
    )
    a = ap.parse_args()
    has_flow = any((a.deposit is not None, a.withdraw is not None, a.withdraw_to is not None))
    if has_flow:
        if any((a.minutes is not None, a.discover, a.status, a.report is not None)):
            print(
                "Error: --deposit, --withdraw, and --withdraw-to cannot be combined with "
                "--minutes, --discover, --status, or --report",
                file=sys.stderr,
            )
            return 2
        setup_logging(console=False)
        if a.deposit is not None:
            return cmd_deposit(a.deposit, book=a.book, note=a.note, yes=a.yes)
        return cmd_withdraw(
            amount_str=a.withdraw,
            target_balance_str=a.withdraw_to,
            book=a.book,
            note=a.note,
            yes=a.yes,
        )
    if a.discover:
        setup_logging(console=False)
        return cmd_discover(a.any_time)
    if a.status:
        return cmd_status()
    if a.report:
        setup_logging(console=False)
        return cmd_report(a.report, a.post)
    return cmd_run(a.minutes, console=a.minutes is not None and sys.stdout is not None)


if __name__ == "__main__":
    sys.exit(main())
