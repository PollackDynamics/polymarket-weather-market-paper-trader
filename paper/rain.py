"""Rain sleeves (approved 2026-11-26, V22 without Miami): Polymarket US series 582, RAINCLI contracts only.

Contract (RAINCLI, slugs raincli-rain-daily-YYYY-MM-DD-<station>): Yes if the governing NWS Daily Climate Report
shows PRECIPITATION >= 0.01 in for the LST climate day. Trace = No; missing ("M") = No.

R1 (Yes-lock): in-day measurable METAR precip (P-group increments proven to start at/after LST midnight, so the
  ~12:51 AM report's pre-midnight rain is skipped) >= 0.01 in, an RA/DZ code in that accumulation period,
  temperature >= 34F at the trigger ob, and the prior day's final CLI published (not missing).
  EV uses p_fail = 0.5%.
R2 (No): from 12:00 LST, no precip or trace in any METAR today, LAMP hourly PoP 0% for the rest of the day from a
  run <= 2 h old, NWS hourly PoP <= 5% (forecast updated <= 6 h ago), NBM (NBS) p06 <= 5%, neighbour stations dry
  today, calibrated p(Yes) <= 1%.
Ported from the backtest (/workspace/pm-vol/rain_followup_lib.py, rain_followup_part3.py V22). Read-only GETs.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from .weather import final_after

log = logging.getLogger("paper.rain")
UA = "pmus-paper-bot/3.2 (paper trading research)"
TRACE = 0.0001
RAIN_ALLOWED_STATIONS = {"KLAX", "KSFO", "KPHL", "KNYC", "KMDW"}   # Miami removed entirely (2026-11-26)
WETRX = re.compile(r"(^|[\s\-\+])(VC)?(SH|TS|FZ)?(RA|DZ|SN|UP|PL|GR|GS)")
LIQRX = re.compile(r"(^|[\s\-\+])(SH|TS|FZ)?(RA|DZ)")
RMK_WET = re.compile(r"\b(?:SH|TS|FZ)?(?:RA|DZ|SN|UP|PL|GR|GS)B\d{2,4}")

_P_GROUP_RE = re.compile(r"\sP(\d{4}|////)\b")
_IEM_PRODUCT_RE = re.compile(r"(\d{12})-")
_NWS_SUMMARY_RE = re.compile(r"CLIMATE SUMMARY FOR ([A-Z]+) (\d{1,2}) (\d{4})")
_NWS_PRECIP_RE = re.compile(r"PRECIPITATION \(IN\)\s*\n\s*(?:YESTERDAY|TODAY)\s+(\S+)")
_METAR_RETENTION_SEC = 36 * 3600


# ------------------------------------------------------------------ METAR text helpers (identical to the backtest)
def body(raw: str) -> str:
    """Return the main METAR text before the ``RMK`` section."""
    return (raw or "").split(" RMK")[0]


def is_routine(raw: str) -> bool:
    """Return True for routine hourly METARs (marked by an ``SLP`` group that resets the P-group counter)."""
    return " SLP" in (raw or "")


def parse_p(raw: str) -> float | None:
    """Hourly precip group Pdddd in remarks (hundredths of an inch). P0000 = trace. None if absent/unknown."""
    parts = (raw or "").split(" RMK", 1)
    if len(parts) < 2:
        return None
    match = _P_GROUP_RE.search(" " + parts[1])
    if not match or match.group(1) == "////":
        return None
    val = int(match.group(1)) / 100.0
    return val if val > 0 else TRACE


def liquid_wx(raw: str) -> bool:
    """Return True when the METAR body contains a liquid rain/drizzle present-weather code."""
    return bool(LIQRX.search(" " + body(raw)))


def wet_any(raw: str) -> bool:
    """Any precipitation evidence: P group (incl. trace), a precip weather code, or a precip-began remark."""
    return parse_p(raw) is not None or bool(WETRX.search(" " + body(raw))) or bool(RMK_WET.search(raw or ""))


def in_day_track(rows: list[dict[str, Any]], d0: float) -> Iterator[tuple[dict[str, Any], float, list[dict[str, Any]]]]:
    """Yield ``(obs, lower_bound_in_day_measurable_total, period_obs)`` across chronological METAR rows.

    Only measurable precipitation (>= 0.01 in) is accumulated; trace (P0000) is excluded from totals.
    The first accumulation period straddling LST midnight (``d0``) uses incremental differences from its
    first in-day reading so pre-midnight rainfall is not counted.
    """
    completed = 0.0
    started_inday = False
    base: float | None = None
    period_obs: list[dict[str, Any]] = []
    for obs in rows:
        raw_p = obs["p"]
        precip = raw_p if raw_p is not None and raw_p >= 0.01 - 1e-9 else 0.0
        period_obs.append(obs)
        if started_inday:
            contrib = precip
        else:
            if base is None:
                base, contrib = precip, 0.0
            else:
                contrib = max(0.0, precip - base)
        yield obs, round(completed + contrib, 4), period_obs
        if is_routine(obs["metar"]):
            completed += contrib
            started_inday = obs["ts"] >= d0
            base = None
            period_obs = []


def r1_trigger(
    rows: list[dict[str, Any]],
    d0: float,
    min_amt: float = 0.01,
    wxgate: bool = True,
    tmin: float | None = 34.0,
) -> tuple[dict[str, Any], float] | None:
    """Return the first ``(obs, in_day_total)`` meeting all R1 Yes-lock criteria, or None."""
    for obs, total, period_obs in in_day_track(rows, d0):
        if total >= min_amt - 1e-9:
            if wxgate and not any(liquid_wx(x["metar"]) for x in period_obs):
                continue
            if tmin is not None and (obs["tmpf"] is None or obs["tmpf"] < tmin):
                continue
            return obs, total
    return None


def in_day_total(rows: list[dict[str, Any]], d0: float) -> float:
    """Return the latest lower-bound in-day measurable precipitation total (inches)."""
    total = 0.0
    for _, step_total, _ in in_day_track(rows, d0):
        total = step_total
    return total


def _iso(ts: str | None) -> float | None:
    """Parse an ISO-8601 timestamp string into a UTC epoch float, or None on empty/invalid input."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _prune_old_obs(obs_by_station: dict[str, dict[int, dict[str, Any]]], cutoff: float) -> None:
    """Drop cached observations older than ``cutoff`` epoch seconds."""
    for station_obs in obs_by_station.values():
        for ts in [t for t in station_obs if t < cutoff]:
            station_obs.pop(ts)


class _Http:
    """Thin read-only HTTP GET session shared by rain weather data sources."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        self.errors = 0

    def get(self, url: str, **kw: Any) -> requests.Response:
        resp = self.session.get(url, timeout=kw.pop("timeout", 30), **kw)
        resp.raise_for_status()
        return resp


# ------------------------------------------------------------------ live sources
class RainMetarSource(_Http):
    """Raw METAR/SPECI per station (rain stations + neighbours): ``{ts: {'metar', 'p', 'tmpf'}}``."""

    def __init__(self, awc_url: str, iem_url: str, poll_sec: float = 120, lag_sec: int = 600) -> None:
        super().__init__()
        self.awc_url = awc_url
        self.iem_url = iem_url
        self.poll_sec = poll_sec
        self.lag_sec = lag_sec
        self.obs: dict[str, dict[int, dict[str, Any]]] = {}
        self.last_fetch = 0.0
        self.last_source = ""

    @staticmethod
    def _rec(raw: str, tmpf: float | None) -> dict[str, Any]:
        return {"metar": raw, "p": parse_p(raw), "tmpf": tmpf}

    def _awc(self, stations: list[str]) -> dict[str, dict[int, dict[str, Any]]]:
        resp = self.get(self.awc_url, params={"ids": ",".join(stations), "format": "json", "hours": 30})
        out: dict[str, dict[int, dict[str, Any]]] = {s: {} for s in stations}
        for item in resp.json() or []:
            station = item.get("icaoId")
            obs_ts = item.get("obsTime")
            raw_ob = item.get("rawOb")
            if station in out and obs_ts is not None and raw_ob:
                temp_c = item.get("temp")
                tmpf = None if temp_c is None else round(float(temp_c) * 9 / 5 + 32, 1)
                out[station][int(obs_ts)] = self._rec(raw_ob, tmpf)
        return out

    def _iem(self, stations: list[str]) -> dict[str, dict[int, dict[str, Any]]]:
        now = datetime.now(timezone.utc)
        start, end = now - timedelta(hours=30), now + timedelta(hours=1)
        params: list[tuple[str, Any]] = [
            ("station", s[1:] if s.startswith("K") else s) for s in stations
        ] + [
            ("data", "tmpf"),
            ("data", "metar"),
            ("tz", "Etc/UTC"),
            ("format", "onlycomma"),
            ("latlon", "no"),
            ("missing", "M"),
            ("report_type", "3"),
            ("report_type", "4"),
            ("year1", start.year),
            ("month1", start.month),
            ("day1", start.day),
            ("hour1", start.hour),
            ("year2", end.year),
            ("month2", end.month),
            ("day2", end.day),
            ("hour2", end.hour),
        ]
        resp = self.get(self.iem_url, params=params, timeout=60)
        out: dict[str, dict[int, dict[str, Any]]] = {s: {} for s in stations}
        for line in resp.text.splitlines()[1:]:
            parts = line.split(",", 3)
            if len(parts) < 4:
                continue
            station = "K" + parts[0] if "K" + parts[0] in out else parts[0]
            if station not in out or not parts[3] or parts[3] == "M":
                continue
            obs_ts = int(datetime.strptime(parts[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
            tmpf = None if parts[2] in ("M", "") else float(parts[2])
            out[station][obs_ts] = self._rec(parts[3], tmpf)
        return out

    def refresh(self, stations: list[str], force: bool = False) -> None:
        """Poll AWC METAR (with IEM ASOS fallback) and merge into the rolling 36-hour cache."""
        if not stations or (not force and time.time() - self.last_fetch < self.poll_sec):
            return
        self.last_fetch = time.time()
        try:
            fetched = self._awc(stations)
            self.last_source = "aviationweather.gov METAR"
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log.warning("rain AWC METAR fetch failed (%s); falling back to IEM ASOS", type(exc).__name__)
            try:
                fetched = self._iem(stations)
                self.last_source = "IEM ASOS (fallback)"
            except Exception as exc2:  # noqa: BLE001
                self.errors += 1
                log.warning("rain IEM ASOS fetch failed too (%s)", type(exc2).__name__)
                return
        for station, station_obs in fetched.items():
            self.obs.setdefault(station, {}).update(station_obs)
        _prune_old_obs(self.obs, time.time() - _METAR_RETENTION_SEC)

    def rows(self, station: str, start: float, asof: float) -> list[dict[str, Any]]:
        """Obs with valid time in [start, asof - lag], oldest first."""
        cutoff = asof - self.lag_sec
        return [
            dict(rec, ts=ts)
            for ts, rec in sorted((self.obs.get(station) or {}).items())
            if start <= ts <= cutoff
        ]


class MosSource(_Http):
    """IEM MOS archive JSON (latest run): LAV = LAMP (hourly ppo), NBS = NBM short-range (6-h p06)."""

    def __init__(self, url: str = "https://mesonet.agron.iastate.edu/api/1/mos.json", ttl: float = 600) -> None:
        super().__init__()
        self.url = url
        self.ttl = ttl
        self.cache: dict[tuple[str, str], tuple[float, float | None, list[dict[str, Any]]]] = {}

    def latest(self, station: str, model: str) -> tuple[float | None, list[dict[str, Any]]]:
        """Return ``(runtime_ts, forecast_rows)`` for the latest MOS model run (TTL-cached)."""
        key = (station, model)
        cached = self.cache.get(key)
        if cached and time.time() - cached[0] < self.ttl:
            return cached[1], cached[2]
        rows = self.get(self.url, params={"station": station, "model": model}).json().get("data") or []
        runtimes = sorted({row.get("runtime_utc") for row in rows if row.get("runtime_utc")})
        latest_rt = runtimes[-1] if runtimes else None
        rows = [row for row in rows if row.get("runtime_utc") == latest_rt]
        rt_ts = _iso(latest_rt + "Z") if latest_rt else None
        for row in rows:
            row["_ft"] = _iso((row.get("ftime_utc") or "") + "Z")
        self.cache[key] = (time.time(), rt_ts, rows)
        return rt_ts, rows


class NwsHourly(_Http):
    """api.weather.gov hourly forecast PoP (gridpoint forecastHourly) + its updateTime."""

    def __init__(self, base: str = "https://api.weather.gov", ttl: float = 600) -> None:
        super().__init__()
        self.base = base.rstrip("/")
        self.ttl = ttl
        self.session.headers["Accept"] = "application/geo+json"
        self.points: dict[str, str] = {}
        self.cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def hourly(self, station: str, lat: float, lon: float) -> dict[str, Any]:
        """Return ``{'update_ts': ..., 'periods': [(start_ts, end_ts, pop_pct), ...]}`` (TTL-cached)."""
        cached = self.cache.get(station)
        if cached and time.time() - cached[0] < self.ttl:
            return cached[1]
        if station not in self.points:
            point_props = self.get(f"{self.base}/points/{lat:.4f},{lon:.4f}").json()["properties"]
            self.points[station] = point_props["forecastHourly"]
        props = self.get(self.points[station]).json()["properties"]
        periods: list[tuple[float | None, float | None, float]] = []
        for item in props.get("periods") or []:
            pop = (item.get("probabilityOfPrecipitation") or {}).get("value")
            periods.append((
                _iso(item.get("startTime")),
                _iso(item.get("endTime")),
                0.0 if pop is None else float(pop),
            ))
        rec = {"update_ts": _iso(props.get("updateTime")), "periods": periods}
        self.cache[station] = (time.time(), rec)
        return rec


class RainCli(_Http):
    """Daily Climate Report precipitation (IEM CLI JSON; api.weather.gov CLI text fallback)."""

    MONTHS = {
        month: idx
        for idx, month in enumerate(
            [
                "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE",
                "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
            ],
            1,
        )
    }

    def __init__(self, iem_url: str, nws_url: str, ttl: float = 900) -> None:
        super().__init__()
        self.iem_url = iem_url
        self.nws_url = nws_url.rstrip("/")
        self.ttl = ttl
        self.cache: dict[tuple[str, str], dict[str, Any]] = {}
        self.last: dict[str, float] = {}

    @staticmethod
    def _val(v: Any) -> float | str:
        """Convert CLI precip token to float inches, ``TRACE``, or ``'M'`` for missing."""
        if v in (None, "", "M", "MM"):
            return "M"
        if v in ("T", "t"):
            return TRACE
        try:
            return float(v)
        except (TypeError, ValueError):
            return "M"

    def _iem(self, station: str, year: int) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        results = self.get(self.iem_url, params={"station": station, "year": year}).json().get("results") or []
        for item in results:
            match = _IEM_PRODUCT_RE.match(item.get("product") or "")
            if not match:
                continue
            issued = datetime.strptime(match.group(1), "%Y%m%d%H%M").replace(tzinfo=timezone.utc).timestamp()
            out[item["valid"]] = {
                "precip": self._val(item.get("precip")),
                "issued": issued,
                "product": item.get("product"),
                "source": "IEM CLI",
            }
        return out

    def _nws(self, location: str, limit: int = 6) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        graph = (
            self.get(
                f"{self.nws_url}/products/types/CLI/locations/{location}",
                headers={"Accept": "application/ld+json"},
            )
            .json()
            .get("@graph")
            or []
        )
        for item in graph[:limit]:
            issued = _iso(item.get("issuanceTime"))
            if issued is None:
                continue
            text = self.get(f"{self.nws_url}/products/{item['id']}").json().get("productText") or ""
            summary_match = _NWS_SUMMARY_RE.search(text)
            precip_match = _NWS_PRECIP_RE.search(text)
            if not (summary_match and precip_match and summary_match.group(1) in self.MONTHS):
                continue
            day = date(
                int(summary_match.group(3)),
                self.MONTHS[summary_match.group(1)],
                int(summary_match.group(2)),
            ).isoformat()
            prev = out.get(day)
            if prev is None or issued > prev["issued"]:
                out[day] = {
                    "precip": self._val(precip_match.group(1)),
                    "issued": issued,
                    "product": item["id"],
                    "source": "NWS CLI",
                }
        return out

    def refresh(self, station: str, location: str, day: str, force: bool = False) -> None:
        """Fetch daily CLI precip from IEM (falling back to api.weather.gov if ``day`` is absent)."""
        if not force and time.time() - self.last.get(station, 0) < self.ttl and (station, day) in self.cache:
            return
        self.last[station] = time.time()
        fetched: dict[str, dict[str, Any]] = {}
        try:
            fetched = self._iem(station, int(day[:4]))
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log.warning("IEM CLI (rain) fetch failed for %s (%s)", station, type(exc).__name__)
        if day not in fetched and location:
            try:
                fetched.update({k: v for k, v in self._nws(location).items() if k not in fetched})
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                log.warning("NWS CLI (rain) fetch failed for %s (%s)", location, type(exc).__name__)
        for climate_day, rec in fetched.items():
            self.cache[(station, climate_day)] = rec

    def final(self, station: str, location: str, day: str, tz: str, now: float | None = None) -> dict[str, Any] | None:
        """Final CLI for the climate day (issued after the local midnight ending it), else None."""
        now = time.time() if now is None else now
        self.refresh(station, location, day)
        rec = self.cache.get((station, day))
        if not rec or rec["issued"] < final_after(day, tz).timestamp() or rec["issued"] > now:
            return None
        return rec


def cli_yes(precip: Any) -> bool:
    """Return True if a CLI precipitation value settles RAINCLI Yes (>= 0.01 in measurable)."""
    return isinstance(precip, (int, float)) and precip >= 0.01 - 1e-9
