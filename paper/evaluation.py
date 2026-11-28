"""Signal logging and entry-rule evaluation for W1 (daily highs) and Rain (R1/R2).

See HANDOFF sections 5 (W1), 6 (R1/R2), and 23 (D1, D3, D6).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .config import Sleeve
from .discovery import DAY_SEC, TERMINAL
from .pricing import effective_rebate
from .rain import in_day_total, r1_trigger, wet_any
from .util import et, fmt_et
from .w1 import lst_day_start
from .weather import bin_text, climate_date, parse_bin

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("paper.engine")

PRICE_EPS = 1e-9
P_MODEL_EPS = 1e-12
LAMP_COVER_BUFFER_SEC = 1800
NBM_PERIOD_SEC = 6 * 3600
WAIT_STATUSES = ("wait_obs", "no_price", "outside_window", "wait")


def record_signal(
    eng: Engine,
    book: str,
    sleeve: str,
    slug: str,
    side: str,
    best_ask: float | None,
    best_bid: float | None,
    vwap: float | None,
    contracts: int,
    action: str,
    reason: str,
    src: str,
    once: bool = True,
) -> None:
    """Persist and log a signal row, deduplicating WAIT/SKIP rows per (book, slug, side, action, reason prefix)."""
    key = (book, slug, side, action, reason.split(":")[0])
    if once and action != "ENTER" and key in eng.skip_seen:
        return
    eng.skip_seen.add(key)
    if not eng.dry_run:
        eng.db.x(
            "INSERT INTO signals(book,ts,sleeve,slug,side,best_ask,best_bid,vwap,contracts,action,reason,"
            "book_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (book, time.time(), sleeve, slug, side, best_ask, best_bid, vwap, contracts, action, reason, src),
        )
    if action != "ENTER":
        log.info(
            "signal book %s %s %s %s ask=%s -> %s (%s)",
            book,
            sleeve,
            slug,
            side,
            f"{best_ask:.3f}" if best_ask else "-",
            action,
            reason,
        )


def events_in_window(eng: Engine, s: Sleeve, now: float, ignore_window: bool = False) -> dict[str, list[dict]]:
    """Return events with at least one tradable market in its entry window -> all known markets of that event.

    Closed bins are kept for the ladder check (and ``--discover`` display) but never traded.
    """
    live = set()
    for m in eng.markets.values():
        if m["sleeve"] != s.name or m.get("status") in TERMINAL or m["window_end"] <= now:
            continue
        if ignore_window or eng.in_window(m, now):
            live.add(m["event_slug"])
    evs: dict[str, list[dict]] = {}
    for m in eng.markets.values():
        if m["sleeve"] == s.name and m["event_slug"] in live:
            evs.setdefault(m["event_slug"], []).append(m)
    return dict(sorted(evs.items(), key=lambda kv: min(x["window_end"] for x in kv[1])))


def evaluate_event(
    eng: Engine,
    s: Sleeve,
    ev_slug: str,
    mkts: list[dict],
    now: float,
    force_cli: bool = False,
) -> dict:
    """Evaluate one event for a sleeve.

    Returns ``{'event', 'options', 'rows', 'cli', 'status', 'detail', ...}``.
    ``force_cli`` is retained for legacy call-signature compatibility.
    """
    del force_cli
    out: dict = {"event": ev_slug, "options": [], "rows": [], "cli": None, "status": "", "detail": ""}
    if s.is_weather:
        return eng.evaluate_w1(s, ev_slug, mkts, now, out)
    if s.is_rain:
        return eng.evaluate_rain(s, ev_slug, mkts, now, out)
    raise ValueError(f"unsupported sleeve kind {s.kind!r}")


def evaluate_w1(eng: Engine, s: Sleeve, ev_slug: str, mkts: list[dict], now: float, out: dict) -> dict:
    """Evaluate W1 daily-high No rule for an event (HANDOFF section 5)."""
    lo, hi = s.min_price, s.max_price
    day = climate_date(ev_slug)
    d0 = lst_day_start(day, s.lst_offset_hours)
    eng.metar.refresh(eng.wx_stations)
    r = eng.metar.running(s.station, d0, now)
    if r is None:
        out["status"], out["detail"] = "wait_obs", f"no usable {s.station} METAR yet for {day} (LST)"
        return out
    hr = (now - d0) / 3600
    out["w1"] = dict(r, hr=hr, source=eng.metar.last_source)
    if now - r["last_ts"] > eng.max_obs_age:
        out["status"] = "wait_obs"
        out["detail"] = f"{s.station} newest usable METAR is {(now - r['last_ts'])/60:.0f} min old"
        return out
    if not (s.entry_start_lst_hour <= hr < 24):
        out["status"], out["detail"] = "outside_window", f"LST hour {hr:.2f} outside {s.entry_start_lst_hour:g}-24"
        return out
    f = eng.cfg["fees"]
    rebate = effective_rebate(f, et(now).date())
    scored = []
    for m in mkts:
        kind, blo, bhi = parse_bin(m.get("title") or "")
        p, n = eng.w1.p_yes(s.model_station, hr, r["M"], r["T"], kind, blo, bhi)
        row = {"market": m, "bin": bin_text((kind, blo, bhi)), "p": p, "n": n, "ruled_out": p <= s.p_max}
        out["rows"].append(row)
        if m.get("status") in TERMINAL:
            row["note"] = f"market {m.get('status')}"
            continue
        if p > s.p_max:
            continue
        bk = eng.check_book_state(m["slug"], eng.get_book(m["slug"]))
        row["book"] = bk
        if bk is None:
            row["note"] = "book unavailable/closed"
            continue
        asks, _ = bk.side("down")
        row["down"] = asks[0][0] if asks else None
        if not asks or not (lo - PRICE_EPS <= asks[0][0] <= hi + PRICE_EPS):
            continue
        ask = asks[0][0]
        theta = eng.fee_theta(m)
        ev = (1 - p) - ask - theta * ask * (1 - ask) * (1 - rebate)
        row["ev"] = ev
        if ev > 0:
            scored.append((ev, (ask, "down", m, bk)))
            row["p_note"] = f"p={p:.4f}"
    scored.sort(key=lambda x: -x[0])
    out["options"] = [o for _, o in scored]
    if scored:
        ev, (ask, _, m, _) = scored[0]
        row = next(x for x in out["rows"] if x["market"] is m)
        out["info"] = {
            "p": row["p"],
            "note": (
                f"W1 {s.station} running max {r['M']}F (last {r['T']:.0f}F, "
                f"{r['n']} obs, {eng.metar.last_source}), LST hr {hr:.2f}, "
                f"p(Yes)={row['p']*100:.2f}%, EV {ev*100:.2f}c"
            ),
        }
    out["status"] = "signal" if scored else "no_price"
    if not scored:
        n_ok = sum(1 for x in out["rows"] if x["ruled_out"])
        out["detail"] = (
            f"M={r['M']}F T={r['T']:.0f}F hr={hr:.2f}: {n_ok} bin(s) with p<={s.p_max*100:g}%, "
            f"none with a No ask in {lo*100:.0f}-{hi*100:.0f}c and EV>0"
        )
    return out


def log_rain_gate(
    eng: Engine,
    s: Sleeve,
    ev_slug: str,
    rule: str,
    status: str,
    detail: str,
    gates: dict,
    now: float,
) -> None:
    """Log gate inputs to ``rain_gates`` whenever a city's rule status changes (and always on a signal)."""
    sig = f"{status}|{detail.split(':')[0]}"
    key = (s.name, ev_slug, rule)
    if eng.rain_gate_sig.get(key) == sig and status != "signal":
        return
    eng.rain_gate_sig[key] = sig
    if not eng.dry_run:
        eng.db.x(
            "INSERT INTO rain_gates(ts,sleeve,event_slug,rule,status,detail,gates) VALUES(?,?,?,?,?,?,?)",
            (now, s.name, ev_slug, rule, status, detail, json.dumps(gates, default=str)),
        )


def rain_obs_state(eng: Engine, s: Sleeve, day: str, now: float) -> dict:
    """Summarise usable METAR observations for a rain station since LST midnight."""
    d0 = lst_day_start(day, s.lst_offset_hours)
    rows = eng.rain_metar.rows(s.station, d0, now)
    last = rows[-1]["ts"] if rows else None
    return {
        "d0": d0,
        "rows": rows,
        "last_ts": last,
        "age_min": (now - last) / 60 if last else None,
        "total_in": in_day_total(rows, d0) if rows else 0.0,
        "wet_today": any(wet_any(o["metar"]) for o in rows),
        "hr": (now - d0) / 3600,
    }


def evaluate_rain(eng: Engine, s: Sleeve, ev_slug: str, mkts: list[dict], now: float, out: dict) -> dict:
    """Evaluate R1 (Yes-lock) and R2 (dry-day No) gates for a rain sleeve (HANDOFF section 6, D1, D3)."""
    P = s.params
    day = climate_date(ev_slug)
    rules = [str(x).lower() for x in P.get("rules", [])]
    lo, hi = s.min_price, s.max_price
    eng.rain_metar.refresh(eng.rain_stations)
    st = eng.rain_obs_state(s, day, now)
    d0, rows, hr = st["d0"], st["rows"], st["hr"]
    end = d0 + DAY_SEC
    gates: dict = {
        "day": day,
        "lst_hr": round(hr, 2),
        "metar_n": len(rows),
        "metar_source": eng.rain_metar.last_source,
        "metar_age_min": round(st["age_min"], 1) if st["age_min"] is not None else None,
        "in_day_precip_in": st["total_in"],
        "wet_today": st["wet_today"],
    }
    out["rain"] = gates
    stat = eng.rain_status.setdefault(s.name, {})
    stat.update({"day": day, "ts": now, **{k: gates[k] for k in ("metar_age_min", "in_day_precip_in", "wet_today")}})

    def done(status: str, detail: str, rule: str = "-") -> dict:
        out["status"], out["detail"] = status, detail
        stat.update({"status": status, "detail": detail, "rule": rule})
        eng._rain_log(s, ev_slug, rule, status, detail, gates, now)
        return out

    m = next((x for x in mkts if x.get("status") not in TERMINAL), None)
    if m is None:
        return done("closed", "market closed")
    out["rows"].append({"market": m, "bin": "", "ruled_out": False})
    if not rows:
        return done("wait_obs", f"no usable {s.station} METAR yet for {day} (LST)")
    if st["age_min"] > float(P.get("max_metar_age_min", 75)):
        return done(
            "wait_obs",
            f"{s.station} newest usable METAR is {st['age_min']:.0f} min old (> "
            f"{float(P.get('max_metar_age_min', 75)):g})",
        )
    fees = eng.cfg["fees"]
    rebate = effective_rebate(fees, et(now).date())
    theta = eng.fee_theta(m)

    # ---------------- R1: Yes-lock on in-day measurable METAR precip (HANDOFF section 6 / D1)
    trig = None
    if "r1" in rules:
        trig = r1_trigger(
            rows,
            d0,
            float(P.get("r1_min_in", 0.01)),
            bool(P.get("r1_require_liquid_wx", True)),
            P.get("r1_tmin_f", 34),
        )
    if trig is not None:
        o, tot = trig
        gates.update({
            "rule": "R1",
            "trigger_ob": o["metar"],
            "trigger_ts": o["ts"],
            "trigger_total_in": tot,
            "trigger_tmpf": o["tmpf"],
        })
        if P.get("r1_require_prior_cli", True):
            prev = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            rec = eng.rain_cli.final(s.station, s.nws_location, prev, s.tz, now=now)
            gates["prior_cli"] = {"day": prev, "precip": rec["precip"], "product": rec["product"]} if rec else None
            if rec is None or rec["precip"] == "M":
                return done("skip", f"R1 trigger {tot:.2f} in but prior-day CLI ({prev}) not published/missing", "R1")
        bk = eng.check_book_state(m["slug"], eng.get_book(m["slug"]))
        if bk is None:
            return done("no_price", "R1: book unavailable/closed", "R1")
        asks, _ = bk.side("up")
        ask = asks[0][0] if asks else None
        gates["yes_ask"] = ask
        out["rows"][-1].update({"up": ask, "book": bk})
        if ask is None or not (lo - PRICE_EPS <= ask <= hi + PRICE_EPS):
            return done("no_price", f"R1 armed ({tot:.2f} in): Yes ask {ask} not in {lo*100:.0f}-{hi*100:.0f}c", "R1")
        pf = float(P.get("r1_p_fail", 0.005))
        ev = (1 - pf) - ask - theta * ask * (1 - ask) * (1 - rebate)
        gates["ev"] = ev
        if ev <= 0:
            return done("no_price", f"R1 armed: EV {ev*100:.2f}c <= 0 at {ask*100:.0f}c", "R1")
        prior_cli = gates.get("prior_cli")
        prior_cli_txt = f"prior CLI {prior_cli['precip']} in" if prior_cli is not None else "prior CLI n/a"
        out["options"] = [(ask, "up", m, bk)]
        out["info"] = {
            "p": pf,
            "rule": "R1 Yes-lock",
            "gates": gates,
            "note": (
                f"R1 {s.station} in-day METAR precip {tot:.2f} in (trigger {fmt_et(o['ts'])}, "
                f"{o['tmpf']:.0f}F, RA/DZ), {prior_cli_txt}, EV {ev*100:.2f}c"
            ),
        }
        return done("signal", f"R1 Yes @ {ask*100:.0f}c", "R1")
    if "r2" not in rules:
        return done("wait", f"R1 not triggered (in-day {st['total_in']:.2f} in); R2 not enabled for {s.station}", "R1")

    # ---------------- R2: No on a dry day (cheap checks first, forecasts only when everything else passes; D3)
    gates["rule"] = "R2"
    r2s = float(P.get("r2_start_lst_hour", 12))
    if hr < r2s:
        return done("outside_window", f"R2 starts {r2s:g}:00 LST (now {hr:.2f})", "R2")
    if st["wet_today"]:
        return done("skip", "R2: precip/trace in a METAR today", "R2")
    p_model = float(P.get("r2_p_model", 1.0))
    gates["p_model"] = p_model
    if p_model > s.p_max + P_MODEL_EPS:
        return done("skip", f"R2: p(Yes) {p_model*100:.2f}% > {s.p_max*100:g}%", "R2")
    nbr = {}
    for n in P.get("neighbors", []):
        nr = eng.rain_metar.rows(n, d0, now)
        if nr:
            nbr[n] = any(wet_any(o["metar"]) for o in nr)
    gates["neighbors_wet"] = nbr
    if not nbr:
        return done("wait_obs", "R2: no neighbour METARs today", "R2")
    if any(nbr.values()):
        return done("skip", "R2: neighbour wet today (" + ",".join(k for k, v in nbr.items() if v) + ")", "R2")
    # LAMP (IEM MOS LAV)
    try:
        rt, lav = eng.mos.latest(s.station, "LAV")
    except Exception as exc:  # noqa: BLE001
        return done("wait", f"R2: LAMP fetch failed ({type(exc).__name__})", "R2")
    lamp_age = (now - rt) / 3600 if rt else None
    fc = [(x["_ft"], x.get("ppo")) for x in lav if x.get("_ft") and now < x["_ft"] <= end + LAMP_COVER_BUFFER_SEC]
    gates["lamp"] = {
        "run_utc": datetime.fromtimestamp(rt, timezone.utc).isoformat() if rt else None,
        "age_h": round(lamp_age, 2) if lamp_age is not None else None,
        "max_ppo": max((p or 0) for _, p in fc) if fc else None,
        "n": len(fc),
    }
    if lamp_age is None or lamp_age > float(P.get("lamp_max_age_h", 2)):
        return done(
            "wait",
            f"R2: LAMP run {lamp_age if lamp_age is None else round(lamp_age, 2)} h old (> "
            f"{float(P.get('lamp_max_age_h', 2)):g} h)",
            "R2",
        )
    if not fc or max(ft for ft, _ in fc) < end - LAMP_COVER_BUFFER_SEC or any(p is None or p < 0 for _, p in fc):
        return done("wait", "R2: LAMP does not cover the rest of the day", "R2")
    if max(p for _, p in fc) > 0:
        return done("skip", f"R2: LAMP PoP {max(p for _, p in fc):g}% > 0", "R2")
    # NWS hourly PoP
    try:
        nh = eng.nws_hourly.hourly(s.station, float(P["lat"]), float(P["lon"]))
    except Exception as exc:  # noqa: BLE001
        return done("wait", f"R2: NWS hourly fetch failed ({type(exc).__name__})", "R2")
    nws_age = (now - nh["update_ts"]) / 3600 if nh.get("update_ts") else None
    pops = [pp for a, b, pp in nh["periods"] if a is not None and b is not None and b > now and a < end]
    gates["nws_hourly"] = {
        "age_h": round(nws_age, 2) if nws_age is not None else None,
        "max_pop": max(pops) if pops else None,
        "n": len(pops),
    }
    if nws_age is None or nws_age > float(P.get("nws_max_age_h", 6)):
        return done("wait", f"R2: NWS hourly forecast {nws_age if nws_age is None else round(nws_age, 1)} h old", "R2")
    if not pops:
        return done("wait", "R2: NWS hourly has no periods for the rest of the day", "R2")
    if max(pops) > float(P.get("nws_pop_max", 5)) + PRICE_EPS:
        return done("skip", f"R2: NWS hourly PoP {max(pops):g}% > {float(P.get('nws_pop_max', 5)):g}%", "R2")
    # NBM (IEM MOS NBS)
    try:
        nrt, nbs = eng.mos.latest(s.station, "NBS")
    except Exception as exc:  # noqa: BLE001
        return done("wait", f"R2: NBM fetch failed ({type(exc).__name__})", "R2")
    nbm_age = (now - nrt) / 3600 if nrt else None
    p06 = [
        x.get("p06")
        for x in nbs
        if x.get("_ft") and x["_ft"] > now and x["_ft"] - NBM_PERIOD_SEC < end and x.get("p06") is not None
    ]
    gates["nbm"] = {
        "age_h": round(nbm_age, 2) if nbm_age is not None else None,
        "max_p06": max(p06) if p06 else None,
        "n": len(p06),
    }
    if nbm_age is None or nbm_age > float(P.get("nbm_max_age_h", 12)) or not p06:
        return done("wait", f"R2: NBM unavailable/stale ({nbm_age if nbm_age is None else round(nbm_age, 1)} h)", "R2")
    if max(p06) > float(P.get("nbm_pop_max", 5)) + PRICE_EPS:
        return done("skip", f"R2: NBM PoP {max(p06):g}% > {float(P.get('nbm_pop_max', 5)):g}%", "R2")
    # Order-book price & EV
    bk = eng.check_book_state(m["slug"], eng.get_book(m["slug"]))
    if bk is None:
        return done("no_price", "R2: book unavailable/closed", "R2")
    asks, _ = bk.side("down")
    ask = asks[0][0] if asks else None
    gates["no_ask"] = ask
    out["rows"][-1].update({"down": ask, "book": bk})
    if ask is None or not (lo - PRICE_EPS <= ask <= hi + PRICE_EPS):
        return done("no_price", f"R2 armed: No ask {ask} not in {lo*100:.0f}-{hi*100:.0f}c", "R2")
    ev = (1 - p_model) - ask - theta * ask * (1 - ask) * (1 - rebate)
    gates["ev"] = ev
    if ev <= 0:
        return done("no_price", f"R2 armed: EV {ev*100:.2f}c <= 0 at {ask*100:.0f}c", "R2")
    out["options"] = [(ask, "down", m, bk)]
    out["info"] = {
        "p": p_model,
        "rule": "R2 dry-day No",
        "gates": gates,
        "note": (
            f"R2 {s.station} dry today (METAR + {len(nbr)} neighbours), LAMP 0% "
            f"({gates['lamp']['age_h']:.1f} h old), NWS hourly max {max(pops):g}%, NBM max {max(p06):g}%, "
            f"p(Yes)={p_model*100:.2f}%, EV {ev*100:.2f}c"
        ),
    }
    return done("signal", f"R2 No @ {ask*100:.0f}c", "R2")


def traded_events(eng: Engine, book: str) -> set[tuple[str, str]]:
    """(sleeve, event_slug) pairs already traded.

    Keyed per sleeve because all rain cities share one event slug (``rain-daily-DATE``);
    weather event slugs are already unique per sleeve.
    """
    return {
        (r["sleeve"], r["event_slug"])
        for r in eng.db.q("SELECT DISTINCT sleeve, event_slug FROM trades WHERE book=?", (book,))
    }


def evaluate_entries(eng: Engine, now: float) -> None:
    """Evaluate all active sleeves and books for eligible entries (HANDOFF sections 3, 5, 6, 8)."""
    for b in eng.cfg.books:
        halt = eng.halted(b.id, now)
        # A weather position blocks its sleeve until market close; rain blocks until settled.
        open_sleeves = {
            t["sleeve"]
            for t in eng.db.open_trades(b.id)
            if t["window_end"] > now or eng.is_rain(t["sleeve"])
        }
        done = eng.traded_events(b.id)
        for s in eng.cfg.active_sleeves():
            alloc = b.alloc.get(s.name, 0.0)
            if alloc <= 0 or s.name in open_sleeves:
                continue
            for ev_slug, mkts in eng.events_in_window(s, now).items():
                if (s.name, ev_slug) in done:
                    continue
                if halt:
                    eng._signal(b.id, s.name, ev_slug, "-", None, None, None, 0, "SKIP", f"daily_halt: {halt}", "-")
                    break
                res = eng.evaluate_event(s, ev_slug, mkts, now)
                if res["status"] != "signal":
                    eng._signal(
                        b.id,
                        s.name,
                        ev_slug,
                        "-",
                        None,
                        None,
                        None,
                        0,
                        "WAIT" if res["status"] in WAIT_STATUSES else "SKIP",
                        f"{res['status']}: {res['detail']}",
                        "-",
                    )
                    continue
                ask, side, m, bk = res["options"][0]
                if bk.source == "ws":
                    bk = eng.check_book_state(m["slug"], eng.confirm_book(m["slug"]))
                    if bk is None:
                        continue
                    asks, bids = bk.side(side)
                    if not asks or not (s.min_price - PRICE_EPS <= asks[0][0] <= s.max_price + PRICE_EPS):
                        continue
                    c_ask = asks[0][0]
                    c_bid = bids[0][0] if bids else None
                    info = res.get("info")
                    if info and info.get("p") is not None:
                        p_cand = float(info["p"])
                        theta = eng.fee_theta(m)
                        rebate = effective_rebate(eng.cfg["fees"], et(now).date())
                        c_ev = (1 - p_cand) - c_ask - theta * c_ask * (1 - c_ask) * (1 - rebate)
                        if c_ev <= 0:
                            eng._signal(
                                b.id,
                                s.name,
                                m["slug"],
                                side,
                                c_ask,
                                c_bid,
                                None,
                                0,
                                "WAIT",
                                f"rest-confirm: EV <= 0 at {round(c_ask * 100, 2):g}c",
                                bk.source,
                            )
                            continue
                if eng.try_enter(b, s, alloc, m, side, bk, now, res.get("info")):
                    break
