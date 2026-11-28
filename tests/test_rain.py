"""Offline tests for the rain sleeves (series 582, RAINCLI; no Miami). No network.
Run: python tests\\test_rain.py"""
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from paper import config as C  # noqa: E402
from paper.config import load_config  # noqa: E402
from paper.db import DB  # noqa: E402
from paper.engine import Engine  # noqa: E402
from paper.rain import TRACE, in_day_track, parse_p, r1_trigger, wet_any  # noqa: E402
from paper.w1 import lst_day_start  # noqa: E402
from test_offline import FakeRest, FakeStream, iso, md  # noqa: E402

STATIONS = {"KLAX": "Los Angeles", "KSFO": "San Francisco", "KPHL": "Philadelphia", "KNYC": "New York",
            "KMDW": "Chicago", "KMIA": "Miami"}


def rain_event(day, prefix="raincli"):
    ev = {"slug": f"rain-daily-{day}", "title": f"Where will it rain on {day}?", "category": "climate", "markets": []}
    for i, (st, city) in enumerate(STATIONS.items()):
        ev["markets"].append({"id": 100 + i, "slug": f"{prefix}-rain-daily-{day}-{st.lower()}", "title": city,
                              "question": ev["title"], "status": "MARKET_STATUS_OPEN", "category": "climate",
                              "endDate": "2026-12-11T04:59:59Z", "feeCoefficient": 0.11})
    return ev


def ob(ts, raw, tmpf):
    return int(ts), {"metar": raw, "p": parse_p(raw), "tmpf": tmpf}


class FakeMos:
    def __init__(self): self.data = {}
    def latest(self, st, model): return self.data[(st, model)]


class FakeNws:
    def __init__(self): self.rec = {}
    def hourly(self, st, lat, lon): return self.rec[st]


class FakeCli:
    def __init__(self): self.rec = {}
    def final(self, st, loc, day, tz, now=None): return self.rec.get((st, day))


def main():
    # ---------------- METAR parsing / in-day accumulation (identical to the backtest)
    assert parse_p("KNYC 011451Z 00000KT 10SM -RA OVC010 05/04 A3000 RMK AO2 SLP160 P0012 T00500040") == 0.12
    assert parse_p("KNYC 011451Z 10SM OVC010 05/04 A3000 RMK AO2 SLP160 P0000") == TRACE
    assert parse_p("KNYC 011451Z 10SM OVC010 05/04 A3000 RMK AO2 SLP160") is None
    assert wet_any("KLAX 011453Z 10SM -SHRA BKN030 RMK AO2 SLP100") and wet_any("K 1 RMK AO2 RAB05E20 SLP1")
    assert not wet_any("KLAX 011453Z 25010KT 10SM FEW030 18/10 A3000 RMK AO2 SLP160 T01830100")
    d0 = 1_800_000_000 - (1_800_000_000 % 3600)
    # 12:51 AM routine carries pre-midnight rain (P0020) -> not in-day. Then 0.03 by 1:51 AM, 34F+ and RA -> trigger.
    rows = [dict(ts=d0 - 540, metar="K 2351Z -RA RMK AO2 SLP1 P0010", p=0.10, tmpf=50),
            dict(ts=d0 + 3060, metar="K 0051Z -RA RMK AO2 SLP1 P0020", p=0.20, tmpf=50),
            dict(ts=d0 + 6660, metar="K 0151Z -RA RMK AO2 SLP1 P0003", p=0.03, tmpf=50)]
    tr = list(in_day_track([r for r in rows if r["ts"] >= d0], d0))
    assert tr[0][1] == 0.0 and tr[1][1] == 0.03, tr
    t = r1_trigger([r for r in rows if r["ts"] >= d0], d0)
    assert t and t[0]["ts"] == d0 + 6660
    cold = [dict(r, tmpf=33) for r in rows if r["ts"] >= d0]
    assert r1_trigger(cold, d0) is None, "T < 34F must block R1"
    snow = [dict(r, metar=r["metar"].replace("-RA", "-SN")) for r in rows if r["ts"] >= d0]
    assert r1_trigger(snow, d0) is None, "no RA/DZ code -> no R1"

    # ---------------- config: Miami is refused; toggle
    tmp = Path(tempfile.mkdtemp())
    cfg = load_config()
    rain = [s for s in cfg.active_sleeves() if s.is_rain]
    assert [s.station for s in rain] == ["KLAX", "KSFO", "KPHL", "KNYC", "KMDW"]
    assert all(cfg.book("W").alloc[s.name] == 0.10 for s in rain)
    assert {s.station: s.params["rules"] for s in rain} == {"KLAX": ["r1", "r2"], "KSFO": ["r1", "r2"],
                                                           "KPHL": ["r1", "r2"], "KNYC": ["r1"], "KMDW": ["r1"]}
    assert C.ALLOWED_SERIES[582] == "rain" and "KMIA" not in C.RAIN_STATIONS
    bad = tmp / "mia.toml"
    bad.write_text(Path(C.CONFIG_PATH).read_text().replace('station = "KMDW"', 'station = "KMIA"'))
    try:
        load_config(bad); raise AssertionError("Miami must be refused")
    except ValueError:
        pass
    off = tmp / "off.toml"
    off.write_text(Path(C.CONFIG_PATH).read_text().replace("rain_enabled = true", "rain_enabled = false"))
    assert not any(s.is_rain for s in load_config(off).active_sleeves())

    # ---------------- discovery: RAINCLI only, our five cities only, close = LST midnight
    real = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(real - 8 * 3600))      # today's PST climate day
    prev = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    rest = FakeRest()
    rest.events = {35: [], 43: [], 582: [rain_event(day), rain_event(prev, "rainc")]}
    eng = Engine(cfg, DB(tmp / "r.db"), rest, FakeStream(), dry_slack=True)
    eng.discover()
    rm = {m["slug"]: m for m in eng.markets.values() if m["sleeve"].startswith("rain_")}
    assert sorted(rm) == sorted(f"raincli-rain-daily-{day}-{s}" for s in ("klax", "ksfo", "kphl", "knyc", "kmdw")), rm
    assert not any("kmia" in s or s.startswith("rainc-") for s in rm)
    lax = rm[f"raincli-rain-daily-{day}-klax"]
    d0 = lst_day_start(day, -8)
    assert lax["window_end"] == d0 + 86400 and lax["window_start"] == d0 and lax["fee_coef"] == 0.11
    assert not eng.in_window(lax, d0 + 86400 - 30), "entries stop 1 min before close"

    # ---------------- fakes for live data
    eng.rain_metar.last_fetch = time.time() + 1e9
    eng.mos, eng.nws_hourly, eng.rain_cli = FakeMos(), FakeNws(), FakeCli()
    now = d0 + 13 * 3600                       # 1 PM PST
    dry = "K{st} {hh}53Z 25008KT 10SM FEW040 18/09 A3001 RMK AO2 SLP160 T01830094"
    eng.rain_metar.obs = {s: dict(ob(d0 + h * 3600 + 3180, dry.format(st=s, hh=h), 64) for h in range(0, 13))
                          for s in eng.rain_stations}
    lamp_rt = now - 3600
    fc = [{"_ft": lamp_rt + h * 3600, "ppo": 0.0} for h in range(1, 30)]
    nbs = [{"_ft": now - 3600 + h * 6 * 3600, "p06": 2.0} for h in range(0, 5)]
    for s in ("KLAX", "KSFO", "KPHL"):
        eng.mos.data[(s, "LAV")] = (lamp_rt, fc)
        eng.mos.data[(s, "NBS")] = (now - 5 * 3600, nbs)
        eng.nws_hourly.rec[s] = {"update_ts": now - 2 * 3600,
                                 "periods": [(now + h * 3600, now + (h + 1) * 3600, 1.0) for h in range(-1, 20)]}
    # LAX No ask 95c (Yes bid 0.05); SFO No ask 98c (out of band)
    rest.books[f"raincli-rain-daily-{day}-klax"] = md("x", [(0.05, 200)], [(0.07, 200)])
    rest.books[f"raincli-rain-daily-{day}-ksfo"] = md("x", [(0.02, 200)], [(0.04, 200)])
    s_lax = cfg.sleeve("rain_lax")
    ev = f"rain-daily-{day}"
    # before 12:00 LST -> no R2
    r = eng.evaluate_event(s_lax, ev, [lax], d0 + 11 * 3600)
    assert r["status"] == "outside_window", r["detail"]
    # stale LAMP (> 2 h) blocks
    eng.mos.data[("KLAX", "LAV")] = (now - 2.5 * 3600, fc)
    r = eng.evaluate_event(s_lax, ev, [lax], now)
    assert r["status"] == "wait" and "LAMP run" in r["detail"], r["detail"]
    eng.mos.data[("KLAX", "LAV")] = (lamp_rt, fc)
    # NWS hourly 10% blocks; NBM 8% blocks; neighbour wet blocks; trace today blocks
    eng.nws_hourly.rec["KLAX"]["periods"][3] = (now + 3 * 3600, now + 4 * 3600, 10.0)
    assert "NWS hourly PoP" in eng.evaluate_event(s_lax, ev, [lax], now)["detail"]
    eng.nws_hourly.rec["KLAX"]["periods"][3] = (now + 3 * 3600, now + 4 * 3600, 5.0)
    eng.mos.data[("KLAX", "NBS")] = (now - 5 * 3600, [dict(x, p06=8.0) for x in nbs])
    assert "NBM PoP" in eng.evaluate_event(s_lax, ev, [lax], now)["detail"]
    eng.mos.data[("KLAX", "NBS")] = (now - 5 * 3600, nbs)
    k = d0 + 5 * 3600
    eng.rain_metar.obs["KSMO"][k] = {"metar": "KSMO 0500Z -DZ BR RMK AO2 SLP1", "p": None, "tmpf": 60}
    assert "neighbour wet" in eng.evaluate_event(s_lax, ev, [lax], now)["detail"]
    del eng.rain_metar.obs["KSMO"][k]
    eng.rain_metar.obs["KLAX"][k] = {"metar": "KLAX 0553Z 10SM OVC020 RMK AO2 SLP1 P0000", "p": TRACE, "tmpf": 60}
    assert "precip/trace" in eng.evaluate_event(s_lax, ev, [lax], now)["detail"]
    del eng.rain_metar.obs["KLAX"][k]
    # stale METAR (> 75 min) blocks
    assert eng.evaluate_event(s_lax, ev, [lax], now + 2 * 3600)["status"] == "wait_obs"
    # all gates pass -> R2 No @ 95c, 10% of equity, fee from the market's 0.11 coefficient
    r = eng.evaluate_event(s_lax, ev, [lax], now)
    assert r["status"] == "signal" and r["options"][0][1] == "down" and abs(r["options"][0][0] - 0.95) < 1e-9, r["detail"]
    eng.book_cache.clear()
    eng.evaluate_entries(now)
    ot = [t for t in eng.db.open_trades("W") if t["sleeve"] == "rain_lax"]
    assert len(ot) == 1, [dict(t) for t in eng.db.open_trades("W")]
    t = ot[0]
    assert t["side"] == "down" and t["side_label"] == "No" and t["contracts"] == int(50 * 0.10 / 0.95) and t["fee_coef"] == 0.11
    assert t["gates"] and '"lamp"' in t["gates"] and "R2" in t["model_note"]
    assert eng.db.q("SELECT COUNT(*) n FROM rain_gates")[0]["n"] > 0, "gate inputs are logged"
    assert not [x for x in eng.db.open_trades("W") if x["sleeve"] == "rain_sfo"], "98c is out of band"
    # SFO shares the event slug rain-daily-DATE with LAX: it can still trade once its No is in band
    rest.books[f"raincli-rain-daily-{day}-ksfo"] = md("x", [(0.04, 200)], [(0.06, 200)])
    eng.book_cache.clear(); eng.evaluate_entries(now + 5)
    sf = [x for x in eng.db.open_trades("W") if x["sleeve"] == "rain_sfo"]
    assert len(sf) == 1 and abs(sf[0]["vwap"] - 0.96) < 1e-9, "per-city sleeves must not block each other"
    eng.book_cache.clear(); eng.evaluate_entries(now + 10)
    assert len([x for x in eng.db.open_trades("W") if x["sleeve"].startswith("rain_")]) == 2, "one trade per city per day"
    # rain position blocks its sleeve until SETTLED (also after the close), and counts toward the 35% cap
    assert "rain_lax" in {x["sleeve"] for x in eng.db.open_trades("W")}
    eng.evaluate_entries(d0 + 86400 + 3600)
    assert len([x for x in eng.db.open_trades("W") if x["sleeve"] == "rain_lax"]) == 1
    # websocket includes open rain markets in their window only
    want = eng.desired_stream(now)
    assert f"raincli-rain-daily-{day}-klax" in want and not any("kmia" in w for w in want)
    assert not any(w.startswith("raincli") for w in eng.desired_stream(d0 + 86400 + 60) if day in w)

    # ---------------- R1 on NYC: measurable rain, RA, 40F, prior CLI published -> Yes @ 95c
    dn = lst_day_start(day, -5)
    nyc = rm[f"raincli-rain-daily-{day}-knyc"]
    tn = dn + 15 * 3600
    eng.rain_metar.obs["KNYC"] = dict([ob(dn + 3060, "KNYC 0051Z -RA OVC010 RMK AO2 SLP1 P0005", 40),
                                       ob(dn + 6660, "KNYC 0151Z -RA OVC010 RMK AO2 SLP1 P0004", 40)]
                                      + [ob(dn + h * 3600 + 3060, f"KNYC {h}51Z OVC010 RMK AO2 SLP1", 40) for h in range(2, 15)])
    rest.books[f"raincli-rain-daily-{day}-knyc"] = md("x", [(0.93, 100)], [(0.95, 100)])
    s_nyc = cfg.sleeve("rain_nyc")
    r = eng.evaluate_event(s_nyc, f"rain-daily-{day}", [nyc], tn)
    assert r["status"] == "skip" and "prior-day CLI" in r["detail"], r["detail"]
    eng.rain_cli.rec[("KNYC", (date.fromisoformat(day) - timedelta(days=1)).isoformat())] = {"precip": "M", "product": "x"}
    assert eng.evaluate_event(s_nyc, f"rain-daily-{day}", [nyc], tn)["status"] == "skip", "missing prior CLI blocks"
    eng.rain_cli.rec[("KNYC", (date.fromisoformat(day) - timedelta(days=1)).isoformat())] = {"precip": 0.0, "product": "x"}
    eng.book_cache.clear()
    r = eng.evaluate_event(s_nyc, f"rain-daily-{day}", [nyc], tn)
    assert r["status"] == "signal" and r["options"][0][1] == "up" and abs(r["options"][0][0] - 0.95) < 1e-9, r["detail"]
    # NYC is R1-only: a dry day never produces a No
    eng.rain_metar.obs["KNYC"] = {int(dn + h * 3600 + 3060): {"metar": f"KNYC {h}51Z FEW040 RMK AO2 SLP1", "p": None,
                                                              "tmpf": 40} for h in range(0, 15)}
    rest.books[f"raincli-rain-daily-{day}-knyc"] = md("x", [(0.03, 100)], [(0.05, 100)])
    assert eng.evaluate_event(s_nyc, f"rain-daily-{day}", [nyc], tn)["status"] == "wait"

    # ---------------- settlement + provisional loss halt for rain
    rest.settle[t["slug"]] = 1.0                          # it rained -> our No lost
    eng.settle(t["window_end"] + 30)
    st = eng.db.q("SELECT * FROM trades WHERE id=?", (t["id"],))[0]
    assert st["status"] == "SETTLED" and st["pnl"] < 0 and eng.halted("W", t["window_end"] + 30)
    print("ALL RAIN TESTS PASSED")


if __name__ == "__main__":
    main()
