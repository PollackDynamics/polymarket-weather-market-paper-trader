"""Focused offline tests for the 12 preserved-quirk fixes (Run E).

Hard rules enforced:
- Offline only (no HTTP, no Slack, no schtasks/taskkill for real).
- Never modifies tests/fixtures/dev_paper.db, data/paper.db, or the main bot folder.
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

for _v in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
    os.environ.pop(_v, None)

from paper.config import CONFIG_PATH, load_config  # noqa: E402
from paper.db import DB  # noqa: E402
from paper.engine import Engine  # noqa: E402
from paper.pricing import Book, effective_rebate, taker_fee  # noqa: E402
from paper.rain import parse_p  # noqa: E402
from paper.w1 import lst_day_start  # noqa: E402


# --------------------------------------------------------------------------- shared test helpers
class _FakeRest:
    def __init__(self) -> None:
        self.request_count = 0
        self.books: dict[str, Any] = {}
        self.settle: dict[str, float | None] = {}
        self.mk: dict[str, Any] = {}
        self.events: dict[int, list[dict]] = {}

    def book(self, slug: str) -> Any:
        self.request_count += 1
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


class _FakeStream:
    def __init__(self, enabled: bool = False, connected: bool = False) -> None:
        self.enabled = enabled
        self.connected = connected
        self.subscribed: set[str] = set()
        self.consecutive_failures = 0
        self.last_error = ""
        self.ws_books: dict[str, Book] = {}

    def fresh_book(self, slug: str) -> Book | None:
        return self.ws_books.get(slug)

    def set_desired(self, slugs: set[str]) -> None:
        self.subscribed = set(slugs)


class _FakeMos:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], tuple[float | None, list[dict]]] = {}

    def latest(self, st: str, model: str) -> tuple[float | None, list[dict]]:
        return self.data[(st, model)]


class _FakeNws:
    def __init__(self) -> None:
        self.rec: dict[str, dict] = {}

    def hourly(self, st: str, lat: float, lon: float) -> dict:
        return self.rec[st]


class _FakeRainCli:
    def __init__(self) -> None:
        self.rec: dict[tuple[str, str], dict | None] = {}

    def final(self, st: str, loc: str, day: str, tz: str, now: float | None = None) -> dict | None:
        return self.rec.get((st, day))


def _md(slug: str, bids: list[tuple[float, float]], offers: list[tuple[float, float]], state: str = "MARKET_STATE_OPEN") -> dict:
    fmt = lambda lv: [{"px": {"value": str(p)}, "qty": str(q)} for p, q in lv]
    return {"marketSlug": slug, "bids": fmt(bids), "offers": fmt(offers), "state": state}


def _make_engine(tmp_path: Path, rain_enabled: bool = True) -> tuple[Engine, _FakeRest, _FakeStream]:
    cfg_text = CONFIG_PATH.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace("old_bot_guard = true", "old_bot_guard = false")
    if not rain_enabled:
        cfg_text = cfg_text.replace("rain_enabled = true", "rain_enabled = false")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)
    rest = _FakeRest()
    stream = _FakeStream()
    eng = Engine(cfg, DB(tmp_path / "test.db"), rest, stream, dry_slack=True)
    eng.metar.last_fetch = 9e9
    eng.rain_metar.last_fetch = 9e9
    eng.mos = _FakeMos()
    eng.nws_hourly = _FakeNws()
    eng.rain_cli = _FakeRainCli()
    return eng, rest, stream


def _rain_ob(ts: float, raw: str, tmpf: float | None) -> tuple[int, dict]:
    return int(ts), {"metar": raw, "p": parse_p(raw), "tmpf": tmpf}


# =========================================================================== Quirk #1: Rebate EV
def test_quirk1_effective_rebate_and_taker_fee() -> None:
    fees = {"taker_theta": 0.095, "api_taker_rebate": 0.70, "rebate_until": "2026-12-31"}
    assert effective_rebate(fees, date(2026, 12, 31)) == 0.70
    assert effective_rebate(fees, date(2027, 1, 1)) == 0.0
    g_pre, n_pre = taker_fee([(0.95, 100)], fees, date(2026, 12, 31), 0.095)
    g_post, n_post = taker_fee([(0.95, 100)], fees, date(2027, 1, 1), 0.095)
    assert g_pre == g_post == 0.45
    assert n_pre == pytest.approx(0.135)
    assert n_post == pytest.approx(0.45)


def test_quirk1_w1_and_rain_ev_rebate_sunset(tmp_path: Path) -> None:
    eng, rest, _ = _make_engine(tmp_path, rain_enabled=True)
    s_nyc = eng.cfg.sleeve("nyc_high")
    s_lax = eng.cfg.sleeve("rain_lax")
    assert s_nyc is not None and s_lax is not None

    # --- W1: compare EV on 2026-12-31 vs 2027-01-01 at identical ask=0.96, theta=0.11 ---
    ask = 0.96
    theta = 0.11
    rebate_term = 0.70 * theta * ask * (1 - ask)
    evs: dict[str, float] = {}
    for day in ("2026-12-31", "2027-01-01"):
        d0 = lst_day_start(day, -5)
        now = d0 + 15 * 3600
        eng.metar.obs["KNYC"] = {int(d0 + 14 * 3600): 50, int(d0 + 14.8 * 3600): 48}
        slug = f"tc-temp-nychigh-{day}-b4"
        mkt = {
            "slug": slug,
            "event_slug": f"temp-nychigh-{day}",
            "sleeve": "nyc_high",
            "title": "54 to 55",
            "fee_coef": theta,
            "status": "MARKET_STATUS_OPEN",
            "window_start": d0 + 10 * 3600,
            "window_end": d0 + 86400,
        }
        rest.books[slug] = _md(slug, [(round(1 - ask, 4), 100)], [(round(1 - ask + 0.02, 4), 100)])
        eng.book_cache.clear()
        res = eng.evaluate_event(s_nyc, mkt["event_slug"], [mkt], now)
        assert res["status"] == "signal"
        evs[day] = res["rows"][0]["ev"]
        p = res["rows"][0]["p"]
        if day == "2026-12-31":
            assert evs[day] == pytest.approx((1 - p) - ask - theta * ask * (1 - ask) * 0.30, abs=1e-12)
        else:
            assert evs[day] == pytest.approx((1 - p) - ask - theta * ask * (1 - ask), abs=1e-12)
    assert evs["2026-12-31"] - evs["2027-01-01"] == pytest.approx(rebate_term, abs=1e-12)

    # --- W1 97c boundary candidate: +EV only because of rebate -> accepted Dec 31, rejected Jan 1 ---
    boundary_ask = 0.97
    boundary_theta = 0.90  # 0.90*0.97*0.03 = 0.02619; rebated = 0.007857; with p=0.00633 -> +0.0158 vs -0.0025
    boundary_statuses: dict[str, str] = {}
    for day in ("2026-12-31", "2027-01-01"):
        d0 = lst_day_start(day, -5)
        now = d0 + 15 * 3600
        eng.metar.obs["KNYC"] = {int(d0 + 14 * 3600): 50, int(d0 + 14.8 * 3600): 48}
        slug = f"tc-temp-nychigh-{day}-b97"
        mkt = {
            "slug": slug,
            "event_slug": f"temp-nychigh-{day}",
            "sleeve": "nyc_high",
            "title": "54 to 55",
            "fee_coef": boundary_theta,
            "status": "MARKET_STATUS_OPEN",
            "window_start": d0 + 10 * 3600,
            "window_end": d0 + 86400,
        }
        rest.books[slug] = _md(slug, [(round(1 - boundary_ask, 4), 100)], [(round(1 - boundary_ask + 0.01, 4), 100)])
        eng.book_cache.clear()
        res = eng.evaluate_event(s_nyc, mkt["event_slug"], [mkt], now)
        boundary_statuses[day] = res["status"]
    assert boundary_statuses["2026-12-31"] == "signal"
    assert boundary_statuses["2027-01-01"] == "no_price"

    # --- Rain R1 & R2: EV drops by exact rebate term on 2027-01-01; 97c boundary rejected on 2027-01-01 ---
    r1_evs: dict[str, float] = {}
    r1_boundary: dict[str, str] = {}
    for day, prev_day in (("2026-12-31", "2026-12-30"), ("2027-01-01", "2026-12-31")):
        d0 = lst_day_start(day, -8)
        now = d0 + 14 * 3600  # 2 PM PST = 5 PM ET -> same ET date as climate day
        eng.rain_metar.obs["KLAX"] = dict([
            _rain_ob(d0 + 3060, "KLAX 0051Z -RA RMK AO2 SLP1 P0005", 55),
            _rain_ob(d0 + 6660, "KLAX 0151Z -RA RMK AO2 SLP1 P0004", 55),
            _rain_ob(d0 + 13 * 3600 + 2400, "KLAX 1340Z OVC020 RMK AO2 SLP1", 55),
        ])
        eng.rain_cli.rec[("KLAX", prev_day)] = {"precip": 0.0, "product": "CLI"}
        slug = f"raincli-rain-daily-{day}-klax"
        mkt = {
            "slug": slug,
            "event_slug": f"rain-daily-{day}",
            "sleeve": "rain_lax",
            "title": "Los Angeles",
            "fee_coef": theta,
            "status": "MARKET_STATUS_OPEN",
            "window_start": d0,
            "window_end": d0 + 86400,
        }
        rest.books[slug] = _md(slug, [(0.94, 100)], [(ask, 100)])
        eng.book_cache.clear()
        res = eng.evaluate_event(s_lax, mkt["event_slug"], [mkt], now)
        assert res["status"] == "signal"
        r1_evs[day] = res["rain"]["ev"]

        # 97c boundary on R1 (r1_p_fail=0.005 -> 1-0.005-0.97 = 0.025; fee=0.02619 vs rebated 0.007857)
        mkt_b = dict(mkt, fee_coef=boundary_theta)
        rest.books[slug] = _md(slug, [(0.95, 100)], [(boundary_ask, 100)])
        eng.book_cache.clear()
        res_b = eng.evaluate_event(s_lax, mkt_b["event_slug"], [mkt_b], now)
        r1_boundary[day] = res_b["status"]

    assert r1_evs["2026-12-31"] - r1_evs["2027-01-01"] == pytest.approx(rebate_term, abs=1e-12)
    assert r1_boundary["2026-12-31"] == "signal"
    assert r1_boundary["2027-01-01"] == "no_price"

    # R2 dry-day No check
    r2_evs: dict[str, float] = {}
    for day in ("2026-12-31", "2027-01-01"):
        d0 = lst_day_start(day, -8)
        now = d0 + 13 * 3600  # 1 PM PST = 4 PM ET -> same ET date
        dry = "K{st} {hh:02d}53Z 25008KT 10SM FEW040 18/09 A3001 RMK AO2 SLP160"
        eng.rain_metar.obs = {
            st: dict(_rain_ob(d0 + h * 3600 + 3180, dry.format(st=st, hh=h), 64) for h in range(0, 13))
            for st in ["KLAX", "KSMO", "KHHR", "KLGB"]
        }
        lamp_rt = now - 3600
        eng.mos.data[("KLAX", "LAV")] = (lamp_rt, [{"_ft": lamp_rt + h * 3600, "ppo": 0.0} for h in range(1, 30)])
        eng.mos.data[("KLAX", "NBS")] = (now - 3600, [{"_ft": now + h * 6 * 3600, "p06": 0.0} for h in range(0, 5)])
        eng.nws_hourly.rec["KLAX"] = {
            "update_ts": now - 1800,
            "periods": [(now - 1800, d0 + 86400 + 3600, 0.0)],
        }
        slug = f"raincli-rain-daily-{day}-klax"
        mkt = {
            "slug": slug,
            "event_slug": f"rain-daily-{day}",
            "sleeve": "rain_lax",
            "title": "Los Angeles",
            "fee_coef": theta,
            "status": "MARKET_STATUS_OPEN",
            "window_start": d0,
            "window_end": d0 + 86400,
        }
        rest.books[slug] = _md(slug, [(round(1 - ask, 4), 100)], [(round(1 - ask + 0.02, 4), 100)])
        eng.book_cache.clear()
        res = eng.evaluate_event(s_lax, mkt["event_slug"], [mkt], now)
        assert res["status"] == "signal"
        r2_evs[day] = res["rain"]["ev"]
    assert r2_evs["2026-12-31"] - r2_evs["2027-01-01"] == pytest.approx(rebate_term, abs=1e-12)


# =========================================================================== Quirk #2: rest-confirm EV
def test_quirk2_rest_confirm_ev_w1_both_outcomes(tmp_path: Path) -> None:
    eng, rest, stream = _make_engine(tmp_path, rain_enabled=False)
    day = "2027-01-01"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600
    eng.metar.obs["KNYC"] = {int(d0 + 14 * 3600): 50, int(d0 + 14.8 * 3600): 48}
    slug = f"tc-temp-nychigh-{day}-b4"
    mkt = {
        "slug": slug,
        "event_slug": f"temp-nychigh-{day}",
        "sleeve": "nyc_high",
        "series_id": 35,
        "market_id": "1004",
        "question": "Highest temperature in NYC",
        "title": "54 to 55",
        "category": "climate",
        "fee_coef": 0.90,
        "status": "MARKET_STATUS_OPEN",
        "window_start": d0 + 10 * 3600,
        "window_end": d0 + 86400,
    }
    eng.db.upsert_market(mkt)
    eng.markets[slug] = mkt

    # WS quote: No ask 94c (+EV on 2027-01-01 without rebate)
    stream.ws_books[slug] = Book.from_market_data(_md(slug, [(0.06, 100)], [(0.08, 100)]), now, "ws")

    # Outcome 1: REST confirm moves ask to 97c (still in band, but EV <= 0) -> no trade, WAIT signal logged
    rest.books[slug] = _md(slug, [(0.03, 100)], [(0.05, 100)])
    eng.evaluate_entries(now)
    assert eng.db.open_trades("W") == []
    sigs = eng.db.q("SELECT * FROM signals WHERE slug=? ORDER BY id", (slug,))
    assert len(sigs) == 1
    assert sigs[0]["action"] == "WAIT"
    assert sigs[0]["reason"] == "rest-confirm: EV <= 0 at 97c"
    assert sigs[0]["book_source"] == "rest-confirm"
    assert sigs[0]["best_ask"] == pytest.approx(0.97)

    # Outcome 2: REST confirm moves ask to 95c (+EV) -> enters trade at confirmed ask
    rest.books[slug] = _md(slug, [(0.05, 100)], [(0.07, 100)])
    eng.evaluate_entries(now + 10)
    ot = eng.db.open_trades("W")
    assert len(ot) == 1
    assert ot[0]["book_source"] == "rest-confirm"
    assert ot[0]["vwap"] == pytest.approx(0.95)


def test_quirk2_rest_confirm_ev_rain_r1_and_r2(tmp_path: Path) -> None:
    eng, rest, stream = _make_engine(tmp_path, rain_enabled=True)
    day, prev_day = "2027-01-01", "2026-12-31"

    # --- R1 (KLAX): WS Yes ask 94c (+EV); confirm 97c (EV<=0) blocked; confirm 95c (+EV) enters ---
    d0_lax = lst_day_start(day, -8)
    now_lax = d0_lax + 14 * 3600
    eng.rain_metar.obs["KLAX"] = dict([
        _rain_ob(d0_lax + 3060, "KLAX 0051Z -RA RMK AO2 SLP1 P0005", 55),
        _rain_ob(d0_lax + 6660, "KLAX 0151Z -RA RMK AO2 SLP1 P0004", 55),
        _rain_ob(d0_lax + 13 * 3600 + 2400, "KLAX 1340Z OVC020 RMK AO2 SLP1", 55),
    ])
    eng.rain_cli.rec[("KLAX", prev_day)] = {"precip": 0.0, "product": "CLI"}
    slug_lax = f"raincli-rain-daily-{day}-klax"
    mkt_lax = {
        "slug": slug_lax,
        "event_slug": f"rain-daily-{day}",
        "sleeve": "rain_lax",
        "series_id": 582,
        "market_id": "2001",
        "question": "Where will it rain?",
        "title": "Los Angeles",
        "category": "climate",
        "fee_coef": 0.90,
        "status": "MARKET_STATUS_OPEN",
        "window_start": d0_lax,
        "window_end": d0_lax + 86400,
    }
    eng.db.upsert_market(mkt_lax)
    eng.markets[slug_lax] = mkt_lax
    stream.ws_books[slug_lax] = Book.from_market_data(_md(slug_lax, [(0.92, 100)], [(0.94, 100)]), now_lax, "ws")

    rest.books[slug_lax] = _md(slug_lax, [(0.95, 100)], [(0.97, 100)])
    eng.evaluate_entries(now_lax)
    assert [t for t in eng.db.open_trades("W") if t["sleeve"] == "rain_lax"] == []
    sig_r1 = eng.db.q("SELECT * FROM signals WHERE slug=? AND action='WAIT'", (slug_lax,))
    assert len(sig_r1) == 1 and sig_r1[0]["reason"] == "rest-confirm: EV <= 0 at 97c"

    rest.books[slug_lax] = _md(slug_lax, [(0.93, 100)], [(0.95, 100)])
    eng.evaluate_entries(now_lax + 5)
    ot_r1 = [t for t in eng.db.open_trades("W") if t["sleeve"] == "rain_lax"]
    assert len(ot_r1) == 1 and ot_r1[0]["vwap"] == pytest.approx(0.95) and ot_r1[0]["book_source"] == "rest-confirm"

    # --- R2 (KPHL): WS No ask 94c (+EV with theta=0.95); confirm 97c (EV<=0) blocked; confirm 94c (+EV) enters ---
    d0_phl = lst_day_start(day, -5)
    now_phl = d0_phl + 13 * 3600
    dry = "K{st} {hh:02d}53Z 25008KT 10SM FEW040 18/09 A3001 RMK AO2 SLP160"
    for st in ("KPHL", "KPNE", "KILG", "KTTN"):
        eng.rain_metar.obs[st] = dict(_rain_ob(d0_phl + h * 3600 + 3180, dry.format(st=st, hh=h), 64) for h in range(0, 13))
    lamp_rt = now_phl - 3600
    eng.mos.data[("KPHL", "LAV")] = (lamp_rt, [{"_ft": lamp_rt + h * 3600, "ppo": 0.0} for h in range(1, 30)])
    eng.mos.data[("KPHL", "NBS")] = (now_phl - 3600, [{"_ft": now_phl + h * 6 * 3600, "p06": 0.0} for h in range(0, 5)])
    eng.nws_hourly.rec["KPHL"] = {
        "update_ts": now_phl - 1800,
        "periods": [(now_phl - 1800, d0_phl + 86400 + 3600, 0.0)],
    }
    slug_phl = f"raincli-rain-daily-{day}-kphl"
    mkt_phl = {
        "slug": slug_phl,
        "event_slug": f"rain-daily-{day}",
        "sleeve": "rain_phl",
        "series_id": 582,
        "market_id": "2002",
        "question": "Where will it rain?",
        "title": "Philadelphia",
        "category": "climate",
        "fee_coef": 0.95,
        "status": "MARKET_STATUS_OPEN",
        "window_start": d0_phl,
        "window_end": d0_phl + 86400,
    }
    eng.db.upsert_market(mkt_phl)
    eng.markets[slug_phl] = mkt_phl
    stream.ws_books[slug_phl] = Book.from_market_data(_md(slug_phl, [(0.06, 100)], [(0.08, 100)]), now_phl, "ws")

    rest.books[slug_phl] = _md(slug_phl, [(0.03, 100)], [(0.05, 100)])
    eng.evaluate_entries(now_phl)
    assert [t for t in eng.db.open_trades("W") if t["sleeve"] == "rain_phl"] == []
    sig_r2 = eng.db.q("SELECT * FROM signals WHERE slug=? AND action='WAIT'", (slug_phl,))
    assert len(sig_r2) == 1 and sig_r2[0]["reason"] == "rest-confirm: EV <= 0 at 97c"

    rest.books[slug_phl] = _md(slug_phl, [(0.06, 100)], [(0.08, 100)])
    eng.evaluate_entries(now_phl + 5)
    ot_r2 = [t for t in eng.db.open_trades("W") if t["sleeve"] == "rain_phl"]
    assert len(ot_r2) == 1 and ot_r2[0]["vwap"] == pytest.approx(0.94) and ot_r2[0]["book_source"] == "rest-confirm"


# =========================================================================== Quirk #3: KNYC=n/a
def test_quirk3_heartbeat_metar_none_prints_na(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import json as _json
    import logging as _logging

    eng, _, _ = _make_engine(tmp_path, rain_enabled=False)
    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 60  # right after midnight: no usable obs
    eng.metar.obs = {"KNYC": {}, "KSFO": {}}
    hb_path = tmp_path / "heartbeat.json"
    from paper import telemetry

    with caplog.at_level(_logging.INFO, logger="paper.engine"):
        telemetry.heartbeat(eng, now, heartbeat_path=hb_path)

    hb = _json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb["metar"]["KNYC"]["running_max_f"] is None
    assert hb["metar"]["KSFO"]["running_max_f"] is None
    hb_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("heartbeat ")]
    assert len(hb_lines) == 1
    assert "metar KSFO=n/a KNYC=n/a" in hb_lines[0]
    assert "NoneF" not in hb_lines[0]

    # 0F must still format as 0F, not n/a
    caplog.clear()
    eng.metar.obs["KNYC"] = {int(d0 + 60): 0}
    eng.last_heartbeat = 0.0
    with caplog.at_level(_logging.INFO, logger="paper.engine"):
        telemetry.heartbeat(eng, d0 + 1800, heartbeat_path=hb_path)
    hb_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("heartbeat ")]
    assert "KNYC=0F" in hb_lines[0] and "KSFO=n/a" in hb_lines[0]


# =========================================================================== Quirk #4: age_min truthiness
def test_quirk4_heartbeat_rain_age_min_zero(tmp_path: Path) -> None:
    import json as _json
    from paper import telemetry

    eng, _, _ = _make_engine(tmp_path, rain_enabled=True)
    day = "2026-11-27"
    d0 = lst_day_start(day, -8)
    now = d0 + 13 * 3600
    eng.rain_metar.lag_sec = 0
    eng.rain_metar.obs = {
        "KLAX": dict([_rain_ob(now, "KLAX 2100Z 25008KT 10SM FEW040 18/09 A3001 RMK AO2 SLP160", 64)]),
    }
    hb_path = tmp_path / "heartbeat.json"
    telemetry.heartbeat(eng, now, heartbeat_path=hb_path)
    hb = _json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb["rain"]["rain_lax"]["metar_age_min"] == 0.0
    assert hb["rain"]["rain_sfo"]["metar_age_min"] is None


# =========================================================================== Quirk #5: TRACE in completed
def test_quirk5_trace_not_added_to_in_day_total() -> None:
    from paper.rain import TRACE, in_day_total, in_day_track, r1_trigger, wet_any

    d0 = 1_800_000_000.0
    # 100 routine trace reports (P0000 = 0.0001) must stay at 0.00 and never trigger R1
    rows = [
        {
            "ts": d0 + (i + 1) * 600,
            "metar": f"KNYC 010051Z -RA OVC010 RMK AO2 SLP160 P0000",
            "p": TRACE,
            "tmpf": 50.0,
        }
        for i in range(100)
    ]
    assert in_day_total(rows, d0) == 0.0
    assert all(tot == 0.0 for _, tot, _ in in_day_track(rows, d0))
    assert r1_trigger(rows, d0, min_amt=0.01) is None

    # parse_p and wet_any still treat P0000 as trace / wet
    raw_trace = "KNYC 010051Z 10SM OVC010 RMK AO2 SLP160 P0000"
    assert parse_p(raw_trace) == TRACE
    assert wet_any(raw_trace) is True

    # Real measurable rain (0.01 in) after trace reports still triggers R1 cleanly
    rows_meas = rows[:5] + [
        {"ts": d0 + 4000, "metar": "KNYC 010151Z -RA OVC010 RMK AO2 SLP160 P0001", "p": 0.01, "tmpf": 50.0}
    ]
    assert in_day_total(rows_meas, d0) == 0.01
    trig = r1_trigger(rows_meas, d0, min_amt=0.01)
    assert trig is not None and trig[1] == 0.01


# =========================================================================== Quirk #6: Budget incl. net fee
def test_quirk6_try_enter_budget_includes_net_fee(tmp_path: Path) -> None:
    eng, _, _ = _make_engine(tmp_path, rain_enabled=False)
    b = eng.cfg.book("W")
    s_nyc = eng.cfg.sleeve("nyc_high")
    assert b is not None and s_nyc is not None

    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600

    # Case 1: exact stake boundary (eq=47.50 -> stake=9.50, avail=42.75 >> stake).
    # At ask=0.95, 10 contracts cost $9.50 exactly, plus net fee $0.015 -> $9.515 > $9.50 -> drops to 9.
    eng.sset("W", "cash", 47.50)
    m1 = {
        "slug": f"tc-temp-nychigh-{day}-b1",
        "event_slug": f"temp-nychigh-{day}",
        "sleeve": "nyc_high",
        "title": "54 to 55",
        "question": "Highest temperature in NYC",
        "fee_coef": 0.095,
        "window_end": d0 + 86400,
    }
    bk1 = Book.from_market_data(_md(m1["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
    assert eng.try_enter(b, s_nyc, 0.20, m1, "down", bk1, now, {"p": 0.004, "note": "stake-edge"})
    t1 = eng.db.q("SELECT * FROM trades ORDER BY id DESC LIMIT 1")[0]
    assert t1["contracts"] == 9
    assert t1["cost"] + t1["fee"] <= t1["stake"] + 1e-9

    # Case 2: exact open-risk cap room boundary.
    # Start fresh book with eq=100.0 (cap 55% = $55.00), existing open cost = $50.25 -> room = $4.75 (< stake $20.00).
    # Cash = $49.75 -> avail = $49.75 - $10.00 = $39.75 >> $4.75, so budget = room = $4.75.
    # At ask=0.95, 5 contracts cost $4.75 + net fee $0.006 -> $4.756 > $4.75 -> drops to 4.
    cap_dir = tmp_path / "cap_case"
    cap_dir.mkdir()
    eng2, _, _ = _make_engine(cap_dir, rain_enabled=False)
    b2 = eng2.cfg.book("W")
    s_sf = eng2.cfg.sleeve("sf_high")
    assert b2 is not None and s_sf is not None
    eng2.db.x(
        """INSERT INTO trades(book,sleeve,slug,event_slug,title,side,side_label,entry_ts,window_end,
           contracts,vwap,best_ask,cost,fee,fee_gross,fee_coef,levels,stake,equity_at_entry,book_source,status)
           VALUES('W','nyc_high','dummy','ev-dummy','50 to 51','down','No',?,?,50,0.95,0.95,50.25,0.0,0.0,0.095,'[]',50.25,100.0,'rest','OPEN')""",
        (now - 60, d0 + 86400),
    )
    eng2.sset("W", "cash", 49.75)  # equity = 49.75 + 50.25 = 100.00; cap 55% = 55.00; room = 4.75
    m2 = {
        "slug": f"tc-temp-sfohigh-{day}-b1",
        "event_slug": f"temp-sfohigh-{day}",
        "sleeve": "sf_high",
        "title": "60 to 61",
        "question": "Highest temperature in SF",
        "fee_coef": 0.11,
        "window_end": d0 + 86400,
    }
    bk2 = Book.from_market_data(_md(m2["slug"], [(0.05, 100)], [(0.07, 100)]), now, "rest")
    assert eng2.try_enter(b2, s_sf, 0.20, m2, "down", bk2, now, {"p": 0.004, "note": "cap-edge"})
    t2 = eng2.db.q("SELECT * FROM trades WHERE sleeve='sf_high'")[0]
    assert t2["contracts"] == 4
    assert t2["cost"] + t2["fee"] <= 4.75 + 1e-9


# =========================================================================== Quirk #7: Oil/gas sentence
def test_quirk7_fresh_start_slack_no_oil_gas_sentence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import run_paper
    from paper import slack as paper_slack

    eng, _, _ = _make_engine(tmp_path, rain_enabled=True)
    assert eng.fresh is True
    eng.stream.start = lambda: None  # type: ignore[method-assign]
    eng.stream.stop = lambda: None  # type: ignore[method-assign]
    eng.run = lambda max_seconds=None: None  # type: ignore[method-assign]

    posted: list[str] = []

    class _FakeLock:
        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            pass

    monkeypatch.setattr(run_paper, "setup_logging", lambda console=False: __import__("logging").getLogger("paper"))
    monkeypatch.setattr(run_paper, "load_config", lambda: eng.cfg)
    monkeypatch.setattr(run_paper, "InstanceLock", _FakeLock)
    monkeypatch.setattr(run_paper, "HEARTBEAT_PATH", tmp_path / "hb.json")
    monkeypatch.setattr(run_paper, "build", lambda console=False: eng)
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (posted.append(text), True)[1])

    rc = run_paper.cmd_run(minutes=None, console=False)
    assert rc == 0
    assert len(posted) == 1
    expected = (
        ":rocket: Paper bot v3 started with a fresh $50 paper book (PAPER ONLY, no real "
        "orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. "
        "Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. "
        "Same-day halt after a loss; half-HWM monthly withdrawals."
    )
    assert posted[0] == expected
    assert "Oil/gas" not in posted[0]


# =========================================================================== Quirk #8: FORBIDDEN crypto keywords
def test_quirk8_forbidden_crypto_keywords_and_dev_db_markets(tmp_path: Path) -> None:
    import shutil
    import sqlite3
    from urllib.parse import quote
    from paper.discovery import FORBIDDEN, allowed

    cfg = load_config()
    s_nyc = cfg.sleeve("nyc_high")
    assert s_nyc is not None

    # Crypto keywords blocked (case-insensitive, word boundaries) in titles and slugs
    for kw_slug, kw_title in (
        ("btc-daily-2026-11-28", "53 to 54"),
        ("tc-temp-nychigh-2026-11-28-b0", "Bitcoin 53 to 54"),
        ("crypto-temp-nychigh-2026-11-28-b0", "53 to 54"),
        ("tc-temp-nychigh-2026-11-28-b0", "Ethereum 53 to 54"),
        ("eth-temp-nychigh-2026-11-28-b0", "53 to 54"),
    ):
        ev = {"slug": "temp-nychigh-2026-11-28", "title": "Highest temperature in NYC", "category": "climate"}
        mkt = {
            "_series_id": 35,
            "slug": kw_slug,
            "question": ev["title"],
            "title": kw_title,
            "category": "climate",
        }
        why = allowed(s_nyc, ev, mkt)
        assert why is not None and why.startswith("banned keyword"), (kw_slug, kw_title, why)

    # No false positives on substrings containing "eth" / "btc"
    for benign in ("method", "Seth", "weather", "whether", "teeth", "Bethlehem"):
        assert FORBIDDEN.search(benign) is None, benign

    # Every market in tests/fixtures/dev_paper.db (copied to temp and opened read-only) still passes allowed()
    dev_db = PROJECT_ROOT / "tests" / "fixtures" / "dev_paper.db"
    assert dev_db.exists()
    tmp_dev_db = tmp_path / "dev_paper.db"
    shutil.copy2(dev_db, tmp_dev_db)
    uri = "file:" + quote(str(tmp_dev_db.resolve()).replace("\\", "/"), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM markets").fetchall()
    finally:
        conn.close()
    assert len(rows) > 0
    for r in rows:
        sl = cfg.sleeve(r["sleeve"])
        assert sl is not None, r["sleeve"]
        ev = {"slug": r["event_slug"], "title": r["question"], "category": r["category"] or "climate"}
        mkt = {
            "_series_id": r["series_id"],
            "slug": r["slug"],
            "question": r["question"],
            "title": r["title"],
            "category": r["category"] or "climate",
        }
        assert allowed(sl, ev, mkt) is None, (dict(r), allowed(sl, ev, mkt))


# =========================================================================== Quirk #9: RestClient host check
def test_quirk9_rest_client_strict_host_and_scheme() -> None:
    from paper.rest import RestClient

    # Current valid base URLs accepted
    cfg = load_config()
    rc = RestClient(cfg["api"]["gateway"])
    assert rc.base == "https://gateway.polymarket.us"
    assert RestClient("https://gateway.polymarket.us/").base == "https://gateway.polymarket.us"
    assert RestClient("https://GATEWAY.POLYMARKET.US").base == "https://GATEWAY.POLYMARKET.US"

    # Evil hosts, non-https schemes, path/query smuggling, and userinfo tricks rejected
    bad_urls = [
        "https://api.polymarket.us.evil.com",
        "https://gateway.polymarket.us.evil.com",
        "https://evil-gateway.polymarket.us",
        "https://sub.gateway.polymarket.us",
        "http://gateway.polymarket.us",
        "ftp://gateway.polymarket.us",
        "https://evil.com/gateway.polymarket.us",
        "https://evil.com?host=gateway.polymarket.us",
        "https://gateway.polymarket.us@evil.com",
        "https://user:pass@gateway.polymarket.us",
        "https://gateway.polymarket.us\\@evil.com",
        "gateway.polymarket.us",
        "",
    ]
    for url in bad_urls:
        with pytest.raises(ValueError, match="Polymarket US public gateway"):
            RestClient(url)


# =========================================================================== Quirk #10: Report marking
def test_quirk10_slack_post_returns_bool(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    from paper import slack as paper_slack

    # Unconfigured / dry_run -> False (no HTTP)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    assert paper_slack.is_configured() is False
    assert paper_slack.post("hello", dry_run=False) is False
    assert paper_slack.post("hello", dry_run=True) is False

    # Configured with mocked requests.post -> True on 200, False on 500 or RequestException
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.invalid/test")
    assert paper_slack.is_configured() is True

    class _Resp:
        def __init__(self, status_code: int, text: str = "ok") -> None:
            self.status_code = status_code
            self.text = text

    monkeypatch.setattr(requests, "post", lambda *a, **kw: _Resp(200))
    assert paper_slack.post("hello", dry_run=False) is True

    monkeypatch.setattr(requests, "post", lambda *a, **kw: _Resp(500, "err"))
    assert paper_slack.post("hello", dry_run=False) is False

    def _boom(*a: Any, **kw: Any) -> Any:
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(requests, "post", _boom)
    assert paper_slack.post("hello", dry_run=False) is False


def test_quirk10_check_reports_retry_and_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging as _logging
    from paper import reports as paper_reports
    from paper import slack as paper_slack

    rep_dir = tmp_path / "reports"
    rep_dir.mkdir()
    monkeypatch.setattr(paper_reports, "REPORT_DIR", rep_dir)

    # 2026-11-26 is Thursday -> both daily and weekly trigger at 20:00 ET
    thu = "2026-11-26"
    t_thu = lst_day_start(thu, -5) + 20 * 3600

    # --- Case 1: fake post returns False then True -> retries once, succeeds, marks sent, never duplicates ---
    d1 = tmp_path / "retry_ok"
    d1.mkdir()
    eng, _, _ = _make_engine(d1, rain_enabled=False)
    eng.dry_slack = False
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.invalid/test")

    outcomes = {"daily": [False, True], "weekly": [False, True]}
    calls: list[str] = []

    def _fake_post(text: str, dry_run: bool = False) -> bool:
        kind = "weekly" if "weekly summary" in text else "daily"
        calls.append(kind)
        return outcomes[kind].pop(0)

    monkeypatch.setattr(paper_slack, "post", _fake_post)

    # Attempt 1: both fail -> neither last_daily nor last_weekly marked
    eng.check_reports(t_thu)
    assert eng.db.get("last_daily") is None
    assert eng.db.get("last_weekly") is None
    assert calls == ["daily", "weekly"]

    # Attempt 2: both succeed -> both marked sent
    eng.check_reports(t_thu + 60)
    assert eng.db.get("last_daily") == thu
    assert eng.db.get("last_weekly") == thu
    assert calls == ["daily", "weekly", "daily", "weekly"]

    # Attempt 3: already marked -> never sends a second copy
    eng.check_reports(t_thu + 120)
    assert len(calls) == 4

    # --- Case 2: persistent failure -> caps at 3 attempts, logs WARNING, then marks sent ---
    d2 = tmp_path / "retry_cap"
    d2.mkdir()
    eng2, _, _ = _make_engine(d2, rain_enabled=False)
    eng2.dry_slack = False
    fail_calls: list[str] = []
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (fail_calls.append(text), False)[1])

    with caplog.at_level(_logging.WARNING, logger="paper.engine"):
        eng2.check_reports(t_thu)
        assert eng2.db.get("last_daily") is None and eng2.db.get("last_weekly") is None
        eng2.check_reports(t_thu + 60)
        assert eng2.db.get("last_daily") is None and eng2.db.get("last_weekly") is None
        eng2.check_reports(t_thu + 120)
        assert eng2.db.get("last_daily") == thu and eng2.db.get("last_weekly") == thu
        # 4th call does not retry anymore
        eng2.check_reports(t_thu + 180)
    assert len(fail_calls) == 6  # 3 daily + 3 weekly
    warn_msgs = [r.getMessage() for r in caplog.records if r.levelno == _logging.WARNING]
    assert any("daily report Slack post failed 3 times" in m for m in warn_msgs)
    assert any("weekly report Slack post failed 3 times" in m for m in warn_msgs)

    # --- Case 3: dry_slack or unconfigured Slack marks sent immediately (no spin) ---
    d3 = tmp_path / "unconfigured"
    d3.mkdir()
    eng3, _, _ = _make_engine(d3, rain_enabled=False)
    eng3.dry_slack = False
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    unconf_calls: list[str] = []
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (unconf_calls.append(text), False)[1])
    eng3.check_reports(t_thu)
    assert eng3.db.get("last_daily") == thu and eng3.db.get("last_weekly") == thu
    eng3.check_reports(t_thu + 60)
    assert len(unconf_calls) == 2  # once each, no retry spin


# =========================================================================== Quirk #11: Watchdog hung bot
def test_quirk11_watchdog_hung_bot_all_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json
    import logging as _logging
    from unittest import mock
    import check_heartbeat
    from paper import slack as paper_slack

    proj_dir = tmp_path / "this_bot"
    other_dir = tmp_path / "this_bot_other"
    data_dir = proj_dir / "data"
    data_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    hb_path = data_dir / "heartbeat.json"
    stop_flag = data_dir / "STOP"

    cfg_text = CONFIG_PATH.read_text(encoding="utf-8").replace("old_bot_guard = true", "old_bot_guard = false")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)

    clock_t = [1_800_000_000.0]

    def _now() -> float:
        return clock_t[0]

    def _sleep(sec: float) -> None:
        clock_t[0] += float(sec)

    slack_msgs: list[str] = []
    calls: list[list[str]] = []
    proc_stdout_queue: list[str] = []

    def _fake_subproc(cmd: list[str], **kw: Any) -> Any:
        calls.append(list(cmd))
        if cmd[0] == "powershell":
            out = proc_stdout_queue.pop(0) if proc_stdout_queue else ""
            return mock.Mock(returncode=0, stdout=out, stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(check_heartbeat, "PROJECT_DIR", proj_dir)
    monkeypatch.setattr(check_heartbeat, "DATA_DIR", data_dir)
    monkeypatch.setattr(check_heartbeat, "HEARTBEAT_PATH", hb_path)
    monkeypatch.setattr(check_heartbeat, "STOP_FLAG", stop_flag)
    monkeypatch.setattr(check_heartbeat, "load_env", lambda: None)
    monkeypatch.setattr(check_heartbeat, "load_config", lambda: cfg)
    monkeypatch.setattr(check_heartbeat, "setup_logging", lambda: _logging.getLogger("paper"))
    monkeypatch.setattr(check_heartbeat.subprocess, "run", _fake_subproc)
    monkeypatch.setattr(check_heartbeat.time, "time", _now)
    monkeypatch.setattr(check_heartbeat.time, "sleep", _sleep)
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (slack_msgs.append(text), True)[1])

    this_run_cmd = f'"{proj_dir}\\.venv\\Scripts\\pythonw.exe" "{proj_dir}\\run_paper.py"'
    other_run_cmd = f'"{other_dir}\\.venv\\Scripts\\pythonw.exe" "{other_dir}\\run_paper.py"'

    def _iso_utc(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f0Z")

    # 1. STOP flag present -> no action at all
    stop_flag.write_text("stop", encoding="utf-8")
    check_heartbeat.main()
    assert calls == [] and slack_msgs == []
    stop_flag.unlink()

    # 2. Fresh heartbeat (5 min old) -> no action at all
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 5 * 60, "pid": 4242}), encoding="utf-8")
    check_heartbeat.main()
    assert calls == [] and slack_msgs == []

    # 3. Stale heartbeat + ONLY a process from another folder -> other folder ignored, existing restart path
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 25 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 30 * 60)
    proc_stdout_queue[:] = [f"9999\t{other_run_cmd}\t{old_ts}\n"]
    check_heartbeat.main()
    assert [c[0] for c in calls] == ["powershell", "schtasks"]
    assert calls[1] == ["schtasks", "/Run", "/TN", "PolymarketPaperBot"]
    assert len(slack_msgs) == 1
    assert slack_msgs[-1] == ":warning: Paper bot heartbeat is stale (25 min old). Watchdog tried to restart it."
    assert "hung process" not in slack_msgs[-1]

    # 4. Stale + hung process within 2h cooldown -> exits after /End (no taskkill), /Run called, Slack suppressed
    calls.clear()
    clock_t[0] += 30 * 60  # still inside 2h cooldown
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 25 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 30 * 60)
    # First powershell finds pid 4242 (plus unrelated other folder 9999); second powershell after /End sees it gone
    proc_stdout_queue[:] = [
        f"4242\t{this_run_cmd}\t{old_ts}\n9999\t{other_run_cmd}\t{old_ts}\n",
        f"9999\t{other_run_cmd}\t{old_ts}\n",
    ]
    check_heartbeat.main()
    schtasks_and_kill = [c for c in calls if c[0] != "powershell"]
    assert schtasks_and_kill == [
        ["schtasks", "/End", "/TN", "PolymarketPaperBot"],
        ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
    ]
    assert len(slack_msgs) == 1  # cooldown suppressed Slack

    # 5. Stale + hung process after 2h cooldown -> stays alive past 20s -> taskkill only matched PID -> /Run -> Slack alert
    calls.clear()
    clock_t[0] += 2 * 3600 + 60
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 25 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 30 * 60)
    # Initial query + 21 polls during 20s wait all show 4242 alive; post-taskkill poll shows it gone
    proc_stdout_queue[:] = [f"4242\t{this_run_cmd}\t{old_ts}\n9999\t{other_run_cmd}\t{old_ts}\n"] * 22 + [
        f"9999\t{other_run_cmd}\t{old_ts}\n"
    ]
    check_heartbeat.main()
    schtasks_and_kill = [c for c in calls if c[0] != "powershell"]
    assert schtasks_and_kill == [
        ["schtasks", "/End", "/TN", "PolymarketPaperBot"],
        ["taskkill", "/PID", "4242", "/T", "/F"],
        ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
    ]
    assert len(slack_msgs) == 2
    assert slack_msgs[-1] == (
        ":warning: Paper bot heartbeat is stale (25 min old). "
        "Watchdog tried to restart it (hung process 4242 stopped)."
    )


def test_quirk11_watchdog_startup_safety_creation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Run F Task 1: watchdog treats a matched process as hung ONLY if older than stale_after."""
    import json as _json
    import logging as _logging
    from unittest import mock
    import check_heartbeat
    from paper import slack as paper_slack

    proj_dir = tmp_path / "this_bot"
    data_dir = proj_dir / "data"
    data_dir.mkdir(parents=True)
    hb_path = data_dir / "heartbeat.json"
    stop_flag = data_dir / "STOP"

    cfg_text = CONFIG_PATH.read_text(encoding="utf-8").replace("old_bot_guard = true", "old_bot_guard = false")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)  # watchdog_stale_min = 10 -> 600 s

    clock_t = [1_800_000_000.0]

    def _now() -> float:
        return clock_t[0]

    def _sleep(sec: float) -> None:
        clock_t[0] += float(sec)

    def _iso_utc(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f0Z")

    slack_msgs: list[str] = []
    calls: list[list[str]] = []
    proc_stdout_queue: list[str] = []

    def _fake_subproc(cmd: list[str], **kw: Any) -> Any:
        calls.append(list(cmd))
        if cmd[0] == "powershell":
            out = proc_stdout_queue.pop(0) if proc_stdout_queue else ""
            return mock.Mock(returncode=0, stdout=out, stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(check_heartbeat, "PROJECT_DIR", proj_dir)
    monkeypatch.setattr(check_heartbeat, "DATA_DIR", data_dir)
    monkeypatch.setattr(check_heartbeat, "HEARTBEAT_PATH", hb_path)
    monkeypatch.setattr(check_heartbeat, "STOP_FLAG", stop_flag)
    monkeypatch.setattr(check_heartbeat, "load_env", lambda: None)
    monkeypatch.setattr(check_heartbeat, "load_config", lambda: cfg)
    monkeypatch.setattr(check_heartbeat, "setup_logging", lambda: _logging.getLogger("paper"))
    monkeypatch.setattr(check_heartbeat.subprocess, "run", _fake_subproc)
    monkeypatch.setattr(check_heartbeat.time, "time", _now)
    monkeypatch.setattr(check_heartbeat.time, "sleep", _sleep)
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (slack_msgs.append(text), True)[1])

    this_run_cmd = f'"{proj_dir}\\.venv\\Scripts\\pythonw.exe" "{proj_dir}\\run_paper.py"'

    # 1. Young process (started 45 s ago) + stale heartbeat (120 min old, e.g. after reboot)
    #    -> NO End, NO taskkill, NO Run, NO Slack alert; logs exact startup-grace line.
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 120 * 60, "pid": 1111}), encoding="utf-8")
    young_ts = _iso_utc(clock_t[0] - 45)
    proc_stdout_queue[:] = [f"4242\t{this_run_cmd}\t{young_ts}\n"]
    with caplog.at_level(_logging.INFO, logger="paper"):
        check_heartbeat.main()
    assert [c[0] for c in calls] == ["powershell"]
    assert slack_msgs == []
    assert any(
        r.getMessage() == "watchdog: heartbeat stale (120 min) but bot process 4242 started 45 s ago; not treating as hung"
        for r in caplog.records
    )

    # 2. Unparseable creation time (malformed string + missing field) -> treated as NOT hung:
    #    logs warning, no End/kill, falls through to schtasks /Run (+ Slack alert).
    for bad_line in (
        f"4242\t{this_run_cmd}\tnot-a-timestamp\n",
        f"4242\t{this_run_cmd}\n",
    ):
        calls.clear()
        caplog.clear()
        slack_msgs.clear()
        clock_t[0] += 3 * 3600
        hb_path.write_text(_json.dumps({"ts": clock_t[0] - 30 * 60, "pid": 4242}), encoding="utf-8")
        proc_stdout_queue[:] = [bad_line]
        with caplog.at_level(_logging.INFO, logger="paper"):
            check_heartbeat.main()
        assert [c for c in calls if c[0] != "powershell"] == [
            ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
        ]
        assert len(slack_msgs) == 1
        assert "hung process" not in slack_msgs[0]
        assert any("could not parse creation time for bot process 4242" in r.getMessage() for r in caplog.records)

    # 3. Old process (> stale_after) + stale heartbeat -> End (+ kill only if still alive) + Run + alert.
    # 3a. Exits cleanly after /End -> no taskkill
    calls.clear()
    slack_msgs.clear()
    clock_t[0] += 3 * 3600
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 25 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 15 * 60)
    proc_stdout_queue[:] = [f"4242\t{this_run_cmd}\t{old_ts}\n", ""]
    check_heartbeat.main()
    assert [c for c in calls if c[0] != "powershell"] == [
        ["schtasks", "/End", "/TN", "PolymarketPaperBot"],
        ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
    ]
    assert len(slack_msgs) == 1
    assert "(hung process 4242 stopped)" in slack_msgs[0]

    # 3b. Still alive after 20 s -> taskkill + Run + alert
    calls.clear()
    slack_msgs.clear()
    clock_t[0] += 3 * 3600
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 25 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 20 * 60)
    proc_stdout_queue[:] = [f"4242\t{this_run_cmd}\t{old_ts}\n"] * 22 + [""]
    check_heartbeat.main()
    assert [c for c in calls if c[0] != "powershell"] == [
        ["schtasks", "/End", "/TN", "PolymarketPaperBot"],
        ["taskkill", "/PID", "4242", "/T", "/F"],
        ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
    ]
    assert len(slack_msgs) == 1
    assert "(hung process 4242 stopped)" in slack_msgs[0]

    # 4. Mixed young + old -> ONLY old PID handled (young PID never killed or mentioned as hung).
    calls.clear()
    caplog.clear()
    slack_msgs.clear()
    clock_t[0] += 3 * 3600
    hb_path.write_text(_json.dumps({"ts": clock_t[0] - 40 * 60, "pid": 4242}), encoding="utf-8")
    old_ts = _iso_utc(clock_t[0] - 35 * 60)
    young_ts = _iso_utc(clock_t[0] - 20)
    mixed_line = f"4242\t{this_run_cmd}\t{old_ts}\n5151\t{this_run_cmd}\t{young_ts}\n"
    young_only_line = f"5151\t{this_run_cmd}\t{young_ts}\n"
    # Old pid 4242 survives /End while young 5151 also remains; after taskkill 4242 is gone and 5151 still runs.
    proc_stdout_queue[:] = [mixed_line] * 22 + [young_only_line]
    with caplog.at_level(_logging.INFO, logger="paper"):
        check_heartbeat.main()
    assert [c for c in calls if c[0] != "powershell"] == [
        ["schtasks", "/End", "/TN", "PolymarketPaperBot"],
        ["taskkill", "/PID", "4242", "/T", "/F"],
        ["schtasks", "/Run", "/TN", "PolymarketPaperBot"],
    ]
    assert len(slack_msgs) == 1
    assert slack_msgs[0] == (
        ":warning: Paper bot heartbeat is stale (40 min old). "
        "Watchdog tried to restart it (hung process 4242 stopped)."
    )
    assert "5151" not in slack_msgs[0]
    assert any("bot process 5151 started 20 s ago; not treating as hung" in r.getMessage() for r in caplog.records)


def test_quirk11_instance_lock_released_after_hard_kill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify data/bot.lock (OS byte-range lock) does not block a restarted process after a hard kill."""
    import subprocess
    import time as _time
    from paper import util as paper_util

    monkeypatch.setattr(paper_util, "DATA_DIR", tmp_path)
    ready_file = tmp_path / "ready.flag"
    holder_code = (
        "import pathlib, sys, time; "
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
        "import paper.util as u; "
        f"u.DATA_DIR = pathlib.Path({str(tmp_path)!r}); "
        "lk = u.InstanceLock('bot.lock'); "
        "assert lk.acquire(); "
        f"pathlib.Path({str(ready_file)!r}).write_text('ok'); "
        "time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_code])
    try:
        deadline = _time.time() + 10.0
        while not ready_file.exists() and _time.time() < deadline:
            _time.sleep(0.05)
        assert ready_file.exists(), "holder subprocess did not acquire lock in time"

        # While holder is alive, a second InstanceLock must fail to acquire
        lk_blocked = paper_util.InstanceLock("bot.lock")
        assert lk_blocked.acquire() is False

        # Hard-kill holder (TerminateProcess on Windows / SIGKILL on POSIX)
        proc.kill()
        proc.wait(timeout=10)

        # Restarted process acquires bot.lock without manual cleanup. Windows may release the
        # killed process's byte-range lock a few ms after wait() returns, so poll briefly.
        lk_restarted = paper_util.InstanceLock("bot.lock")
        acquired = False
        retry_deadline = _time.time() + 5.0
        while _time.time() < retry_deadline:
            if lk_restarted.acquire():
                acquired = True
                break
            _time.sleep(0.05)
        assert acquired is True
        lk_restarted.release()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# =========================================================================== Quirk #12: Minor formatting
def test_quirk12a_rain_buy_label_no_double_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from paper import slack as paper_slack

    eng, _, _ = _make_engine(tmp_path, rain_enabled=True)
    b = eng.cfg.book("W")
    s_lax = eng.cfg.sleeve("rain_lax")
    assert b is not None and s_lax is not None
    day = "2026-11-27"
    d0 = lst_day_start(day, -8)
    now = d0 + 14 * 3600
    mkt = {
        "slug": f"raincli-rain-daily-{day}-klax",
        "event_slug": f"rain-daily-{day}",
        "sleeve": "rain_lax",
        "title": "Los Angeles",
        "question": "Where will it rain?",
        "fee_coef": 0.11,
        "window_end": d0 + 86400,
    }
    bk = Book.from_market_data(_md(mkt["slug"], [(0.93, 100)], [(0.95, 100)]), now, "rest")
    msgs: list[str] = []
    monkeypatch.setattr(paper_slack, "post", lambda text, dry_run=False: (msgs.append(text), True)[1])

    # No rule in info -> "Yes Los Angeles" (no double space)
    assert eng.try_enter(b, s_lax, 0.10, mkt, "up", bk, now, {"p": 0.005})
    assert len(msgs) == 1
    assert ": Yes Los Angeles " in msgs[0]
    assert "  " not in msgs[0]


def test_quirk12b_r1_note_prior_cli_na_when_disabled(tmp_path: Path) -> None:
    eng, rest, _ = _make_engine(tmp_path, rain_enabled=True)
    s_nyc = eng.cfg.sleeve("rain_nyc")
    assert s_nyc is not None
    s_nyc.params["r1_require_prior_cli"] = False

    day = "2026-11-27"
    d0 = lst_day_start(day, -5)
    now = d0 + 14 * 3600
    eng.rain_metar.obs["KNYC"] = dict([
        _rain_ob(d0 + 3060, "KNYC 0051Z -RA RMK AO2 SLP1 P0005", 50),
        _rain_ob(d0 + 6660, "KNYC 0151Z -RA RMK AO2 SLP1 P0004", 50),
        _rain_ob(d0 + 13 * 3600 + 2400, "KNYC 1340Z OVC020 RMK AO2 SLP1", 50),
    ])
    slug = f"raincli-rain-daily-{day}-knyc"
    mkt = {
        "slug": slug,
        "event_slug": f"rain-daily-{day}",
        "sleeve": "rain_nyc",
        "title": "New York",
        "fee_coef": 0.11,
        "status": "MARKET_STATUS_OPEN",
        "window_start": d0,
        "window_end": d0 + 86400,
    }
    rest.books[slug] = _md(slug, [(0.93, 100)], [(0.95, 100)])
    res = eng.evaluate_event(s_nyc, mkt["event_slug"], [mkt], now)
    assert res["status"] == "signal"
    note = res["info"]["note"]
    assert "prior CLI n/a" in note
    assert "{}" not in note


def test_quirk12c_rain_cli_nws_skips_bad_issuance_time() -> None:
    from paper.rain import RainCli

    cli = RainCli("https://iem.invalid", "https://nws.invalid")
    product_text = (
        "CLIMATE REPORT\n"
        "CLIMATE SUMMARY FOR NOVEMBER 27 2026\n"
        "PRECIPITATION (IN)\n"
        "  YESTERDAY    0.15\n"
    )

    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    def _fake_get(url: str, **kw: Any) -> _FakeResp:
        if url.endswith("/locations/NYC"):
            return _FakeResp({
                "@graph": [
                    {"id": "p_missing", "issuanceTime": None},
                    {"id": "p_bad", "issuanceTime": "not-a-date"},
                    {"id": "p_good_early", "issuanceTime": "2026-11-28T06:00:00Z"},
                    {"id": "p_bad_after", "issuanceTime": ""},
                    {"id": "p_good_late", "issuanceTime": "2026-11-28T08:00:00Z"},
                ]
            })
        return _FakeResp({"productText": product_text})

    cli.get = _fake_get  # type: ignore[method-assign]
    out = cli._nws("NYC")
    assert "2026-11-27" in out
    assert out["2026-11-27"]["product"] == "p_good_late"
    assert out["2026-11-27"]["precip"] == pytest.approx(0.15)











