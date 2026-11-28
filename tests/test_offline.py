"""Offline checks (no network): fees, sizing, weather No selection, halt, withdrawals, compliance guard.
Run: python tests\\test_offline.py"""
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from paper import config as C  # noqa: E402
from paper.config import load_config  # noqa: E402
from paper.db import DB  # noqa: E402
from paper.engine import Engine  # noqa: E402
from paper.pricing import Book, taker_fee, walk  # noqa: E402
from paper.weather import bin_contains, parse_bin  # noqa: E402

FEES = {"taker_theta": 0.0695, "api_taker_rebate": 0.7, "rebate_until": "2026-12-31"}


class FakeRest:
    request_count = 0
    def __init__(self): self.books, self.settle, self.mk, self.events = {}, {}, {}, {}
    def book(self, slug): return self.books.get(slug)
    def settlement(self, slug): return self.settle.get(slug)
    def market(self, slug): return self.mk.get(slug)
    def events_for_series(self, sid): return self.events.get(sid, [])


class FakeStream:
    enabled = connected = False
    subscribed = set(); consecutive_failures = 0
    def fresh_book(self, slug): return None
    def set_desired(self, s): pass


def md(slug, bids, offers):
    f = lambda lv: [{"px": {"value": str(p)}, "qty": str(q)} for p, q in lv]
    return {"marketSlug": slug, "bids": f(bids), "offers": f(offers), "state": "MARKET_STATE_OPEN"}


def iso(ts): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def weather_event(city, day, close_ts, titles):
    ev = {"slug": f"temp-{city}high-{day}", "title": f"Highest temperature in {city}", "startDate": iso(close_ts - 86400),
          "markets": []}
    for i, t in enumerate(titles):
        ev["markets"].append({"id": i, "slug": f"tc-temp-{city}high-{day}-b{i}", "question": ev["title"], "title": t,
                              "status": "MARKET_STATUS_OPEN", "endDate": iso(close_ts), "category": "climate",
                              "feeCoefficient": 0.095})
    return ev


def main():
    g, n = taker_fee([(0.95, 100)], FEES, date(2026, 11, 25))
    assert (g, round(n, 3)) == (0.33, 0.099), (g, n)
    # 0.095 coefficient: 0.095*100*.95*.05 = 0.45125 -> $0.45 gross, $0.135 net after the 70% rebate
    g, n = taker_fee([(0.95, 100)], FEES, date(2026, 11, 25), 0.095)
    assert (g, round(n, 3)) == (0.45, 0.135), (g, n)
    assert load_config()["fees"]["taker_theta"] == 0.095
    f, v, _ = walk([(0.95, 5), (0.96, 3), (0.98, 100)], 10, 0.97)
    assert f == 8 and abs(v - (0.95 * 5 + 0.96 * 3) / 8) < 1e-9
    b = Book.from_market_data(md("s", [(0.04, 50)], [(0.06, 50)]), 0, "t")
    asks, _ = b.side("down"); assert asks[0] == (0.96, 50.0)
    assert parse_bin("45 to 46") == ("range", 45, 46) and parse_bin("44 or below") == ("le", None, 44)
    assert parse_bin("53 or above") == ("ge", 53, None) and bin_contains("range", 45, 46, 46)

    cfg = load_config()
    W = cfg.book("W")
    assert {k: v for k, v in W.alloc.items() if not k.startswith("rain_")} == {"sf_high": 0.20, "nyc_high": 0.20} \
        and W.cash_buffer_pct == 0.10
    assert [s.name for s in cfg.active_sleeves() if not s.is_rain] == ["sf_high", "nyc_high"]
    assert all(sid in C.ALLOWED_SERIES for s in cfg.sleeves for sid in s.series_ids)
    assert cfg.sleeve("nyc_high").sides == ["no"] and cfg.sleeve("nyc_high").min_price == 0.90

    # compliance: an oil/gas sleeve can never be configured
    tmp = Path(tempfile.mkdtemp())
    bad = tmp / "bad.toml"
    bad.write_text(Path(C.CONFIG_PATH).read_text().replace("series_ids = [43]", "series_ids = [901]", 1))
    try:
        load_config(bad); raise AssertionError("series 901 (WTI) must be refused")
    except ValueError:
        pass

    # ---------------- W1 weather -----------------------------------------------------------------------------
    from paper.w1 import W1Model, lst_day_start, rnd
    m1 = W1Model()
    # ported model reproduces the backtest's pickled Model exactly (spot values from premid_backtest.Model)
    assert abs(m1.p_yes("NYC", 15.5, 50, 48, "range", 53, 54)[0] - 0.024802110817941952) < 1e-12
    assert abs(m1.p_yes("NYC", 15.5, 50, 48, "ge", 56, None)[0] - 0.00474934036939314) < 1e-12
    assert rnd(52.5) == 53 and rnd(6.1 * 9 / 5 + 32) == 43          # whole-F rounding like IEM tmpf
    real = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(real - 5 * 3600))    # today's EST climate day
    d0 = lst_day_start(day, -5)
    now = d0 + 15 * 3600                                             # 3:00 PM EST: inside 10:00 LST .. close
    rest = FakeRest()
    titles = ["47 or below", "48 to 49", "50 to 51", "52 to 53", "54 to 55", "56 or above"]
    ev = weather_event("nyc", day, d0 + 86400 + 5 * 3600, titles)    # API endDate = 5 AM EST next day
    rest.events[35] = [ev]
    rest.events[43] = []
    # a banned market sneaking into an allowed series is refused
    rest.events[35].append(weather_event("wti", day, d0 + 86400, titles))
    rest.events[35][-1]["slug"] = "wti-crude-oil-" + day
    norain = tmp / "norain.toml"
    norain.write_text(Path(C.CONFIG_PATH).read_text().replace("rain_enabled = true", "rain_enabled = false"))
    cfg = load_config(norain)
    assert not any(s.is_rain for s in cfg.active_sleeves())
    eng = Engine(cfg, DB(tmp / "t.db"), rest, FakeStream(), dry_slack=True)
    eng.discover()
    assert all("wti" not in m["event_slug"] for m in eng.markets.values()), "banned market must be refused"
    assert any("wti" in r for r in eng.rejected)
    nyc = [m for m in eng.markets.values() if m["sleeve"] == "nyc_high"]
    assert len(nyc) == 6 and all(m["window_end"] == d0 + 86400 for m in nyc), "close = LST midnight, not API 5 AM"
    assert all(m["window_start"] == d0 + 10 * 3600 for m in nyc)
    s_nyc = cfg.sleeve("nyc_high")
    assert eng.in_window(nyc[0], now) and not eng.in_window(nyc[0], d0 + 9.9 * 3600)
    assert not eng.in_window(nyc[0], d0 + 86400 - 30), "stops 1 minute before close"

    # books: Yes bid -> No ask. b1 (48-49) No 96c but p=1.1% > 1%; b3 (52-53) p=13.8%; b0 No 98c out of band;
    # b4 (54-55) p=0.63% No 94c EV 5.2c; b5 (56+) p=0.47% No 95c EV 4.4c -> best EV = b4 @ 94c.
    for i, yb in enumerate([0.02, 0.04, 0.80, 0.10, 0.06, 0.05]):
        rest.books[f"tc-temp-nychigh-{day}-b{i}"] = md("x", [(yb, 500)], [(yb + 0.02, 500)])
    eng.metar.last_fetch = time.time() + 1e9                 # no network: feed is injected below
    eng.metar.obs = {"KNYC": {}, "KSFO": {}}
    eng.evaluate_entries(now)
    assert not eng.db.open_trades(), "no entry without METAR"
    # obs: max 50F by 2 PM, latest usable 48F at 2:49 PM; a 60F obs 5 min ago must be IGNORED (10-min lag)
    eng.metar.obs["KNYC"] = {int(d0 + h * 3600): v for h, v in ((1, 40), (8, 44), (12, 49), (14, 50), (14.82, 48))}
    eng.metar.obs["KNYC"][int(now - 300)] = 60
    r = eng.metar.running("KNYC", d0, now)
    assert r["M"] == 50 and r["T"] == 48, r
    # stale feed (newest usable obs > 90 min old) -> no entry
    eng.evaluate_entries(d0 + 17 * 3600)
    assert not eng.db.open_trades(), "stale METAR must block entries"
    eng.book_cache.clear()
    eng.evaluate_entries(now)
    ot = eng.db.open_trades("W")
    assert len(ot) == 1 and ot[0]["sleeve"] == "nyc_high" and ot[0]["side"] == "down", [dict(t) for t in ot]
    t = ot[0]
    assert t["title"] == "54 to 55" and abs(t["vwap"] - 0.94) < 1e-9, dict(t)
    assert t["contracts"] == int(50 * 0.20 / 0.94), t["contracts"]          # 20% of $50 -> 10 contracts
    assert abs(t["p_model"] - 0.0063324538258575196) < 1e-12 and "running max 50F" in t["model_note"]
    assert t["fee_coef"] == 0.095
    # one position per sleeve per event
    eng.book_cache.clear(); eng.evaluate_entries(now + 60); assert len(eng.db.open_trades("W")) == 1

    # websocket: only open markets inside an entry window are subscribed
    want = eng.desired_stream(now)
    assert f"tc-temp-nychigh-{day}-b4" in want
    assert not eng.desired_stream(d0 + 86400 + 60) & {m["slug"] for m in nyc}, "nothing after the close"
    rest.books[f"tc-temp-nychigh-{day}-b5"] = dict(md("x", [], []), state="MARKET_STATE_CLOSED")
    eng.book_cache.clear(); eng.check_book_state(f"tc-temp-nychigh-{day}-b5", eng.get_book(f"tc-temp-nychigh-{day}-b5"))
    assert f"tc-temp-nychigh-{day}-b5" not in eng.desired_stream(now), "closed market must not be subscribed"
    rest.events[35] = []                                     # event dropped out of the open listing
    eng.discover()
    assert not eng.desired_stream(now) & {m["slug"] for m in nyc}, "unlisted (closed) markets must not be subscribed"

    eq = eng.equity("W"); assert abs(eq - 50) < 0.2 and eng.cash("W") > 0.10 * eq

    # settlement of the weather No as a LOSS -> halt rest of the ET day
    rest.settle[t["slug"]] = 1.0          # Yes won -> our No lost
    eng.settle(t["window_end"] + 30)
    assert eng.halted("W", t["window_end"] + 30), "loss must halt"
    st = eng.db.q("SELECT * FROM trades WHERE id=?", (t["id"],))[0]
    assert st["status"] == "SETTLED" and st["pnl"] < 0

    # withdrawals: no profit -> nothing; then profit -> half above HWM
    eng.withdraw(W, "2026-11", now)
    assert eng.withdrawn("W") == 0
    eng.sset("W", "cash", eng.cash("W") + 20)
    tv = eng.total_value("W")
    eng.withdraw(W, "2026-12", now)
    assert abs(eng.withdrawn("W") - round((tv - 50) / 2, 2)) < 0.011, (eng.withdrawn("W"), tv)
    assert abs(eng.sget("W", "hwm") - round(tv, 2)) < 0.011

    # old oil/gas database is refused (must be archived)
    import sqlite3
    old = tmp / "old.db"
    c = sqlite3.connect(old); c.execute("CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO state VALUES('schema_version','2')"); c.commit(); c.close()
    try:
        DB(old); raise AssertionError("old DB must be refused")
    except RuntimeError:
        pass
    # paper only: REST client refuses order paths and has no write methods
    from paper.rest import RestClient
    rc = RestClient("https://gateway.polymarket.us")
    assert not any(hasattr(rc, x) for x in ("post", "put", "delete", "create_order", "place_order"))
    try:
        rc.get("/v1/orders"); raise AssertionError
    except PermissionError:
        pass
    print("ALL OFFLINE TESTS PASSED")


if __name__ == "__main__":
    main()
