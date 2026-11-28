"""Heartbeat JSON/log contract, equity snapshots, error tracking, alerts, and scheduled reports.

See HANDOFF sections 13 (heartbeat contracts), 14 (Slack alerts & summaries), and 15 (reports).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import accounting, reports, slack
from .config import HEARTBEAT_PATH
from .util import et
from .w1 import lst_day_start

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("paper.engine")

RAIN_STATUS_TTL_SEC = 900
WS_FAIL_ALERT_THRESHOLD = 5
WS_ERROR_SNIPPET_LEN = 120
REPORT_MAX_ATTEMPTS = 3


def record_error(eng: Engine, where: str, exc: BaseException) -> None:
    """Log an exception with traceback and trigger an error-burst alert if threshold is reached."""
    now = time.time()
    eng.errors.append(now)
    log.exception("error in %s: %s", where, type(exc).__name__)
    win = float(eng.rep["error_alert_window_min"]) * 60
    recent = sum(1 for t in eng.errors if now - t <= win)
    if recent >= int(eng.rep["error_alert_threshold"]):
        eng.alert(
            "errors",
            f":rotating_light: Paper bot hit {recent} errors in the last "
            f"{int(win/60)} min (latest in {where}: {type(exc).__name__}). Check logs\\bot.log.",
        )


def alert(eng: Engine, kind: str, text: str) -> None:
    """Emit a rate-limited warning log + Slack alert (per ``kind``, ``alert_cooldown_min``)."""
    now = time.time()
    if now - eng.last_alert.get(kind, 0) < float(eng.rep["alert_cooldown_min"]) * 60:
        return
    eng.last_alert[kind] = now
    log.warning("ALERT %s", text)
    slack.post(text, eng.dry_slack)


def heartbeat(eng: Engine, now: float, heartbeat_path: Path | None = None) -> None:
    """Write ``data/heartbeat.json``, emit the 60s heartbeat log line, and record 300s equity snapshots.

    When a station's METAR running max is None (e.g. right after LST midnight), ``heartbeat.json``
    stores ``"running_max_f": null`` and the heartbeat log token is ``<STATION>=n/a``.
    """
    if eng.dry_run:
        return
    hb_path = heartbeat_path if heartbeat_path is not None else HEARTBEAT_PATH
    if now - eng.last_heartbeat >= float(eng.rep["heartbeat_sec"]):
        eng.last_heartbeat = now
        books = {}
        for b in eng.cfg.books:
            books[b.id] = {
                "name": b.name,
                "equity": round(eng.equity(b.id), 4),
                "cash": round(eng.cash(b.id), 4),
                "withdrawn": round(eng.withdrawn(b.id), 4),
                "total_value": round(eng.total_value(b.id), 4),
                "open_positions": len(eng.db.open_trades(b.id)),
                "split": b.split_text(eng.cfg),
                "halted": eng.halted(b.id, now),
            }
        metar = {}
        try:
            eng.metar.refresh(eng.wx_stations)
            for s in eng.cfg.active_sleeves():
                if not s.is_weather:
                    continue
                day = et(now).astimezone(timezone(timedelta(hours=s.lst_offset_hours))).date().isoformat()
                r = eng.metar.running(s.station, lst_day_start(day, s.lst_offset_hours), now)
                metar[s.station] = (
                    {
                        "lst_day": day,
                        "running_max_f": r["M"],
                        "last_f": r["T"],
                        "n_obs": r["n"],
                        "last_obs_utc": datetime.fromtimestamp(r["last_ts"], timezone.utc).isoformat(),
                        "source": eng.metar.last_source,
                    }
                    if r
                    else {"lst_day": day, "running_max_f": None}
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("METAR status failed: %s", type(exc).__name__)
        rain = {}
        try:
            rs = [s for s in eng.cfg.active_sleeves() if s.is_rain]
            if rs:
                eng.rain_metar.refresh(eng.rain_stations)
            held = {t["sleeve"]: t for t in eng.db.open_trades()}
            for s in rs:
                day = et(now).astimezone(timezone(timedelta(hours=s.lst_offset_hours))).date().isoformat()
                o = eng.rain_obs_state(s, day, now)
                last = eng.rain_status.get(s.name, {})
                if last.get("day") != day or now - last.get("ts", 0) > RAIN_STATUS_TTL_SEC:
                    last = {}
                t = held.get(s.name)
                rain[s.name] = {
                    "station": s.station,
                    "rules": s.params.get("rules"),
                    "lst_day": day,
                    "lst_hr": round(o["hr"], 2),
                    "metar_age_min": round(o["age_min"], 1) if o["age_min"] is not None else None,
                    "in_day_precip_in": o["total_in"],
                    "wet_today": o["wet_today"],
                    "status": ("holding #%d %s" % (t["id"], t["side_label"])) if t else last.get("status", "idle"),
                    "detail": last.get("detail", ""),
                }
        except Exception as exc:  # noqa: BLE001
            log.warning("rain status failed: %s", type(exc).__name__)
        cash_flows = {}
        for b in eng.cfg.books:
            cf = accounting.cash_flow_summary(eng.db, b.id)
            if cf["n_flows"] > 0 or cf["auto_withdrawals_total"] > 0:
                cash_flows[b.id] = {
                    "contributed": round(cf["contributed"], 4),
                    "net_deposits": round(cf["net_deposits"], 4),
                    "deposits_total": round(cf["deposits_total"], 4),
                    "manual_withdrawals_total": round(cf["manual_withdrawals_total"], 4),
                    "manual_profit_total": round(cf["manual_profit_total"], 4),
                    "manual_capital_total": round(cf["manual_capital_total"], 4),
                    "auto_withdrawals_total": round(cf["auto_withdrawals_total"], 4),
                }
        info = {
            "ts": now,
            "pid": os.getpid(),
            "books": books,
            "metar": metar,
            "rain_enabled": eng.cfg.rain_enabled,
            "rain": rain,
            "ws_connected": eng.stream.connected,
            "ws_enabled": eng.stream.enabled,
            "ws_subscribed": sorted(eng.stream.subscribed),
            "markets_tracked": len(eng.markets),
            "rest_requests": eng.rest.request_count,
        }
        if cash_flows:
            info["cash_flows"] = cash_flows
        tmp = hb_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info, indent=1))
        os.replace(tmp, hb_path)
        log.info(
            "heartbeat %s | metar %s | rain %s | ws=%s subs=%d markets=%d reqs=%d",
            " | ".join(
                f"book {k}: equity=${v['equity']:.2f} cash=${v['cash']:.2f} total=${v['total_value']:.2f} "
                f"open={v['open_positions']}{' HALTED' if v['halted'] else ''}"
                for k, v in books.items()
            ),
            " ".join(
                f"{k}={v.get('running_max_f')}F" if v.get("running_max_f") is not None else f"{k}=n/a"
                for k, v in metar.items()
            )
            or "-",
            (
                " ".join(
                    f"{v['station']}:{v['in_day_precip_in']:.2f}in{'/wet' if v['wet_today'] else '/dry'}:{v['status']}"
                    for v in rain.values()
                )
                or "-"
            )
            if eng.cfg.rain_enabled
            else "OFF",
            "up" if eng.stream.connected else ("off" if not eng.stream.enabled else "down"),
            len(eng.stream.subscribed),
            len(eng.markets),
            eng.rest.request_count,
        )
        if eng.stream.enabled and eng.stream.consecutive_failures >= WS_FAIL_ALERT_THRESHOLD:
            eng.alert(
                "ws",
                f":warning: Polymarket US websocket keeps failing ({eng.stream.consecutive_failures} "
                f"in a row: {eng.stream.last_error[:WS_ERROR_SNIPPET_LEN]}). Falling back to REST polling.",
            )
    if now - eng.last_snapshot >= float(eng.rep["snapshot_sec"]):
        eng.last_snapshot = now
        for b in eng.cfg.books:
            peak, dd = eng.update_peak(b.id)
            eng.db.x(
                "INSERT INTO equity_snapshots(book,ts,cash,open_cost,equity,withdrawn,total_value,peak_total,"
                "drawdown,open_positions,ws_connected,requests) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    b.id,
                    now,
                    eng.cash(b.id),
                    eng.open_cost(b.id),
                    eng.equity(b.id),
                    eng.withdrawn(b.id),
                    eng.total_value(b.id),
                    peak,
                    dd,
                    len(eng.db.open_trades(b.id)),
                    int(eng.stream.connected),
                    eng.rest.request_count,
                ),
            )


def _send_report(eng: Engine, kind: str, state_key: str, today: str, text: str) -> None:
    """Post a scheduled report and mark ``state_key`` sent on success, dry/unconfigured, or max retries."""
    attempts_map = getattr(eng, "report_attempts", None)
    if attempts_map is None:
        attempts_map = {}
        eng.report_attempts = attempts_map
    ok = bool(slack.post(text, eng.dry_slack))
    configured = (not eng.dry_slack) and slack.is_configured()
    if ok or not configured:
        eng.db.set(state_key, today)
        attempts_map.pop((kind, today), None)
        return
    key = (kind, today)
    attempts = attempts_map.get(key, 0) + 1
    attempts_map[key] = attempts
    if attempts >= REPORT_MAX_ATTEMPTS:
        log.warning(
            "%s report Slack post failed %d times for %s; marking sent to avoid further retries",
            kind,
            attempts,
            today,
        )
        eng.db.set(state_key, today)
        attempts_map.pop(key, None)


def check_reports(eng: Engine, now: float) -> None:
    """Post daily (20:00 ET) and weekly (Thursday 20:00 ET) summaries once per ET date (HANDOFF section 14, D14)."""
    if eng.dry_run:
        return
    n = et(now)
    today = n.date().isoformat()
    if n.hour >= int(eng.rep["daily_hour"]) and eng.db.get("last_daily") != today:
        _send_report(eng, "daily", "last_daily", today, reports.daily_summary(eng, now))
    if (
        n.weekday() == int(eng.rep["weekly_weekday"])
        and n.hour >= int(eng.rep["weekly_hour"])
        and eng.db.get("last_weekly") != today
    ):
        text, path = reports.weekly_report(eng, now)
        _send_report(eng, "weekly", "last_weekly", today, text + f"\n_Report file: reports\\{path.name}_")
