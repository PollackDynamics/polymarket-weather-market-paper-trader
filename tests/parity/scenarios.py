"""Deterministic golden-master parity scenario driver.

Runs identical offline scenarios against any checkout of the paper trader
(baseline be115c9 or the refactored codebase) inside an isolated subprocess.

Hard safety invariants enforced by this driver:
- Never touches C:\\legacy\\polymarket-bot or scheduled tasks.
- Unsets SLACK_WEBHOOK_URL, POLYMARKET_US_KEY_ID, POLYMARKET_US_SECRET_KEY, LIVE_TRADING.
- Blocks all real HTTP calls (requests + urllib) so any accidental network call raises.
- Uses temporary directories and copies tests/fixtures/dev_paper.db to a temp file (never mutates it).
- Disables the new [transition] guard (excluded from parity, tested separately).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest import mock

# Scrub sensitive env vars immediately before anything can read them.
for _var in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
    os.environ.pop(_var, None)


def _block_network(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(f"Network calls are strictly forbidden in parity scenarios: args={args!r}")


# ====================================================================== Fakes
class Clock:
    def __init__(self, t0: float) -> None:
        self.t = float(t0)

    def __call__(self) -> float:
        return self.t

    def set(self, t: float) -> float:
        self.t = float(t)
        return self.t

    def advance(self, dt: float) -> float:
        self.t += float(dt)
        return self.t


class FakeRest:
    def __init__(self) -> None:
        self.request_count = 0
        self.books: dict[str, Any] = {}
        self.book_seq: dict[str, list[Any]] = {}
        self.settle: dict[str, float | None] = {}
        self.mk: dict[str, Any] = {}
        self.events: dict[int, list[dict]] = {}

    def book(self, slug: str) -> Any:
        self.request_count += 1
        seq = self.book_seq.get(slug)
        if seq:
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return self.books.get(slug)

    def settlement(self, slug: str) -> float | None:
        self.request_count += 1
        return self.settle.get(slug)

    def market(self, slug: str) -> Any:
        self.request_count += 1
        return self.mk.get(slug)

    def events_for_series(self, sid: int) -> list[dict]:
        self.request_count += 1
        return list(self.events.get(sid, []))


class FakeStream:
    def __init__(self, enabled: bool = False, connected: bool = False) -> None:
        self.enabled = enabled
        self.connected = connected
        self.subscribed: set[str] = set()
        self.consecutive_failures = 0
        self.last_error = ""
        self.ws_books: dict[str, Any] = {}
        self.desired_history: list[list[str]] = []

    def fresh_book(self, slug: str) -> Any:
        return self.ws_books.get(slug)

    def set_desired(self, slugs: set[str]) -> None:
        self.desired_history.append(sorted(slugs))

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FakeMos:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], tuple[float | None, list[dict]]] = {}
        self.errors: dict[tuple[str, str], BaseException] = {}

    def latest(self, st: str, model: str) -> tuple[float | None, list[dict]]:
        if (st, model) in self.errors:
            raise self.errors[(st, model)]
        return self.data[(st, model)]


class FakeNws:
    def __init__(self) -> None:
        self.rec: dict[str, dict] = {}
        self.errors: dict[str, BaseException] = {}

    def hourly(self, st: str, lat: float, lon: float) -> dict:
        if st in self.errors:
            raise self.errors[st]
        return self.rec[st]


class FakeRainCli:
    def __init__(self) -> None:
        self.rec: dict[tuple[str, str], dict | None] = {}

    def final(self, st: str, loc: str, day: str, tz: str, now: float | None = None) -> dict | None:
        rec = self.rec.get((st, day))
        if rec is None:
            return None
        # Mirror RainCli.final issuance-time check when "issued" is provided.
        if "issued" in rec:
            from paper.weather import final_after

            now_val = time.time() if now is None else now
            if rec["issued"] < final_after(day, tz).timestamp() or rec["issued"] > now_val:
                return None
        return rec


class FakeWeatherCli:
    def __init__(self) -> None:
        self.rec: dict[tuple[str, str], dict | None] = {}

    def official(
        self,
        st: str,
        loc: str,
        day: str,
        tz: str,
        now: float | None = None,
        force: bool = False,
    ) -> dict | None:
        rec = self.rec.get((st, day))
        if rec is None:
            return None
        if "issued" in rec:
            from paper.weather import final_after

            now_val = time.time() if now is None else now
            if rec["issued"] < final_after(day, tz).timestamp() or rec["issued"] > now_val:
                return None
        return rec


class LogCapture(logging.Handler):
    def __init__(self, tmp_str: str) -> None:
        super().__init__(level=logging.INFO)
        self.tmp_str = tmp_str
        self.records: list[list[str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage().replace(self.tmp_str, "<TMP>")
        self.records.append([record.name, record.levelname, msg])


def md(slug: str, bids: list[tuple[float, float]], offers: list[tuple[float, float]], state: str = "MARKET_STATE_OPEN") -> dict:
    fmt = lambda lv: [{"px": {"value": str(p)}, "qty": str(q)} for p, q in lv]
    return {"marketSlug": slug, "bids": fmt(bids), "offers": fmt(offers), "state": state}


def iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def weather_event(
    city: str,
    day: str,
    close_ts: float,
    titles: list[str],
    fee_coef: float | None = 0.095,
    statuses: list[str] | None = None,
) -> dict:
    ev = {
        "slug": f"temp-{city}high-{day}",
        "title": f"Highest temperature in {city}",
        "startDate": iso_utc(close_ts - 86400),
        "markets": [],
    }
    for i, t in enumerate(titles):
        st = statuses[i] if statuses else "MARKET_STATUS_OPEN"
        mkt: dict[str, Any] = {
            "id": 1000 + i,
            "slug": f"tc-temp-{city}high-{day}-b{i}",
            "question": ev["title"],
            "title": t,
            "status": st,
            "endDate": iso_utc(close_ts),
            "category": "climate",
        }
        if fee_coef is not None:
            mkt["feeCoefficient"] = fee_coef
        ev["markets"].append(mkt)
    return ev


RAIN_STATIONS_MAP = {
    "KLAX": "Los Angeles",
    "KSFO": "San Francisco",
    "KPHL": "Philadelphia",
    "KNYC": "New York",
    "KMDW": "Chicago",
    "KMIA": "Miami",
}


def rain_event(day: str, prefix: str = "raincli", fee_coef: float | None = 0.11, end_date: str | None = None) -> dict:
    end_dt = end_date or (date.fromisoformat(day) + timedelta(days=2)).isoformat() + "T04:59:59Z"
    ev = {
        "slug": f"rain-daily-{day}",
        "title": f"Where will it rain on {day}?",
        "category": "climate",
        "markets": [],
    }
    for i, (st, city) in enumerate(RAIN_STATIONS_MAP.items()):
        mkt: dict[str, Any] = {
            "id": 2000 + i,
            "slug": f"{prefix}-rain-daily-{day}-{st.lower()}",
            "title": city,
            "question": ev["title"],
            "status": "MARKET_STATUS_OPEN",
            "category": "climate",
            "endDate": end_dt,
        }
        if fee_coef is not None:
            mkt["feeCoefficient"] = fee_coef
        ev["markets"].append(mkt)
    return ev


def rain_ob(ts: float, raw: str, tmpf: float | None) -> tuple[int, dict]:
    from paper.rain import parse_p

    return int(ts), {"metar": raw, "p": parse_p(raw), "tmpf": tmpf}


def dump_db(db: Any) -> dict[str, Any]:
    tables = (
        ("state", "key"),
        ("markets", "slug"),
        ("signals", "id"),
        ("trades", "id"),
        ("settlements", "id"),
        ("halts", "id"),
        ("equity_snapshots", "book, ts"),
        ("withdrawals", "id"),
        ("rain_gates", "id"),
    )
    out: dict[str, Any] = {}
    for tbl, order in tables:
        rows = db.q(f"SELECT * FROM {tbl} ORDER BY {order}")
        out[tbl] = [dict(r) for r in rows]
    return out


# ====================================================================== World
class World:
    def __init__(self, code_root: Path, dev_db: Path, t0: float = 1_795_719_600.0) -> None:
        self.code_root = code_root
        self.dev_db = dev_db
        self.clock = Clock(t0)
        self.stack = ExitStack()
        self.tmpdir_obj = tempfile.TemporaryDirectory(prefix="pm_parity_")
        self.tmp = Path(self.tmpdir_obj.name)
        self.data_dir = self.tmp / "data"
        self.log_dir = self.tmp / "logs"
        self.report_dir = self.tmp / "reports"
        for d in (self.data_dir, self.log_dir, self.report_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.hb_path = self.data_dir / "heartbeat.json"
        self.stop_flag = self.data_dir / "STOP"
        self.slack_posts: list[dict[str, Any]] = []
        self.logs = LogCapture(str(self.tmp))
        self._dbs: list[Any] = []

    def __enter__(self) -> "World":
        import check_heartbeat
        import paper.config as C
        import paper.engine as E
        import paper.reports as R
        import paper.slack as S
        import run_paper

        cfg_path = self.write_config("base.toml")
        _orig_load_config = C.load_config

        def _patched_load_config(path: Path = cfg_path):
            return _orig_load_config(path)

        self.stack.enter_context(mock.patch("time.time", side_effect=self.clock))
        self.stack.enter_context(mock.patch.object(C, "DATA_DIR", self.data_dir))
        self.stack.enter_context(mock.patch.object(C, "LOG_DIR", self.log_dir))
        self.stack.enter_context(mock.patch.object(C, "REPORT_DIR", self.report_dir))
        self.stack.enter_context(mock.patch.object(C, "HEARTBEAT_PATH", self.hb_path))
        self.stack.enter_context(mock.patch.object(C, "STOP_FLAG", self.stop_flag))
        self.stack.enter_context(mock.patch.object(C, "CONFIG_PATH", cfg_path))
        self.stack.enter_context(mock.patch.object(C, "load_config", side_effect=_patched_load_config))
        self.stack.enter_context(mock.patch.object(E, "HEARTBEAT_PATH", self.hb_path))
        self.stack.enter_context(mock.patch.object(E, "STOP_FLAG", self.stop_flag))
        self.stack.enter_context(mock.patch.object(R, "REPORT_DIR", self.report_dir))
        self.stack.enter_context(mock.patch.object(run_paper, "HEARTBEAT_PATH", self.hb_path))
        self.stack.enter_context(mock.patch.object(run_paper, "STOP_FLAG", self.stop_flag))
        if hasattr(run_paper, "load_config"):
            self.stack.enter_context(mock.patch.object(run_paper, "load_config", side_effect=_patched_load_config))
        self.stack.enter_context(mock.patch.object(check_heartbeat, "DATA_DIR", self.data_dir))
        self.stack.enter_context(mock.patch.object(check_heartbeat, "HEARTBEAT_PATH", self.hb_path))
        self.stack.enter_context(mock.patch.object(check_heartbeat, "STOP_FLAG", self.stop_flag))
        if hasattr(check_heartbeat, "load_config"):
            self.stack.enter_context(mock.patch.object(check_heartbeat, "load_config", side_effect=_patched_load_config))

        def _capture_slack(text: str, dry_run: bool = False) -> bool:
            self.slack_posts.append({"text": self.norm(text), "dry_run": bool(dry_run)})
            return False

        self.stack.enter_context(mock.patch.object(S, "post", side_effect=_capture_slack))

        root_logger = logging.getLogger("paper")
        self._prev_handlers = list(root_logger.handlers)
        self._prev_level = root_logger.level
        self._prev_prop = root_logger.propagate
        root_logger.handlers = [self.logs]
        root_logger.setLevel(logging.INFO)
        root_logger.propagate = False
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        root_logger = logging.getLogger("paper")
        root_logger.handlers = self._prev_handlers
        root_logger.setLevel(self._prev_level)
        root_logger.propagate = self._prev_prop
        for db in self._dbs:
            try:
                db.conn.close()
            except Exception:
                pass
        self.stack.close()
        self.tmpdir_obj.cleanup()

    def norm(self, s: str) -> str:
        return s.replace(str(self.tmp), "<TMP>")

    def write_config(self, name: str = "config.toml", replacements: list[tuple[str, str]] | None = None) -> Path:
        raw = (self.code_root / "config.toml").read_text(encoding="utf-8")
        # Disable transition guard in parity runs (excluded per 02_GOLDEN_PARITY.md (f)).
        raw = raw.replace("old_bot_guard = true", "old_bot_guard = false")
        for old, new in replacements or []:
            raw = raw.replace(old, new)
        p = self.tmp / name
        p.write_text(raw, encoding="utf-8")
        return p

    def open_db(self, name: str = "paper.db", seed_from_dev: bool = False) -> Any:
        from paper.db import DB

        p = self.data_dir / name
        if seed_from_dev:
            shutil.copy2(self.dev_db, p)
        db = DB(p)
        self._dbs.append(db)
        return db

    def make_engine(
        self,
        cfg_replacements: list[tuple[str, str]] | None = None,
        db: Any = None,
        rest: FakeRest | None = None,
        stream: FakeStream | None = None,
        dry_run: bool = False,
        seed_from_dev: bool = False,
    ) -> tuple[Any, FakeRest, FakeStream]:
        from paper.config import load_config
        from paper.engine import Engine

        cfg_path = self.write_config(f"cfg_{len(self._dbs)}.toml", cfg_replacements)
        cfg = load_config(cfg_path)
        db_obj = db if db is not None else self.open_db(f"db_{len(self._dbs)}.db", seed_from_dev=seed_from_dev)
        rest_obj = rest if rest is not None else FakeRest()
        stream_obj = stream if stream is not None else FakeStream()
        eng = Engine(cfg, db_obj, rest_obj, stream_obj, dry_slack=True, dry_run=dry_run)
        eng.metar.last_fetch = 1e18
        eng.metar.last_source = "aviationweather.gov METAR"
        eng.metar.obs = {"KNYC": {}, "KSFO": {}}
        eng.rain_metar.last_fetch = 1e18
        eng.rain_metar.last_source = "aviationweather.gov METAR"
        eng.rain_metar.obs = {s: {} for s in eng.rain_stations}
        eng.mos = FakeMos()
        eng.nws_hourly = FakeNws()
        eng.rain_cli = FakeRainCli()
        eng.cli = FakeWeatherCli()
        if hasattr(eng, "transition_guard"):
            eng.transition_guard.enabled = False
        return eng, rest_obj, stream_obj

    def read_heartbeat(self) -> dict[str, Any] | None:
        if not self.hb_path.exists():
            return None
        d = json.loads(self.hb_path.read_text(encoding="utf-8"))
        d["pid"] = "<PID>"
        return d


# ====================================================================== Scenarios
SCENARIOS: dict[str, tuple[str, Callable[[Path, Path], dict[str, Any]]]] = {}


def scenario(category: str, name: str):
    def deco(fn: Callable[[Path, Path], dict[str, Any]]):
        SCENARIOS[name] = (category, fn)
        return fn

    return deco


def _summarize_eval(res: dict) -> dict[str, Any]:
    return {
        "event": res["event"],
        "status": res["status"],
        "detail": res["detail"],
        "options": [
            {"ask": ask, "side": side, "slug": m["slug"], "source": bk.source}
            for ask, side, m, bk in res.get("options") or []
        ],
        "info": res.get("info"),
        "w1": res.get("w1"),
        "rain": res.get("rain"),
        "rows": [
            {
                "slug": r["market"]["slug"],
                "bin": r.get("bin"),
                "p": r.get("p"),
                "n": r.get("n"),
                "ruled_out": r.get("ruled_out"),
                "down": r.get("down"),
                "up": r.get("up"),
                "ev": r.get("ev"),
                "note": r.get("note"),
            }
            for r in res.get("rows") or []
        ],
    }


# ------------------------------------------------------------------ (a) Entry decisions + sizes
@scenario("a", "a01_w1_price_band_edges_and_p_threshold")
def s_a01(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.w1 import W1Model, lst_day_start

    day = "2026-11-26"
    d0 = lst_day_start(day, -5)
    now = d0 + 15.5 * 3600  # 15:30 EST

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        titles = [
            "47 or below",  # b0: ruled out, test 0.8999 below band
            "48 to 49",     # b1: p > 1%
            "50 to 51",     # b2: high p
            "52 to 53",     # b3: p > 1%
            "54 to 55",     # b4: p=0.006332 <= 1% -> test 0.90 / 0.97 / 0.9701 / highest EV
            "56 or above",  # b5: p=0.004749 <= 1%
            "58 or above",  # b6: closed terminal bin (kept in rows, skipped for trading)
        ]
        statuses = ["MARKET_STATUS_OPEN"] * 6 + ["MARKET_STATUS_CLOSED"]
        rest.events[35] = [weather_event("nyc", day, d0 + 86400 + 5 * 3600, titles, fee_coef=0.11, statuses=statuses)]
        rest.events[43] = []
        eng.discover()

        eng.metar.obs["KNYC"] = {
            int(d0 + 8 * 3600): 44,
            int(d0 + 12 * 3600): 49,
            int(d0 + 14 * 3600): 50,
            int(d0 + 15 * 3600): 48,
        }
        s_nyc = eng.cfg.sleeve("nyc_high")
        ev = f"temp-nychigh-{day}"
        mkts = [m for m in eng.markets.values() if m["event_slug"] == ev]

        # Test exact price band edges on b4 (Yes bid = 1 - No ask)
        edge_results = {}
        for label, no_ask in [("below_0.8999", 0.8999), ("edge_0.90", 0.90), ("edge_0.97", 0.97), ("above_0.9701", 0.9701)]:
            yes_bid = round(1.0 - no_ask, 4)
            for i in range(7):
                rest.books[f"tc-temp-nychigh-{day}-b{i}"] = md(f"b{i}", [(0.01, 50)], [(0.99, 50)])
            rest.books[f"tc-temp-nychigh-{day}-b4"] = md("b4", [(yes_bid, 100)], [(min(0.99, yes_bid + 0.02), 100)])
            eng.book_cache.clear()
            edge_results[label] = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, now))

        # Test W1 model fallback (< 200 samples): NYC|10|3 has 196 samples -> falls back to NYC|10 (9116 samples)
        m1 = W1Model()
        p_fb, n_fb = m1.p_yes("NYC", 10.5, 60, 50, "ge", 75, None)
        p_no_data, n_no_data = m1.p_yes("UNKNOWN_ST", 10.5, 60, 50, "ge", 75, None)

        # Highest-EV selection & one entry per event: b4 @ 0.94 (EV higher) vs b5 @ 0.96
        for i, yb in enumerate([0.02, 0.04, 0.80, 0.10, 0.06, 0.04, 0.05]):
            rest.books[f"tc-temp-nychigh-{day}-b{i}"] = md(f"b{i}", [(yb, 200)], [(yb + 0.02, 200)])
        eng.book_cache.clear()
        ev_choice = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, now))
        eng.evaluate_entries(now)
        # Second evaluation in same event must not enter again
        w.clock.advance(60)
        eng.book_cache.clear()
        eng.evaluate_entries(w.clock())

        return {
            "edges": edge_results,
            "model_fallback": {"p_fb": p_fb, "n_fb": n_fb, "p_no_data": p_no_data, "n_no_data": n_no_data},
            "ev_choice": ev_choice,
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("a", "a02_w1_window_obs_and_rest_confirm")
def s_a02(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-26"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        stream = FakeStream(enabled=True, connected=True)
        eng, rest, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")], stream=stream)
        titles = ["47 or below", "48 to 49", "50 to 51", "52 to 53", "54 to 55", "56 or above"]
        rest.events[35] = [weather_event("nyc", day, d0 + 86400 + 5 * 3600, titles, fee_coef=0.11)]
        rest.events[43] = []
        eng.discover()

        s_nyc = eng.cfg.sleeve("nyc_high")
        ev = f"temp-nychigh-{day}"
        mkts = [m for m in eng.markets.values() if m["event_slug"] == ev]
        m0 = mkts[0]

        # Window boundaries: 9:59:59, 10:00:00, close-61s, close-60s
        window_checks = {
            "before_10": eng.in_window(m0, d0 + 10 * 3600 - 1),
            "at_10": eng.in_window(m0, d0 + 10 * 3600),
            "close_minus_61": eng.in_window(m0, d0 + 86400 - 61),
            "close_minus_60": eng.in_window(m0, d0 + 86400 - 60),
        }

        # No obs yet -> wait_obs
        eval_no_obs = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, now))

        # Obs with 10-min lag check: 60F at now-300s ignored, 48F at now-600s included
        eng.metar.obs["KNYC"] = {
            int(d0 + 13 * 3600): 50,
            int(now - 600): 48,
            int(now - 300): 60,
        }
        running_check = eng.metar.running("KNYC", d0, now)

        # Outside window (9:50 LST) with an obs at 9:00 LST
        eng.metar.obs["KNYC"][int(d0 + 9 * 3600)] = 45
        eval_outside = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, d0 + 9.5 * 3600))

        # Stale obs boundary: newest usable obs at now - 90*60 (exact 90 min -> ok) vs now - 90*60 - 1 (>90 min -> wait_obs)
        eng.metar.obs["KNYC"] = {int(now - 90 * 60): 48}
        for i in range(6):
            rest.books[f"tc-temp-nychigh-{day}-b{i}"] = md(f"b{i}", [(0.05, 100)], [(0.07, 100)])
        eval_age_90_ok = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, now))
        eval_age_90_stale = _summarize_eval(eng.evaluate_event(s_nyc, ev, mkts, now + 1))

        # Reset clean fresh obs for rest-confirm tests
        eng.metar.obs["KNYC"] = {int(d0 + 14 * 3600): 50, int(now - 900): 48}
        b4 = f"tc-temp-nychigh-{day}-b4"
        for i in range(6):
            slug = f"tc-temp-nychigh-{day}-b{i}"
            stream.ws_books[slug] = Book.from_market_data(md(slug, [(0.01, 50)], [(0.99, 50)]), now, "ws")
        # WS quotes b4 No @ 0.94 (Yes bid 0.06)
        stream.ws_books[b4] = Book.from_market_data(md(b4, [(0.06, 100)], [(0.08, 100)]), now, "ws")

        # Case 1: rest-confirm moves price out of band (Yes bid 0.02 -> No ask 0.98) -> no trade
        rest.books[b4] = md(b4, [(0.02, 100)], [(0.04, 100)])
        eng.evaluate_entries(now)
        trades_after_oob = len(eng.db.open_trades("W"))

        # Case 2: rest-confirm moves price inside band (Yes bid 0.04 -> No ask 0.96) -> enters at 0.96 with source='rest-confirm'
        rest.books[b4] = md(b4, [(0.04, 100)], [(0.06, 100)])
        eng.book_cache.clear()
        w.clock.advance(10)
        eng.evaluate_entries(w.clock())

        # Case 3: rest-confirm returns MARKET_STATE_CLOSED on a second event (SF) -> marks closed, no trade
        sf_d0 = lst_day_start(day, -8)
        sf_now = sf_d0 + 15 * 3600
        w.clock.set(sf_now)
        sf_titles = ["47 or below", "48 to 49", "50 to 51", "52 to 53", "64 to 65", "66 or above"]
        rest.events[43] = [weather_event("sfo", day, sf_d0 + 86400 + 5 * 3600, sf_titles, fee_coef=0.11)]
        eng.discover()
        eng.metar.obs["KSFO"] = {int(sf_d0 + 14 * 3600): 50, int(sf_now - 900): 48}
        sf_b4 = f"tc-temp-sfohigh-{day}-b4"
        for i in range(6):
            slug = f"tc-temp-sfohigh-{day}-b{i}"
            stream.ws_books[slug] = Book.from_market_data(md(slug, [(0.01, 50)], [(0.99, 50)]), sf_now, "ws")
        stream.ws_books[sf_b4] = Book.from_market_data(md(sf_b4, [(0.06, 100)], [(0.08, 100)]), sf_now, "ws")
        rest.books[sf_b4] = md(sf_b4, [(0.06, 100)], [(0.08, 100)], state="MARKET_STATE_CLOSED")
        eng.evaluate_entries(sf_now)

        return {
            "window_checks": window_checks,
            "running_check": running_check,
            "eval_no_obs": eval_no_obs,
            "eval_outside": eval_outside,
            "eval_age_90_ok_status": eval_age_90_ok["status"],
            "eval_age_90_stale": eval_age_90_stale,
            "trades_after_oob": trades_after_oob,
            "sf_b4_status": eng.markets[sf_b4]["status"],
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("a", "a03_w1_partial_fills_depth_and_budget")
def s_a03(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.w1 import lst_day_start

    day = "2026-11-26"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        titles = ["47 or below", "48 to 49", "50 to 51", "52 to 53", "54 to 55", "56 or above"]
        rest.events[35] = [weather_event("nyc", day, d0 + 86400 + 5 * 3600, titles, fee_coef=0.11)]
        rest.events[43] = []
        eng.discover()

        eng.metar.obs["KNYC"] = {int(d0 + 14 * 3600): 50, int(now - 900): 48}
        b4 = f"tc-temp-nychigh-{day}-b4"
        for i in range(6):
            rest.books[f"tc-temp-nychigh-{day}-b{i}"] = md(f"b{i}", [(0.01, 100)], [(0.99, 100)])

        # Case 1: fractional depth < 1 contract within price limit -> SKIP no executable depth
        rest.books[b4] = md(b4, [(0.06, 0.5), (0.02, 100)], [(0.08, 100)])
        eng.book_cache.clear()
        eng.evaluate_entries(now)

        # Case 2: insufficient free cash (cash = $4.00 -> stake = 0.80 < best_ask 0.94) -> SKIP insufficient free cash
        eng.sset("W", "cash", 4.00)
        rest.books[b4] = md(b4, [(0.06, 3), (0.04, 2), (0.02, 100)], [(0.08, 100)])
        eng.book_cache.clear()
        w.clock.advance(10)
        eng.evaluate_entries(w.clock())

        # Case 3: partial fill walking depth: budget=$10 -> wanted 10 @ 0.94, depth only 3 @ 0.94 + 2 @ 0.96 (100 @ 0.98 > 0.97)
        eng.sset("W", "cash", 50.0)
        eng.book_cache.clear()
        w.clock.advance(10)
        eng.evaluate_entries(w.clock())

        return {
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("a", "a04_rain_r1_triggers_and_gates")
def s_a04(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    prev = "2026-11-26"
    dn = lst_day_start(day, -5)
    now = dn + 15 * 3600  # 15:00 EST

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine()
        rest.events = {35: [], 43: [], 582: [rain_event(day)]}
        eng.discover()

        s_nyc = eng.cfg.sleeve("rain_nyc")
        ev = f"rain-daily-{day}"
        nyc_m = eng.markets[f"raincli-rain-daily-{day}-knyc"]
        rest.books[nyc_m["slug"]] = md(nyc_m["slug"], [(0.93, 100)], [(0.95, 100)])

        cases = {}

        # 1. No METAR yet -> wait_obs
        eng.rain_metar.obs["KNYC"] = {}
        cases["no_metar"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # 2. Trace only (P0000) -> no trigger (wait since R2 disabled on NYC)
        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0000", 50.0),
            rain_ob(dn + 6660, "KNYC 0651Z -RA RMK AO2 SLP100 P0000", 50.0),
            rain_ob(now - 900, "KNYC 1945Z OVC010 RMK AO2 SLP100", 50.0),
        ])
        cases["trace_only"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # 3. Pre-midnight base only: 00:51Z routine has P0020 (counts as 0 in-day), then dry
        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0020", 50.0),
            rain_ob(now - 900, "KNYC 1945Z OVC010 RMK AO2 SLP100", 50.0),
        ])
        cases["pre_midnight_base"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # 4. Cold (< 34F) and missing temp -> no trigger
        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0005", 33.9),
            rain_ob(dn + 6660, "KNYC 0651Z -RA RMK AO2 SLP100 P0005", 33.9),
            rain_ob(now - 900, "KNYC 1945Z OVC010 RMK AO2 SLP100", 33.9),
        ])
        cases["cold_33_9"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0005", None),
            rain_ob(dn + 6660, "KNYC 0651Z -RA RMK AO2 SLP100 P0005", None),
            rain_ob(now - 900, "KNYC 1945Z OVC010 RMK AO2 SLP100", 40.0),
        ])
        cases["missing_tmpf"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # 5. Snow code (-SN, no RA/DZ) -> no trigger
        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -SN RMK AO2 SLP100 P0005", 36.0),
            rain_ob(dn + 6660, "KNYC 0651Z -SN RMK AO2 SLP100 P0005", 36.0),
            rain_ob(now - 900, "KNYC 1945Z OVC010 RMK AO2 SLP100", 36.0),
        ])
        cases["snow_code"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # Valid trigger obs at exact 34.0F with -RA
        valid_obs = dict([
            rain_ob(dn + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0005", 34.0),
            rain_ob(dn + 6660, "KNYC 0651Z -RA RMK AO2 SLP100 P0004", 34.0),
            rain_ob(now - 75 * 60, "KNYC 1845Z OVC010 RMK AO2 SLP100", 40.0),
        ])
        eng.rain_metar.obs["KNYC"] = dict(valid_obs)

        # 6. METAR age 75 min edge: at exact 75.0 min passes; at 75.5 min -> wait_obs
        eng.rain_cli.rec[("KNYC", prev)] = {"precip": 0.12, "product": "CLI-PREV", "issued": dn + 3600}
        cases["metar_age_75_ok"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))
        cases["metar_age_75_5_stale"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now + 30))

        # 7. Prior CLI missing / not final (issued before midnight) / "M"
        eng.rain_cli.rec.pop(("KNYC", prev), None)
        cases["prior_cli_missing"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        eng.rain_cli.rec[("KNYC", prev)] = {"precip": 0.12, "product": "CLI-PRELIM", "issued": dn - 60}
        cases["prior_cli_not_final"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        eng.rain_cli.rec[("KNYC", prev)] = {"precip": "M", "product": "CLI-M", "issued": dn + 3600}
        cases["prior_cli_M"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # Restore valid final prior CLI
        eng.rain_cli.rec[("KNYC", prev)] = {"precip": 0.12, "product": "CLI-PREV", "issued": dn + 3600}

        # 8. Yes ask out of band (0.8999, 0.9701, None)
        for lbl, offers in [("ask_0.8999", [(0.8999, 50)]), ("ask_0.9701", [(0.9701, 50)]), ("ask_none", [])]:
            rest.books[nyc_m["slug"]] = md(nyc_m["slug"], [(0.85, 50)], offers)
            eng.book_cache.clear()
            cases[lbl] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))

        # 9. EV <= 0 check (temporarily raise r1_p_fail to 0.04 at ask 0.97)
        rest.books[nyc_m["slug"]] = md(nyc_m["slug"], [(0.95, 50)], [(0.97, 50)])
        eng.book_cache.clear()
        orig_pf = s_nyc.params["r1_p_fail"]
        s_nyc.params["r1_p_fail"] = 0.04
        cases["ev_nonpositive"] = _summarize_eval(eng.evaluate_event(s_nyc, ev, [nyc_m], now))
        s_nyc.params["r1_p_fail"] = orig_pf

        # 10. Successful R1 signal + entry via evaluate_entries
        rest.books[nyc_m["slug"]] = md(nyc_m["slug"], [(0.93, 100)], [(0.95, 100)])
        eng.book_cache.clear()
        eng.evaluate_entries(now)

        return {
            "cases": cases,
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("a", "a05_rain_r2_gates_in_order")
def s_a05(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    d0 = lst_day_start(day, -8)  # PST
    now = d0 + 13 * 3600         # 13:00 PST
    end = d0 + 86400

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine()
        rest.events = {35: [], 43: [], 582: [rain_event(day)]}
        eng.discover()

        s_lax = eng.cfg.sleeve("rain_lax")
        ev = f"rain-daily-{day}"
        lax_m = eng.markets[f"raincli-rain-daily-{day}-klax"]

        dry_tpl = "{st} {hh:02d}53Z 25008KT 10SM FEW040 18/09 A3001 RMK AO2 SLP160 T01830094"

        def reset_passing_world() -> None:
            eng.rain_metar.obs = {
                st: dict(rain_ob(d0 + h * 3600 + 3180, dry_tpl.format(st=st, hh=h), 64.0) for h in range(0, 13))
                for st in eng.rain_stations
            }
            lamp_rt = now - 3600
            fc = [{"_ft": lamp_rt + h * 3600, "ppo": 0.0} for h in range(1, 20)]
            nbs = [{"_ft": now - 3600 + h * 6 * 3600, "p06": 5.0} for h in range(0, 5)]
            eng.mos.errors.clear()
            eng.nws_hourly.errors.clear()
            eng.mos.data[("KLAX", "LAV")] = (lamp_rt, fc)
            eng.mos.data[("KLAX", "NBS")] = (now - 12 * 3600, nbs)  # exact 12h edge
            eng.nws_hourly.rec["KLAX"] = {
                "update_ts": now - 6 * 3600,  # exact 6h edge
                "periods": [(now + h * 3600, now + (h + 1) * 3600, 5.0) for h in range(-1, 15)],
            }
            rest.books[lax_m["slug"]] = md(lax_m["slug"], [(0.05, 200)], [(0.07, 200)])  # No ask 0.95
            eng.book_cache.clear()

        cases = {}

        # Gate 1: start hour < 12:00 LST
        reset_passing_world()
        cases["g1_before_12"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], d0 + 11.99 * 3600))

        # Gate 2: wet_any variants (P0005, P0000 trace, -SHRA code, RAB15 remark)
        for lbl, raw in [
            ("g2_wet_p_group", "KLAX 0553Z 10SM OVC020 RMK AO2 SLP160 P0005"),
            ("g2_wet_trace", "KLAX 0553Z 10SM OVC020 RMK AO2 SLP160 P0000"),
            ("g2_wet_wx_code", "KLAX 0553Z 10SM -SHRA BKN030 RMK AO2 SLP160"),
            ("g2_wet_rmk_began", "KLAX 0553Z 10SM BKN030 RMK AO2 RAB15 SLP160"),
        ]:
            reset_passing_world()
            eng.rain_metar.obs["KLAX"][int(d0 + 5 * 3600)] = rain_ob(d0 + 5 * 3600, raw, 60.0)[1]
            cases[lbl] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        # Gate 3: r2_p_model > p_max
        reset_passing_world()
        orig_pm = s_lax.params["r2_p_model"]
        s_lax.params["r2_p_model"] = 0.015
        cases["g3_p_model_high"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))
        s_lax.params["r2_p_model"] = orig_pm

        # Gate 4: neighbours none / wet
        reset_passing_world()
        for nbr in s_lax.params["neighbors"]:
            eng.rain_metar.obs[nbr] = {}
        cases["g4_neighbors_none"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.rain_metar.obs["KSMO"][int(d0 + 5 * 3600)] = rain_ob(d0 + 5 * 3600, "KSMO 0553Z -DZ BR RMK AO2 SLP160", 60.0)[1]
        cases["g4_neighbor_wet"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        # Gate 5: LAMP fetch error / age > 2h (and exact 2h pass) / coverage / None ppo / ppo > 0
        reset_passing_world()
        eng.mos.errors[("KLAX", "LAV")] = ConnectionError("down")
        cases["g5_lamp_err"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        rt_stale = now - 2.01 * 3600
        eng.mos.data[("KLAX", "LAV")] = (rt_stale, [{"_ft": now + h * 3600, "ppo": 0.0} for h in range(1, 15)])
        cases["g5_lamp_age_stale"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        rt_edge = now - 2.0 * 3600
        eng.mos.data[("KLAX", "LAV")] = (rt_edge, [{"_ft": now + h * 3600, "ppo": 0.0} for h in range(1, 15)])
        cases["g5_lamp_age_2h_edge_ok"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "LAV")] = (now - 3600, [{"_ft": now + h * 3600, "ppo": 0.0} for h in range(1, 5)])
        cases["g5_lamp_incomplete_cover"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "LAV")] = (now - 3600, [{"_ft": now + h * 3600, "ppo": None if h == 3 else 0.0} for h in range(1, 15)])
        cases["g5_lamp_none_ppo"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "LAV")] = (now - 3600, [{"_ft": now + h * 3600, "ppo": 1.0 if h == 2 else 0.0} for h in range(1, 15)])
        cases["g5_lamp_ppo_1pct"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        # Gate 6: NWS fetch error / age > 6h / empty periods / pop > 5%
        reset_passing_world()
        eng.nws_hourly.errors["KLAX"] = TimeoutError("slow")
        cases["g6_nws_err"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.nws_hourly.rec["KLAX"]["update_ts"] = now - 6.01 * 3600
        cases["g6_nws_age_stale"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.nws_hourly.rec["KLAX"]["periods"] = []
        cases["g6_nws_no_periods"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.nws_hourly.rec["KLAX"]["periods"][3] = (now + 3 * 3600, now + 4 * 3600, 6.0)
        cases["g6_nws_pop_6pct"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        # Gate 7: NBM fetch error / age > 12h / empty p06 / p06 > 5%
        reset_passing_world()
        eng.mos.errors[("KLAX", "NBS")] = ConnectionError("down")
        cases["g7_nbm_err"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "NBS")] = (now - 12.01 * 3600, eng.mos.data[("KLAX", "NBS")][1])
        cases["g7_nbm_age_stale"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "NBS")] = (now - 3600, [])
        cases["g7_nbm_empty"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        eng.mos.data[("KLAX", "NBS")] = (now - 3600, [{"_ft": now + 6 * 3600, "p06": 6.0}])
        cases["g7_nbm_p06_6pct"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        # Gate 8: price band edges & EV <= 0 & passing R2 signal + entry
        for lbl, bids in [("g8_ask_0.8999", [(0.1001, 50)]), ("g8_ask_0.9701", [(0.0299, 50)]), ("g8_ask_none", [])]:
            reset_passing_world()
            rest.books[lax_m["slug"]] = md(lax_m["slug"], bids, [(0.50, 50)])
            cases[lbl] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))

        reset_passing_world()
        orig_maxp = s_lax.max_price
        s_lax.max_price = 0.9999
        rest.books[lax_m["slug"]] = md(lax_m["slug"], [(0.0005, 50)], [(0.50, 50)])  # No ask 0.9995 -> EV < 0
        cases["g8_ev_nonpositive"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))
        s_lax.max_price = orig_maxp

        # Full pass + entry on KLAX (and check SFO stays idle because no MOS/book setup needed for it: disable others by empty obs)
        reset_passing_world()
        for other in ("KSFO", "KPHL", "KNYC", "KMDW"):
            eng.rain_metar.obs[other] = {}
        cases["g8_pass_signal"] = _summarize_eval(eng.evaluate_event(s_lax, ev, [lax_m], now))
        eng.book_cache.clear()
        eng.evaluate_entries(now)

        return {
            "cases": cases,
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("a", "a06_dev_db_seeded_replays")
def s_a06(code_root: Path, dev_db: Path) -> dict[str, Any]:
    """Seed from a temp copy of tests/fixtures/dev_paper.db (read-only oracle):
    1. Open copied dev DB with no migration, verify schema_version=3, trade #2 preserved, next trade id=#4.
    2. Reproduce trade #2 (NYC 2026-11-26 golden check, HANDOFF section 25).
    3. Replay 2026-11-27 rain R1 armed rows (PHL 0.01 in, NYC 0.03 in, MDW 0.04 in).
    """
    from paper.pricing import taker_fee
    from paper.w1 import lst_day_start

    # 1. Trade #2 exact reproduction on a clean DB seeded with 2026-11-26 NYC markets from dev_db
    day26 = "2026-11-26"
    d0_26 = lst_day_start(day26, -5)
    t_trade2 = d0_26 + 14.08 * 3600  # 2:04:48 PM EST (LST hr 14.08)

    with World(code_root, dev_db, t0=t_trade2) as w:
        # Read 2026-11-26 NYC markets from dev_db (read-only)
        ro = sqlite3.connect(f"file:{dev_db}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        dev_nyc_mkts = [dict(r) for r in ro.execute("SELECT * FROM markets WHERE event_slug='temp-nychigh-2026-11-26' ORDER BY slug")]
        dev_rain27_mkts = [dict(r) for r in ro.execute("SELECT * FROM markets WHERE event_slug='rain-daily-2026-11-27' ORDER BY slug")]
        dev_trade2 = dict(ro.execute("SELECT * FROM trades WHERE id=2").fetchone())
        ro.close()

        # Part A: Open copied dev_db without migration and verify next AUTOINCREMENT id is 4
        copied_db = w.open_db("dev_copy.db", seed_from_dev=True)
        eng_copy, _, _ = w.make_engine(db=copied_db)
        dev_state = {r["key"]: json.loads(r["value"]) for r in copied_db.q("SELECT key, value FROM state ORDER BY key")}
        # Insert a synthetic trade via try_enter on copied_db to confirm AUTOINCREMENT -> id 4
        from paper.pricing import Book

        m_test = dict(dev_nyc_mkts[0])
        m_test["event_slug"] = "temp-nychigh-2026-11-28"
        m_test["slug"] = "tc-temp-nychigh-2026-11-28-gte53lt54f"
        m_test["window_end"] = t_trade2 + 10 * 3600
        bk_test = Book.from_market_data(md(m_test["slug"], [(0.04, 100)], [(0.44, 100)]), t_trade2, "rest-confirm")
        eng_copy.try_enter(eng_copy.cfg.book("W"), eng_copy.cfg.sleeve("nyc_high"), 0.20, m_test, "down", bk_test, t_trade2, {"p": 0.003915426781519186, "note": "seq check"})
        next_trade_id = copied_db.q("SELECT MAX(id) m FROM trades")[0]["m"]

        # Part B: Trade #2 golden reproduction on fresh DB with equity = 50.622
        eng2, rest2, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        eng2.sset("W", "cash", 50.622)
        for m in dev_nyc_mkts:
            m_open = dict(m, status="MARKET_STATUS_OPEN")
            eng2.db.upsert_market(m_open)
        eng2._load_markets()
        # 20 obs spanning the LST day up to t_trade2 - 900 (running max 44F, latest 42F)
        eng2.metar.obs["KNYC"] = {int(t_trade2 - 900 - (19 - i) * 1800): (44 if i == 10 else 42) for i in range(20)}
        for m in dev_nyc_mkts:
            if m["slug"] == dev_trade2["slug"]:
                # Yes bid 0.04 qty 7 -> No ask 0.96 partial fill of 7 (wanted 10), Yes offer 0.44 -> No bid 0.56 (exact trade #2)
                rest2.books[m["slug"]] = md(m["slug"], [(0.04, 7)], [(0.44, 100)])
            else:
                rest2.books[m["slug"]] = md(m["slug"], [(0.01, 100)], [(0.99, 100)])
        s_nyc = eng2.cfg.sleeve("nyc_high")
        mkts26 = [eng2.markets[m["slug"]] for m in dev_nyc_mkts]
        eval_trade2 = _summarize_eval(eng2.evaluate_event(s_nyc, "temp-nychigh-2026-11-26", mkts26, t_trade2))
        eng2.evaluate_entries(t_trade2)
        repro_trade = dict(eng2.db.q("SELECT * FROM trades ORDER BY id LIMIT 1")[0])
        fee_check = taker_fee([(0.96, 7.0)], eng2.cfg["fees"], date(2026, 11, 26), 0.11)

        # Part C: 2026-11-27 rain R1 armed reproduction (PHL 0.01, NYC 0.03, MDW 0.04)
        day27 = "2026-11-27"
        d0_ny27 = lst_day_start(day27, -5)
        d0_mdw27 = lst_day_start(day27, -6)
        t_rain27 = d0_ny27 + 22.94 * 3600
        w.clock.set(t_rain27)
        eng3, rest3, _ = w.make_engine()
        for m in dev_rain27_mkts:
            eng3.db.upsert_market(dict(m, status="MARKET_STATUS_OPEN"))
        eng3._load_markets()

        # Seed exact trigger sequences matching rain_gates rows 69, 70, 71
        eng3.rain_metar.obs["KPHL"] = dict([
            rain_ob(d0_ny27 + 3240, "METAR KPHL 270554Z 22010KT 5SM -RA BR OVC015 RMK AO2 SLP995 P0005 T01440133", 57.9),
            rain_ob(d0_ny27 + 6840, "METAR KPHL 270654Z 22013G21KT 4SM -RA BR FEW010 OVC022 14/13 A2952 RMK AO2 RAB34 SLP995 P0001 T01440133 $", 57.9),
            rain_ob(t_rain27 - 3726, "METAR KPHL 280254Z 22010KT 10SM OVC022 RMK AO2 SLP999", 52.0),
        ])
        eng3.rain_metar.obs["KNYC"] = dict([
            rain_ob(d0_ny27 + 3060, "METAR KNYC 270551Z 07010KT 5SM BR OVC010 RMK AO2 SLP995 P0005", 52.0),
            rain_ob(d0_ny27 + 6660, "METAR KNYC 270651Z 07010KT 5SM BR OVC010 RMK AO2 SLP995 P0001", 52.0),
            rain_ob(d0_ny27 + 21840, "SPECI KNYC 271104Z AUTO 2SM RA BR BKN012 OVC020 13/12 A2953 RMK AO2 RAB1052 P0002 T01330122 $ ", 55.9),
            rain_ob(t_rain27 - 3906, "METAR KNYC 280251Z 25010KT 10SM OVC020 RMK AO2 SLP999", 50.0),
        ])
        eng3.rain_metar.obs["KMDW"] = dict([
            rain_ob(d0_mdw27 + 3180, "METAR KMDW 270653Z 02010KT 5SM -RA BR OVC020 RMK AO2 SLP037 P0002", 42.1),
            rain_ob(d0_mdw27 + 6780, "METAR KMDW 270753Z 02015G24KT 5SM -RA BR SCT018 OVC029 06/03 A2962 RMK AO2 PK WND 02033/0659 SLP037 P0004 T00560033", 42.1),
            rain_ob(t_rain27 - 3786, "METAR KMDW 280253Z 02010KT 10SM OVC029 RMK AO2 SLP040", 40.0),
        ])
        eng3.rain_cli.rec[("KPHL", "2026-11-26")] = {"precip": 1.61, "product": "202611270545-KPHI-CDUS41-CLIPHL"}
        eng3.rain_cli.rec[("KNYC", "2026-11-26")] = {"precip": 2.18, "product": "202611270630-KOKX-CDUS41-CLINYC"}
        eng3.rain_cli.rec[("KMDW", "2026-11-26")] = {"precip": 0.49, "product": "202611270633-KLOT-CDUS43-CLIMDW"}
        for sl in ("raincli-rain-daily-2026-11-27-kphl", "raincli-rain-daily-2026-11-27-knyc", "raincli-rain-daily-2026-11-27-kmdw"):
            rest3.books[sl] = md(sl, [(0.98, 100)], [])  # empty offers -> Yes ask None

        rain27_evals = {}
        for sname, st in (("rain_phl", "kphl"), ("rain_nyc", "knyc"), ("rain_mdw", "kmdw")):
            m = eng3.markets[f"raincli-rain-daily-2026-11-27-{st}"]
            rain27_evals[sname] = _summarize_eval(eng3.evaluate_event(eng3.cfg.sleeve(sname), "rain-daily-2026-11-27", [m], t_rain27))

        return {
            "dev_state_keys": dev_state,
            "next_trade_id_on_dev_copy": next_trade_id,
            "fee_check": list(fee_check),
            "eval_trade2": eval_trade2,
            "repro_trade2": repro_trade,
            "rain27_evals": rain27_evals,
        }


# ------------------------------------------------------------------ (b) Heartbeat line + JSON
@scenario("b", "b01_heartbeat_variants")
def s_b01(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    d0_ny = lst_day_start(day, -5)
    d0_sf = lst_day_start(day, -8)
    now = d0_ny + 18 * 3600  # 18:00 EST / 15:00 PST

    with World(code_root, dev_db, t0=now) as w:
        stream = FakeStream(enabled=True, connected=True)
        stream.subscribed = {"m1", "m2", "m3"}
        eng, rest, _ = w.make_engine(stream=stream)
        rest.events = {35: [], 43: [], 582: [rain_event(day)]}
        eng.discover()

        # Variant 1: Normal state with METAR + rain + ws=up + open rain trade ("holding #1 Yes")
        eng.metar.obs["KSFO"] = {int(d0_sf + 12 * 3600): 64, int(now - 900): 62}
        eng.metar.obs["KNYC"] = {int(d0_ny + 12 * 3600): 57, int(now - 900): 55}
        eng.rain_metar.obs["KLAX"] = dict([rain_ob(d0_sf + 12 * 3600, "KLAX 2053Z 10SM FEW040 RMK AO2 SLP160", 68.0)])
        eng.rain_metar.obs["KNYC"] = dict([
            rain_ob(d0_ny + 3060, "KNYC 0551Z -RA RMK AO2 SLP100 P0005", 50.0),
            rain_ob(d0_ny + 6660, "KNYC 0651Z -RA RMK AO2 SLP100 P0008", 50.0),
        ])
        eng.rain_status["rain_lax"] = {"day": day, "ts": now - 60, "status": "wait", "detail": "R2: NWS hourly forecast 8.0 h old"}
        m_nyc = eng.markets[f"raincli-rain-daily-{day}-knyc"]
        bk_nyc = Book.from_market_data(md(m_nyc["slug"], [(0.93, 100)], [(0.95, 100)]), now, "rest")
        eng.try_enter(eng.cfg.book("W"), eng.cfg.sleeve("rain_nyc"), 0.10, m_nyc, "up", bk_nyc, now, {"p": 0.005, "rule": "R1 Yes-lock", "note": "R1 test"})
        m_sfo = eng.markets[f"raincli-rain-daily-{day}-ksfo"]
        bk_sfo = Book.from_market_data(md(m_sfo["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(eng.cfg.book("W"), eng.cfg.sleeve("rain_sfo"), 0.10, m_sfo, "down", bk_sfo, now, {"p": 0.001, "rule": "R2 dry-day No", "note": "R2 test"})
        eng.last_heartbeat = 0.0
        eng.last_snapshot = 0.0
        eng.heartbeat(now)
        hb1 = w.read_heartbeat()

        # Variant 2: None running max -> KSFO=NoneF KNYC=NoneF, HALTED suffix, ws=down
        w.clock.advance(120)
        now2 = w.clock()
        eng.metar.obs = {"KSFO": {}, "KNYC": {}}
        eng.halt("W", now2, 1, "provisional, test loss")
        stream.connected = False  # enabled=True, connected=False -> ws=down
        eng.heartbeat(now2)
        hb2 = w.read_heartbeat()

        # Variant 3: rain OFF + ws=off
        eng_off, _, _ = w.make_engine(
            [("rain_enabled = true", "rain_enabled = false")],
            stream=FakeStream(enabled=False, connected=False),
        )
        eng_off.metar.obs = {"KSFO": {}, "KNYC": {}}
        eng_off.last_heartbeat = 0.0
        eng_off.last_snapshot = 0.0
        eng_off.heartbeat(now2)
        hb3 = w.read_heartbeat()

        hb_lines = [r for r in w.logs.records if r[0] == "paper.engine" and r[2].startswith("heartbeat ")]
        return {
            "hb_normal_ws_up_holding": hb1,
            "hb_nonef_halted_ws_down": hb2,
            "hb_rain_off_ws_off": hb3,
            "heartbeat_log_lines": hb_lines,
            "equity_snapshots": dump_db(eng.db)["equity_snapshots"],
        }


# ------------------------------------------------------------------ (c) Slack texts, alerts, watchdog, reports
@scenario("c", "c01_slack_start_and_restart")
def s_c01(code_root: Path, dev_db: Path) -> dict[str, Any]:
    import run_paper

    t0 = 1_795_719_600.0
    with World(code_root, dev_db, t0=t0) as w:
        class DummyLock:
            def acquire(self) -> bool:
                return True

            def release(self) -> None:
                pass

        # 1. Fresh book start (minutes=None) -> posts fresh-start Slack message incl. stale oil/gas sentence
        eng_fresh, _, _ = w.make_engine()
        eng_fresh.fresh = True
        eng_fresh.run = lambda max_seconds=None: None  # type: ignore[method-assign]
        with (
            mock.patch.object(run_paper, "setup_logging", return_value=logging.getLogger("paper")),
            mock.patch.object(run_paper, "InstanceLock", return_value=DummyLock()),
            mock.patch.object(run_paper, "build", return_value=eng_fresh),
        ):
            rc_fresh = run_paper.cmd_run(minutes=None, console=False)

        # 2. Restart after > 600s gap (e.g. 25 min stale heartbeat) -> posts restart Slack message
        w.hb_path.write_text(json.dumps({"ts": t0 - 25 * 60, "pid": 1234}), encoding="utf-8")
        eng_restart, _, _ = w.make_engine()
        eng_restart.fresh = False
        eng_restart.run = lambda max_seconds=None: None  # type: ignore[method-assign]
        with (
            mock.patch.object(run_paper, "setup_logging", return_value=logging.getLogger("paper")),
            mock.patch.object(run_paper, "InstanceLock", return_value=DummyLock()),
            mock.patch.object(run_paper, "build", return_value=eng_restart),
        ):
            rc_gap = run_paper.cmd_run(minutes=None, console=False)

        # 3. Restart after fresh heartbeat (120s < 600s) -> NO Slack post
        w.hb_path.write_text(json.dumps({"ts": t0 - 120, "pid": 1234}), encoding="utf-8")
        with (
            mock.patch.object(run_paper, "setup_logging", return_value=logging.getLogger("paper")),
            mock.patch.object(run_paper, "InstanceLock", return_value=DummyLock()),
            mock.patch.object(run_paper, "build", return_value=eng_restart),
        ):
            rc_nogap = run_paper.cmd_run(minutes=None, console=False)

        return {
            "rc": [rc_fresh, rc_gap, rc_nogap],
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("c", "c02_slack_buy_win_loss_halt_withdraw")
def s_c02(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine()
        rest.events = {
            35: [weather_event("nyc", day, d0 + 86400, ["53 to 54"], fee_coef=0.11)],
            43: [],
            582: [rain_event(day)],
        }
        eng.discover()

        b = eng.cfg.book("W")
        # 1. BUY weather W1 with partial fill
        m_wx = eng.markets[f"tc-temp-nychigh-{day}-b0"]
        bk_wx = Book.from_market_data(md(m_wx["slug"], [(0.05, 4), (0.02, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("nyc_high"), 0.20, m_wx, "down", bk_wx, now, {"p": 0.004, "note": "W1 KNYC running max 44F"})

        # 2. BUY rain R1 Yes-lock
        m_r1 = eng.markets[f"raincli-rain-daily-{day}-knyc"]
        bk_r1 = Book.from_market_data(md(m_r1["slug"], [(0.93, 100)], [(0.95, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_nyc"), 0.10, m_r1, "up", bk_r1, now, {"p": 0.005, "rule": "R1 Yes-lock", "note": "R1 KNYC in-day 0.03 in"})

        # 3. BUY rain R2 dry-day No with open-risk cap 55% note (fill open cost close to 55% first)
        m_r2 = eng.markets[f"raincli-rain-daily-{day}-klax"]
        # Seed open_cost via another open trade so room < 10% of equity -> triggers cap note
        m_phl = eng.markets[f"raincli-rain-daily-{day}-kphl"]
        bk_phl = Book.from_market_data(md(m_phl["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_phl"), 0.35, m_phl, "down", bk_phl, now, {"p": 0.005, "rule": "R2 dry-day No", "note": "R2 KPHL"})
        bk_r2 = Book.from_market_data(md(m_r2["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_lax"), 0.10, m_r2, "down", bk_r2, now, {"p": 0.00097, "rule": "R2 dry-day No", "note": "R2 KLAX"})

        # 4. Settle weather WIN (settlement=0.0 -> No pays 1.0) & rain R1 LOSS (settlement=0.0 -> Yes pays 0.0 + triggers halt)
        t_settle = d0 + 86400 + 30
        w.clock.set(t_settle)
        rest.settle[m_wx["slug"]] = 0.0
        rest.settle[m_r1["slug"]] = 0.0
        rest.settle[m_phl["slug"]] = 0.0
        rest.settle[m_r2["slug"]] = 0.0
        eng.settle(t_settle)

        # 5. Withdrawals: no profit, normal profit, capped profit
        eng.withdraw(b, "2026-11", t_settle)
        eng.sset("W", "cash", eng.cash("W") + 10.0)
        eng.withdraw(b, "2026-12", t_settle + 60)
        # Capped withdrawal: create huge open cost + profit above HWM
        eng.sset("W", "cash", 10.0)
        eng.db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','rain_sfo','s-cap','e-cap','SF','down','No',?,?,50,0.95,60.0,0.01,0.03,'OPEN')",
            (t_settle, t_settle + 86400),
        )
        eng.withdraw(b, "2027-01", t_settle + 120)

        return {
            "slack": w.slack_posts,
            "db": dump_db(eng.db),
            "logs": w.logs.records,
        }


@scenario("c", "c03_slack_alerts_and_watchdog")
def s_c03(code_root: Path, dev_db: Path) -> dict[str, Any]:
    import check_heartbeat
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        stream = FakeStream(enabled=True, connected=False)
        eng, rest, _ = w.make_engine(stream=stream)
        rest.events = {35: [weather_event("nyc", day, d0 + 86400, ["53 to 54"], fee_coef=0.11)], 43: [], 582: []}
        eng.discover()

        # 1. Error-burst alert: 4 errors (no alert), 5th (fires), 6th (cooldown suppresses), +61 min (fires again)
        for i in range(6):
            w.clock.advance(5)
            eng.record_error("step_x", RuntimeError(f"boom {i}"))
        w.clock.advance(61 * 60)
        for i in range(5):
            w.clock.advance(5)
            eng.record_error("step_y", ValueError(f"boom2 {i}"))

        # 2. Websocket failing alert: 4 -> none, 5 -> fires
        stream.consecutive_failures = 4
        stream.last_error = "handshake 502"
        eng.last_heartbeat = 0.0
        eng.heartbeat(w.clock())
        stream.consecutive_failures = 5
        w.clock.advance(65)
        eng.heartbeat(w.clock())

        # 3. 48h unsettled trade alert: 47.9h -> none, 48.1h -> fires once, 49h -> deduped
        m_wx = eng.markets[f"tc-temp-nychigh-{day}-b0"]
        bk_wx = Book.from_market_data(md(m_wx["slug"], [(0.05, 50)], [(0.07, 50)]), now, "rest")
        eng.try_enter(eng.cfg.book("W"), eng.cfg.sleeve("nyc_high"), 0.20, m_wx, "down", bk_wx, now, {"p": 0.004, "note": "test"})
        rest.settle[m_wx["slug"]] = None
        w.clock.set(m_wx["window_end"] + 47.9 * 3600)
        eng.settle(w.clock())
        w.clock.set(m_wx["window_end"] + 48.1 * 3600)
        eng.settle(w.clock())
        w.clock.set(m_wx["window_end"] + 49.0 * 3600)
        eng.settle(w.clock())

        # 4. Watchdog (check_heartbeat.py) with patched schtasks + time
        schtasks_calls: list[list[str]] = []

        def fake_subproc(cmd, **kw):
            schtasks_calls.append(list(cmd))
            return mock.Mock(returncode=0)

        with (
            mock.patch.object(check_heartbeat, "load_env"),
            mock.patch.object(check_heartbeat, "setup_logging", return_value=logging.getLogger("paper")),
            mock.patch.object(check_heartbeat.subprocess, "run", side_effect=fake_subproc),
        ):
            # 4a. STOP flag -> no-op
            w.stop_flag.write_text("stop", encoding="utf-8")
            check_heartbeat.main()
            w.stop_flag.unlink()

            # 4b. Fresh heartbeat (5 min old) -> no-op
            t_wd = m_wx["window_end"] + 50 * 3600
            w.clock.set(t_wd)
            w.hb_path.write_text(json.dumps({"ts": t_wd - 5 * 60, "pid": 1}), encoding="utf-8")
            check_heartbeat.main()

            # 4c. Missing heartbeat -> restarts + alerts
            w.hb_path.unlink()
            check_heartbeat.main()

            # 4d. Stale heartbeat (25 min old) within 2h cooldown -> restarts, suppresses Slack
            w.clock.advance(30 * 60)
            w.hb_path.write_text(json.dumps({"ts": w.clock() - 25 * 60, "pid": 1}), encoding="utf-8")
            check_heartbeat.main()

            # 4e. Stale heartbeat (25 min old) after 2h cooldown -> restarts + alerts
            w.clock.advance(2 * 3600 + 60)
            w.hb_path.write_text(json.dumps({"ts": w.clock() - 25 * 60, "pid": 1}), encoding="utf-8")
            check_heartbeat.main()

        wd_state = json.loads((w.data_dir / "watchdog_state.json").read_text(encoding="utf-8"))
        return {
            "schtasks_calls": schtasks_calls,
            "watchdog_state": wd_state,
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("c", "c04_reports_daily_weekly_and_files")
def s_c04(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper import reports
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    # 2026-11-26 is Thursday (weekly_weekday=3). 2026-11-25 is Wednesday.
    thu_day = "2026-11-26"
    wed_day = "2026-11-25"
    d0_wed = lst_day_start(wed_day, -5)
    d0_thu = lst_day_start(thu_day, -5)

    with World(code_root, dev_db, t0=d0_wed + 14 * 3600) as w:
        eng, rest, _ = w.make_engine(stream=FakeStream(enabled=False, connected=False))
        rest.events = {
            35: [
                weather_event("nyc", wed_day, d0_wed + 86400, ["53 to 54"], fee_coef=0.11),
                weather_event("nyc", thu_day, d0_thu + 86400, ["55 to 56"], fee_coef=0.11),
            ],
            43: [],
            582: [rain_event(wed_day)],
        }
        eng.discover()

        b = eng.cfg.book("W")
        # Trade 1 (Wed weather WIN)
        m1 = eng.markets[f"tc-temp-nychigh-{wed_day}-b0"]
        bk1 = Book.from_market_data(md(m1["slug"], [(0.04, 100)], [(0.44, 100)]), d0_wed + 14 * 3600, "rest")
        eng.try_enter(b, eng.cfg.sleeve("nyc_high"), 0.20, m1, "down", bk1, d0_wed + 14 * 3600, {"p": 0.004, "note": "W1"})

        # Trade 2 (Wed rain LOSS -> halt on Thu)
        m2 = eng.markets[f"raincli-rain-daily-{wed_day}-knyc"]
        bk2 = Book.from_market_data(md(m2["slug"], [(0.93, 100)], [(0.95, 100)]), d0_wed + 15 * 3600, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_nyc"), 0.10, m2, "up", bk2, d0_wed + 15 * 3600, {"p": 0.005, "rule": "R1 Yes-lock", "note": "R1"})

        # Before 20:00 ET on Wed -> no report
        eng.check_reports(d0_wed + 19.5 * 3600)
        # At 20:00 ET on Wed (non-Thursday) -> daily only, deduped on second call
        eng.check_reports(d0_wed + 20 * 3600)
        eng.check_reports(d0_wed + 20.5 * 3600)

        # Thu 08:00 ET: settle trade 1 WIN, trade 2 LOSS (halts Thu), open trade 3 with provisional WIN
        t_thu_am = d0_thu + 8 * 3600
        w.clock.set(t_thu_am)
        rest.settle[m1["slug"]] = 0.0
        rest.settle[m2["slug"]] = 0.0
        eng.settle(t_thu_am)
        # Add an open Thu weather trade with provisional='WIN'
        m3 = eng.markets[f"tc-temp-nychigh-{thu_day}-b0"]
        bk3 = Book.from_market_data(md(m3["slug"], [(0.05, 100)], [(0.07, 100)]), d0_thu + 14 * 3600, "rest")
        eng.try_enter(b, eng.cfg.sleeve("nyc_high"), 0.20, m3, "down", bk3, d0_thu + 14 * 3600, {"p": 0.003, "note": "W1 Thu"})
        eng.db.x("UPDATE trades SET provisional='WIN' WHERE id=3")

        # Add a withdrawal row so weekly report renders the withdrawals table
        eng.withdraw(b, "2026-10", d0_thu + 15 * 3600)

        # Thu 20:00 ET -> daily + weekly both post; Thu 20:05 ET -> deduped
        t_thu_20 = d0_thu + 20 * 3600
        w.clock.set(t_thu_20)
        eng.check_reports(t_thu_20)
        eng.check_reports(t_thu_20 + 300)

        md_path = w.report_dir / f"weekly_{thu_day}.md"
        csv_path = w.report_dir / f"trades_{thu_day}.csv"

        # Also capture rain_enabled=false daily summary variant
        eng_off, _, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        daily_rain_off = reports.daily_summary(eng_off, t_thu_20)

        return {
            "last_daily": eng.db.get("last_daily"),
            "last_weekly": eng.db.get("last_weekly"),
            "weekly_md": md_path.read_text(encoding="utf-8"),
            "trades_csv": csv_path.read_text(encoding="utf-8").replace("\r\n", "\n"),
            "daily_rain_off": daily_rain_off,
            "slack": w.slack_posts,
        }


# ------------------------------------------------------------------ (d) Fees, settlement, halts, withdrawals, caps
@scenario("d", "d01_fees_rebate_sunset_and_theta")
def s_d01(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book, bankers_cents, taker_fee
    from paper.w1 import lst_day_start

    d_pre = lst_day_start("2026-12-31", -5) + 15 * 3600
    d_post = lst_day_start("2027-01-01", -5) + 15 * 3600

    with World(code_root, dev_db, t0=d_pre) as w:
        eng, rest, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        fees_cfg = eng.cfg["fees"]

        # Direct fee & banker's rounding checks
        banker = {str(x): bankers_cents(x) for x in (0.005, 0.015, 0.025, 0.035, 0.045, 0.135, 0.145)}
        direct_fees = {
            "dec31_theta_0.11": list(taker_fee([(0.96, 7.0)], fees_cfg, date(2026, 12, 31), 0.11)),
            "jan01_theta_0.11": list(taker_fee([(0.96, 7.0)], fees_cfg, date(2027, 1, 1), 0.11)),
            "dec31_fallback_0.095": list(taker_fee([(0.95, 100.0)], fees_cfg, date(2026, 12, 31), None)),
            "jan01_fallback_0.095": list(taker_fee([(0.95, 100.0)], fees_cfg, date(2027, 1, 1), None)),
        }

        # Engine entries: (1) Dec 31 with fee_coef=0.11, (2) Jan 1 with fee_coef=None (fallback 0.095)
        rest.events[35] = [
            weather_event("nyc", "2026-12-31", lst_day_start("2026-12-31", -5) + 86400, ["53 to 54"], fee_coef=0.11),
            weather_event("nyc", "2027-01-01", lst_day_start("2027-01-01", -5) + 86400, ["53 to 54"], fee_coef=None),
        ]
        rest.events[43] = []
        eng.discover()

        b = eng.cfg.book("W")
        s_nyc = eng.cfg.sleeve("nyc_high")
        m_pre = eng.markets["tc-temp-nychigh-2026-12-31-b0"]
        m_post = eng.markets["tc-temp-nychigh-2027-01-01-b0"]

        bk_pre = Book.from_market_data(md(m_pre["slug"], [(0.04, 100)], [(0.06, 100)]), d_pre, "rest")
        eng.try_enter(b, s_nyc, 0.20, m_pre, "down", bk_pre, d_pre, {"p": 0.004, "note": "pre-sunset"})

        w.clock.set(d_post)
        bk_post = Book.from_market_data(md(m_post["slug"], [(0.04, 100)], [(0.06, 100)]), d_post, "rest")
        eng.try_enter(b, s_nyc, 0.20, m_post, "down", bk_post, d_post, {"p": 0.004, "note": "post-sunset"})

        # use_market_fee_coefficient = false forces 0.095 even when market has 0.11
        eng_fb, _, _ = w.make_engine([("use_market_fee_coefficient = true", "use_market_fee_coefficient = false")])
        theta_forced_fallback = eng_fb.fee_theta(m_pre)
        theta_market = eng.fee_theta(m_pre)
        theta_missing = eng.fee_theta(m_post)

        # Preserved quirk (BEHAVIOR_NOTES #1): evaluate_w1 EV ignores rebate_until while taker_fee applies sunset
        eng.metar.obs["KNYC"] = {
            int(d_pre - 1800): 44,
            int(d_pre - 900): 42,
            int(d_post - 1800): 44,
            int(d_post - 900): 42,
        }
        rest.books[m_pre["slug"]] = md(m_pre["slug"], [(0.04, 100)], [(0.06, 100)])
        rest.books[m_post["slug"]] = md(m_post["slug"], [(0.04, 100)], [(0.06, 100)])
        ev_pre = eng.evaluate_event(s_nyc, "temp-nychigh-2026-12-31", [m_pre], d_pre)["rows"][0].get("ev")
        ev_post = eng.evaluate_event(s_nyc, "temp-nychigh-2027-01-01", [m_post], d_post)["rows"][0].get("ev")

        return {
            "banker": banker,
            "direct_fees": direct_fees,
            "thetas": {"market": theta_market, "missing": theta_missing, "forced_fallback": theta_forced_fallback},
            "eval_ev_pre_vs_post": {"ev_pre": ev_pre, "ev_post": ev_post},
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
        }


@scenario("d", "d02_settlement_provisional_and_halt_d13")
def s_d02(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-26"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine()
        rest.events = {
            35: [weather_event("nyc", day, d0 + 86400, ["53 to 54"], fee_coef=0.11)],
            43: [weather_event("sfo", day, lst_day_start(day, -8) + 86400, ["60 to 61"], fee_coef=0.11)],
            582: [rain_event(day)],
        }
        eng.discover()

        b = eng.cfg.book("W")
        # 1. Weather NYC No on 53-54 -> provisional WIN via CLI high=44, then official settlement payout=0.999 (WIN edge!)
        m_nyc = eng.markets[f"tc-temp-nychigh-{day}-b0"]
        bk1 = Book.from_market_data(md(m_nyc["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("nyc_high"), 0.20, m_nyc, "down", bk1, now, {"p": 0.004, "note": "nyc"})

        # 2. Rain NYC Yes -> provisional LOSS via CLI precip=0.0 (trace/dry), cash unchanged, triggers halt on detection date D+1
        m_rnyc = eng.markets[f"raincli-rain-daily-{day}-knyc"]
        bk2 = Book.from_market_data(md(m_rnyc["slug"], [(0.93, 100)], [(0.95, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_nyc"), 0.10, m_rnyc, "up", bk2, now, {"p": 0.005, "rule": "R1 Yes-lock", "note": "rnyc"})

        # 3. Rain LAX No -> provisional WIN via CLI precip=0.0, then official settlement payout=0.9989 (LOSS edge < 0.999!)
        m_rlax = eng.markets[f"raincli-rain-daily-{day}-klax"]
        bk3 = Book.from_market_data(md(m_rlax["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("rain_lax"), 0.10, m_rlax, "down", bk3, now, {"p": 0.001, "rule": "R2 dry-day No", "note": "rlax"})

        # 4. Weather SF No on 60-61 -> provisional LOSS via CLI high=60
        m_sf = eng.markets[f"tc-temp-sfohigh-{day}-b0"]
        bk4 = Book.from_market_data(md(m_sf["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        eng.try_enter(b, eng.cfg.sleeve("sf_high"), 0.20, m_sf, "down", bk4, now, {"p": 0.004, "note": "sf"})

        cash_before_prov = eng.cash("W")
        # Next morning D+1 08:00 ET (2026-11-27 08:00 ET): official settlements still None, CLIs published
        t_d1 = d0 + 86400 + 8 * 3600
        w.clock.set(t_d1)
        eng.cli.rec[("KNYC", day)] = {"high": 44, "product": "CLI-NYC-44", "issued": d0 + 86400 + 3600}
        eng.cli.rec[("KSFO", day)] = {"high": 60, "product": "CLI-SFO-60", "issued": lst_day_start(day, -8) + 86400 + 3600}
        eng.rain_cli.rec[("KNYC", day)] = {"precip": 0.0, "product": "RCLI-NYC-0", "issued": d0 + 86400 + 3600}
        eng.rain_cli.rec[("KLAX", day)] = {"precip": 0.0, "product": "RCLI-LAX-0", "issued": lst_day_start(day, -8) + 86400 + 3600}
        eng.settle(t_d1)
        cash_after_prov = eng.cash("W")

        # Re-polling provisional must NOT re-evaluate even if CLI changes
        eng.cli.rec[("KNYC", day)] = {"high": 54, "product": "CLI-NYC-REV", "issued": d0 + 86400 + 7200}
        w.clock.advance(200)
        eng.settle(w.clock())

        # D13 check: halted on 2026-11-27 (detection date), NOT halted on 2026-11-26 or 2026-11-28
        halt_dates = {
            "d0_entry_day": eng.halted("W", now),
            "d1_detect_day": eng.halted("W", t_d1),
            "d2_next_day": eng.halted("W", d0 + 2 * 86400 + 60),
        }

        # Official settlements arrive on D+2 08:00 ET:
        # NYC No: s=0.001 -> payout=0.999 -> WIN (no halt on D+2!)
        # Rain LAX No: s=0.0011 -> payout=0.9989 -> LOSS (halts D+2!)
        t_d2 = d0 + 2 * 86400 + 8 * 3600
        w.clock.set(t_d2)
        rest.settle[m_nyc["slug"]] = 0.001
        rest.settle[m_rnyc["slug"]] = 1.0  # Yes wins despite earlier provisional
        eng.settle(t_d2)
        halted_after_0999_win = eng.halted("W", t_d2)

        w.clock.advance(200)
        rest.settle[m_rlax["slug"]] = 0.0011
        rest.settle[m_sf["slug"]] = 1.0
        eng.settle(w.clock())
        halted_after_09989_loss = eng.halted("W", w.clock())

        return {
            "cash_unchanged_by_provisional": cash_before_prov == cash_after_prov,
            "halt_dates": halt_dates,
            "halted_after_0999_win": halted_after_0999_win,
            "halted_after_09989_loss": halted_after_09989_loss,
            "db": dump_db(eng.db),
            "slack": w.slack_posts,
            "logs": w.logs.records,
        }


@scenario("d", "d03_withdrawals_dec1_and_edge_cases")
def s_d03(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from zoneinfo import ZoneInfo

    et_tz = ZoneInfo("America/New_York")
    t_nov30 = datetime(2026, 11, 30, 23, 59, 59, tzinfo=et_tz).timestamp()
    t_dec01_1 = datetime(2026, 12, 1, 0, 0, 5, tzinfo=et_tz).timestamp()
    t_dec01_2 = datetime(2026, 12, 1, 0, 1, 5, tzinfo=et_tz).timestamp()
    t_jan01 = datetime(2027, 1, 1, 0, 0, 5, tzinfo=et_tz).timestamp()
    t_feb01 = datetime(2027, 2, 1, 0, 0, 5, tzinfo=et_tz).timestamp()
    t_mar01 = datetime(2027, 3, 1, 0, 0, 5, tzinfo=et_tz).timestamp()

    with World(code_root, dev_db, t0=t_nov30) as w:
        # 1. Seeded from temp copy of tests/fixtures/dev_paper.db (last_withdraw_month="2026-11", cash=50.271, hwm=50.0)
        db = w.open_db("dec1.db", seed_from_dev=True)
        eng, _, _ = w.make_engine(db=db)

        # Nov 30 23:59:59 ET -> no withdrawal
        eng.check_month_end(t_nov30)
        after_nov30 = {"cash": eng.cash("W"), "withdrawn": eng.withdrawn("W"), "hwm": eng.sget("W", "hwm"), "lwm": eng.sget("W", "last_withdraw_month")}

        # Dec 1 00:00:05 ET -> fires ONCE ($0.14)
        w.clock.set(t_dec01_1)
        eng.check_month_end(t_dec01_1)
        after_dec1_first = {"cash": eng.cash("W"), "withdrawn": eng.withdrawn("W"), "hwm": eng.sget("W", "hwm"), "lwm": eng.sget("W", "last_withdraw_month")}

        # Second loop on Dec 1 + simulated restart (new Engine instance on same DB) -> MUST NOT fire again
        w.clock.set(t_dec01_2)
        eng.check_month_end(t_dec01_2)
        eng_restarted, _, _ = w.make_engine(db=db)
        eng_restarted.check_month_end(t_dec01_2 + 60)
        after_dec1_restart = {
            "cash": eng_restarted.cash("W"),
            "withdrawn": eng_restarted.withdrawn("W"),
            "hwm": eng_restarted.sget("W", "hwm"),
            "lwm": eng_restarted.sget("W", "last_withdraw_month"),
            "wd_count": len(db.q("SELECT * FROM withdrawals")),
        }

        # 2. Jan 1: drawdown (cash drops by $5) -> no-profit case (amount=0, HWM unchanged)
        eng_restarted.sset("W", "cash", round(eng_restarted.cash("W") - 5.0, 6))
        w.clock.set(t_jan01)
        eng_restarted.check_month_end(t_jan01)
        after_jan1_noprofit = {"cash": eng_restarted.cash("W"), "withdrawn": eng_restarted.withdrawn("W"), "hwm": eng_restarted.sget("W", "hwm")}

        # 3. Feb 1: recover + gain $10 above old HWM -> HWM ratchets and withdraws 50% of new profit only
        eng_restarted.sset("W", "cash", round(eng_restarted.cash("W") + 15.0, 6))
        w.clock.set(t_feb01)
        eng_restarted.check_month_end(t_feb01)
        after_feb1_ratchet = {"cash": eng_restarted.cash("W"), "withdrawn": eng_restarted.withdrawn("W"), "hwm": eng_restarted.sget("W", "hwm")}

        # 4. Mar 1: capped case (large open position leaves tiny free cash above 10% buffer)
        eng_restarted.sset("W", "cash", 8.0)
        db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','rain_lax','s-cap','e-cap','LA','down','No',?,?,65,0.95,62.0,0.01,0.03,'OPEN')",
            (t_feb01, t_mar01 + 86400),
        )
        w.clock.set(t_mar01)
        eng_restarted.check_month_end(t_mar01)
        after_mar1_capped = {"cash": eng_restarted.cash("W"), "withdrawn": eng_restarted.withdrawn("W"), "hwm": eng_restarted.sget("W", "hwm")}

        return {
            "after_nov30": after_nov30,
            "after_dec1_first": after_dec1_first,
            "after_dec1_restart": after_dec1_restart,
            "after_jan1_noprofit": after_jan1_noprofit,
            "after_feb1_ratchet": after_feb1_ratchet,
            "after_mar1_capped": after_mar1_capped,
            "withdrawals_table": dump_db(db)["withdrawals"],
            "slack": w.slack_posts,
        }


@scenario("d", "d04_open_risk_cap_and_cash_floor")
def s_d04(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.pricing import Book
    from paper.w1 import lst_day_start

    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    with World(code_root, dev_db, t0=now) as w:
        eng, rest, _ = w.make_engine()
        rest.events = {
            35: [weather_event("nyc", day, d0 + 86400, ["53 to 54"], fee_coef=0.11)],
            43: [weather_event("sfo", day, lst_day_start(day, -8) + 86400, ["60 to 61"], fee_coef=0.11)],
            582: [rain_event(day)],
        }
        eng.discover()

        b = eng.cfg.book("W")
        # 1. Seed an expired-but-OPEN weather trade (window_end < now: does NOT count toward 55% cap)
        #    and an expired-but-OPEN rain trade (window_end < now: STILL counts toward 55% cap until settled!)
        eng.sset("W", "cash", 25.0)
        eng.db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','sf_high','old-wx','old-ev-wx','60 to 61','down','No',?,?,10,0.95,10.0,0.01,0.03,'OPEN')",
            (now - 7200, now - 600),
        )
        eng.db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','rain_mdw','old-rain','old-ev-rain','Chicago','up','Yes',?,?,25,0.95,25.0,0.01,0.03,'OPEN')",
            (now - 7200, now - 600),
        )
        # eq = 25 + 10 + 25 = 60.0 -> 55% cap = 33.0. live_cost = 25.0 (rain counts, expired wx does not!) -> room = 8.0 < stake (0.20*60=12.0)
        m_nyc = eng.markets[f"tc-temp-nychigh-{day}-b0"]
        bk_nyc = Book.from_market_data(md(m_nyc["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        entered_reduced = eng.try_enter(b, eng.cfg.sleeve("nyc_high"), 0.20, m_nyc, "down", bk_nyc, now, {"p": 0.004, "note": "cap reduced"})

        # 2. Now live_cost = 25.0 + 7.60 = 32.60, eq = ~60.0, cap = 33.0 -> room = ~0.40 < best_ask 0.95 -> SKIP 0 room
        m_lax = eng.markets[f"raincli-rain-daily-{day}-klax"]
        bk_lax = Book.from_market_data(md(m_lax["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
        entered_zero_room = eng.try_enter(b, eng.cfg.sleeve("rain_lax"), 0.10, m_lax, "down", bk_lax, now, {"p": 0.001, "rule": "R2", "note": "zero room"})

        # 3. 10% cash floor edge on a fresh engine where net fee forces contract count down by 1
        eng_fl, rest_fl, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        rest_fl.events = {35: [weather_event("nyc", day, d0 + 86400, ["53 to 54"], fee_coef=0.11)], 43: []}
        eng_fl.discover()
        # With open_cost=40.0, cash=7.28 -> eq=47.28 -> avail = cents(7.28 - 4.728) = 2.55.
        # At ask 0.85? Use ask 0.90: 2 contracts = 1.80, fee for 2 @ 0.90 = 0.006 (gross 0.02).
        # Set cash so avail == exact cost of 2 contracts (1.80) so 1.80 + 0.006 > 1.80 -> reduces from 2 to 1 contract!
        # Let open_cost = 40.0, want cash - 0.10*(cash + 40.0) = 1.80 => 0.9*cash = 5.80 => cash = 6.444444 -> eq=46.444444 -> avail=cents(6.444444-4.644444)=1.80
        eng_fl.sset("W", "cash", 6.444444)
        eng_fl.db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','sf_high','hold-wx','hold-ev','60 to 61','down','No',?,?,40,0.95,40.0,0.01,0.03,'OPEN')",
            (now - 7200, now - 600),  # expired so 55% cap does not interfere
        )
        m_fl = eng_fl.markets[f"tc-temp-nychigh-{day}-b0"]
        bk_fl = Book.from_market_data(md(m_fl["slug"], [(0.10, 100)], [(0.12, 100)]), now, "rest")  # No ask 0.90
        entered_floor_reduce = eng_fl.try_enter(eng_fl.cfg.book("W"), eng_fl.cfg.sleeve("nyc_high"), 0.20, m_fl, "down", bk_fl, now, {"p": 0.004, "note": "floor reduce"})

        # And when avail == exact cost of 1 contract (0.90), 0.90 + fee > 0.90 -> reduces to 0 -> SKIP no executable depth
        eng_fl2, _, _ = w.make_engine([("rain_enabled = true", "rain_enabled = false")])
        eng_fl2.sset("W", "cash", 5.444444)  # 0.9*5.444444 - 4.0 = 0.90
        eng_fl2.db.x(
            "INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,contracts,vwap,cost,fee,fee_gross,status) "
            "VALUES('W','sf_high','hold-wx','hold-ev','60 to 61','down','No',?,?,40,0.95,40.0,0.01,0.03,'OPEN')",
            (now - 7200, now - 600),
        )
        entered_floor_zero = eng_fl2.try_enter(eng_fl2.cfg.book("W"), eng_fl2.cfg.sleeve("nyc_high"), 0.20, m_fl, "down", bk_fl, now, {"p": 0.004, "note": "floor zero"})

        return {
            "entered_reduced": entered_reduced,
            "entered_zero_room": entered_zero_room,
            "entered_floor_reduce": entered_floor_reduce,
            "entered_floor_zero": entered_floor_zero,
            "db_cap": dump_db(eng.db),
            "db_floor_reduce": dump_db(eng_fl.db),
            "db_floor_zero": dump_db(eng_fl2.db),
            "slack": w.slack_posts,
        }


# ------------------------------------------------------------------ (e) Config validation negatives & safety guards
@scenario("e", "e01_config_validation_and_safety_guards")
def s_e01(code_root: Path, dev_db: Path) -> dict[str, Any]:
    from paper.config import ALLOWED_KINDS, ALLOWED_SERIES, RAIN_STATIONS, load_config
    from paper.live_stub import LiveBroker, LiveTradingDisabled
    from paper.rest import ALLOWED_HOSTS, FORBIDDEN_PATH_PARTS, RestClient

    with World(code_root, dev_db) as w:
        negatives: dict[str, str] = {}

        def expect_err(name: str, reps: list[tuple[str, str]]) -> None:
            p = w.write_config(f"bad_{name}.toml", reps)
            try:
                load_config(p)
                negatives[name] = "DID_NOT_RAISE"
            except Exception as exc:
                negatives[name] = f"{type(exc).__name__}: {exc}"

        expect_err("mode_live", [('mode = "paper"', 'mode = "live"')])
        expect_err("live_trading_true", [("live_trading = false", "live_trading = true")])
        expect_err("banned_series_wti", [("series_ids = [43]", "series_ids = [901]")])
        expect_err("banned_series_btc", [("series_ids = [35]", "series_ids = [999]")])
        expect_err("banned_kind", [('kind = "weather_high"', 'kind = "crypto"')])
        expect_err("miami_station", [('station = "KMDW"', 'station = "KMIA"')])
        expect_err("bad_rain_rule", [('rules = ["r1"]', 'rules = ["r3"]')])
        expect_err("r2_p_model_gt_pmax", [("r2_p_model = 0.00097", "r2_p_model = 0.05")])
        expect_err("weather_yes_side", [('sides = ["no"]', 'sides = ["yes"]')])
        expect_err("weather_no_station", [('station = "KSFO"', 'station = ""')])
        expect_err("weather_bad_rule", [('rule = "w1"', 'rule = "w2"')])
        expect_err("unknown_sleeve", [("sf_high = 0.20", "bogus_sleeve = 0.20")])
        expect_err("cash_buffer_low", [("cash_buffer_pct = 0.10", "cash_buffer_pct = 0.05")])
        expect_err("core_plus_buf_gt_1", [("sf_high = 0.20, nyc_high = 0.20", "sf_high = 0.50, nyc_high = 0.50")])
        expect_err("rain_alloc_gt_10", [("rain_lax = 0.10", "rain_lax = 0.15")])
        expect_err("rain_without_cap", [("open_risk_cap_pct = 0.55", "# open_risk_cap_pct removed")])
        expect_err("no_books", [('[[books]]\nid = "W"', '[unused_books]\nid = "W"')])

        # Layer 2 Engine.allowed checks
        eng, _, _ = w.make_engine()
        s_wx = eng.cfg.sleeve("nyc_high")
        s_rain = eng.cfg.sleeve("rain_lax")
        allowed_checks = {
            "wx_ok": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26", "title": "NYC high", "category": "climate"},
                                 {"_series_id": 35, "slug": "tc-temp-nychigh-2026-11-26-gte53lt54f", "title": "53 to 54"}),
            "bad_series": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26"}, {"_series_id": 901, "slug": "x", "title": "53 to 54"}),
            "bad_category": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26", "category": "finance"}, {"_series_id": 35, "slug": "x", "title": "53 to 54"}),
            "kw_wti": eng.allowed(s_wx, {"slug": "wti-crude-2026-11-26"}, {"_series_id": 35, "slug": "wti-crude", "title": "53 to 54"}),
            "kw_gold": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26", "title": "Gold price"}, {"_series_id": 35, "slug": "x", "title": "53 to 54"}),
            "kw_fed": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26", "title": "Fed rate"}, {"_series_id": 35, "slug": "x", "title": "53 to 54"}),
            "wx_bad_bin": eng.allowed(s_wx, {"slug": "temp-nychigh-2026-11-26"}, {"_series_id": 35, "slug": "x", "title": "not a bin"}),
            "wx_no_date": eng.allowed(s_wx, {"slug": "temp-nychigh-nodate"}, {"_series_id": 35, "slug": "x", "title": "53 to 54"}),
            "rain_ok": eng.allowed(s_rain, {"slug": "rain-daily-2026-11-26", "category": "climate"},
                                   {"_series_id": 582, "slug": "raincli-rain-daily-2026-11-26-klax", "title": "LA"}),
            "rain_legacy_rainc": eng.allowed(s_rain, {"slug": "rain-daily-2026-11-26", "category": "climate"},
                                             {"_series_id": 582, "slug": "rainc-rain-daily-2026-11-26-klax", "title": "LA"}),
            "rain_no_date": eng.allowed(s_rain, {"slug": "rain-daily-nodate", "category": "climate"},
                                        {"_series_id": 582, "slug": "raincli-rain-daily-klax", "title": "LA"}),
        }

        # REST safety guards
        rest_checks: dict[str, Any] = {
            "allowed_hosts": list(ALLOWED_HOSTS),
            "forbidden_parts": list(FORBIDDEN_PATH_PARTS),
        }
        try:
            RestClient("https://evil.example.com")
            rest_checks["bad_host"] = "DID_NOT_RAISE"
        except Exception as exc:
            rest_checks["bad_host"] = f"{type(exc).__name__}: {exc}"

        rc = RestClient("https://gateway.polymarket.us")
        rest_checks["has_write_methods"] = any(hasattr(rc, m) for m in ("post", "put", "delete", "patch", "create_order", "place_order"))
        for part in FORBIDDEN_PATH_PARTS:
            path = f"/v1{part}/test"
            try:
                rc.get(path)
                rest_checks[f"path_{part}"] = "DID_NOT_RAISE"
            except Exception as exc:
                rest_checks[f"path_{part}"] = f"{type(exc).__name__}: {exc}"

        # Live stub checks
        stub_checks: dict[str, str] = {}
        lb_off = LiveBroker({"general": {"live_trading": False}})
        try:
            lb_off.buy("s", "up", 1, 0.95)
        except LiveTradingDisabled as exc:
            stub_checks["cfg_false"] = f"{type(exc).__name__}: {exc}"

        lb_on = LiveBroker({"general": {"live_trading": True}})
        try:
            lb_on.buy("s", "up", 1, 0.95)
        except LiveTradingDisabled as exc:
            stub_checks["env_false"] = f"{type(exc).__name__}: {exc}"

        with mock.patch.dict(os.environ, {"LIVE_TRADING": "true"}):
            for meth, args in [("buy", ("s", "up", 1, 0.95)), ("cancel", ("id",)), ("modify", ("id",))]:
                try:
                    getattr(lb_on, meth)(*args)
                except NotImplementedError as exc:
                    stub_checks[f"both_true_{meth}"] = f"{type(exc).__name__}: {exc}"

        return {
            "constants": {
                "ALLOWED_SERIES": {str(k): v for k, v in sorted(ALLOWED_SERIES.items())},
                "ALLOWED_KINDS": sorted(ALLOWED_KINDS),
                "RAIN_STATIONS": sorted(RAIN_STATIONS),
            },
            "config_negatives": negatives,
            "allowed_checks": allowed_checks,
            "rest_checks": rest_checks,
            "stub_checks": stub_checks,
        }


# ====================================================================== Runner
def run_all(code_root: Path, dev_db: Path, out_dir: Path, names: list[str] | None = None) -> dict[str, Any]:
    code_root = code_root.resolve()
    dev_db = dev_db.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Ensure code_root is FIRST on sys.path and no other project root shadows it.
    sys.path.insert(0, str(code_root))

    import requests

    with ExitStack() as net_stack:
        net_stack.enter_context(mock.patch.object(requests.Session, "request", side_effect=_block_network))
        net_stack.enter_context(mock.patch.object(requests.Session, "send", side_effect=_block_network))
        net_stack.enter_context(mock.patch.object(requests, "request", side_effect=_block_network))
        net_stack.enter_context(mock.patch.object(requests, "get", side_effect=_block_network))
        net_stack.enter_context(mock.patch.object(requests, "post", side_effect=_block_network))
        net_stack.enter_context(mock.patch.object(urllib.request, "urlopen", side_effect=_block_network))

        import paper

        imported = Path(paper.__file__).resolve()
        if not imported.is_relative_to(code_root):
            raise RuntimeError(f"Imported paper from {imported}, expected under {code_root}")

        selected = list(SCENARIOS.keys()) if not names else names
        manifest: dict[str, Any] = {"scenarios": {}}
        for name in selected:
            category, fn = SCENARIOS[name]
            result = fn(code_root, dev_db)
            out_path = out_dir / f"{name}.json"
            out_path.write_text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            manifest["scenarios"][name] = {"category": category, "file": out_path.name}
        (out_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--code-root", required=True, type=Path)
    ap.add_argument("--dev-db", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--scenarios", default="", help="comma-separated scenario names (default: all)")
    args = ap.parse_args()
    names = [s.strip() for s in args.scenarios.split(",") if s.strip()] or None
    manifest = run_all(args.code_root, args.dev_db, args.out, names=names)
    print(f"Ran {len(manifest['scenarios'])} parity scenarios against {args.code_root.resolve()} -> {args.out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
