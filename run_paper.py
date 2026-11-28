"""Polymarket US PAPER trading bot (strategy v3: SF/NYC daily-high weather + rain) - entry point.

  pythonw run_paper.py                 # normal background run (what Task Scheduler starts)
  python  run_paper.py --minutes 5     # foreground test run with console output
  python  run_paper.py --discover      # DRY RUN: list current markets per sleeve, METAR/W1 model, live prices and
                                       #   whether each would qualify now (uses a throwaway DB, records nothing)
  python  run_paper.py --discover --any-time   # same, but evaluates events even outside their entry window
  python  run_paper.py --status        # heartbeat, equity, open positions
  python  run_paper.py --report daily|weekly [--post]

PAPER ONLY: this program never calls an order create/modify/cancel endpoint (there is no order code).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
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


def cmd_status() -> int:
    from paper.db import DB

    db = DB()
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
    a = ap.parse_args()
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
