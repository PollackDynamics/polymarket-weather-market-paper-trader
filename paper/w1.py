"""W1 pre-close weather rule (approved 2026-11-26): live METAR running max + calibrated error model.

Ported unchanged from the backtest (/workspace/pm-vol/premid_backtest.py, Model trained 2020-01..2026-03-31,
counts exported to paper/w1_model.json):
  P(CLI high - M = e | station, int(LST hour), cooling bucket(M - T)), where
  M = round-half-up of the running max of METAR temps (whole F) in the LST climate day, using only obs
      with valid time <= now - 10 min; T = the latest such obs.
  Bucket table falls back to the (station, hour) table when it has < 200 samples; p floor = 1/(n+1).
Rule: buy No on a bin when p(Yes) <= 1%, the No ask is 90-97c and (1-p) - ask - net fee > 0,
from 10:00 LST until 1 minute before the LST-midnight close.

Obs source: aviationweather.gov METAR JSON (NWS AWC); fallback: IEM ASOS (the training source). Read-only GETs.
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from .weather import bin_contains

log = logging.getLogger("paper.w1")
UA = "pmus-paper-bot/3.1 (paper trading research)"
MODEL_PATH = Path(__file__).resolve().parent / "w1_model.json"
_METAR_RETENTION_SEC = 36 * 3600


def rnd(x: float) -> int:
    """Round half up to the nearest whole integer (matches IEM ASOS ``tmpf`` rounding)."""
    return int(math.floor(x + 0.5))


def dbucket(d: float) -> int:
    """Map cooling drop ``M - T`` (deg F) to the W1 empirical error bucket (0..3)."""
    if d <= 1:
        return 0
    if d <= 4:
        return 1
    if d <= 8:
        return 2
    return 3


def lst_day_start(climate_day: str, lst_offset_hours: int) -> float:
    """Unix ts of 00:00 local STANDARD time on the climate day (NWS climate-day clock)."""
    day = date.fromisoformat(climate_day)
    return datetime(day.year, day.month, day.day, tzinfo=timezone(timedelta(hours=lst_offset_hours))).timestamp()


class W1Model:
    """Empirical conditional distribution of ``CLI_high - running_max`` loaded from ``w1_model.json``."""

    def __init__(self, path: Path = MODEL_PATH) -> None:
        raw = json.loads(path.read_text())
        self.meta: dict[str, Any] = raw["meta"]
        self.emax = int(self.meta["emax"])
        self.emin = int(self.meta["emin"])
        self.min_n = int(self.meta["min_bucket_n"])
        self.c: dict[str, dict[int, int]] = {k: {int(e): v for e, v in d.items()} for k, d in raw["c"].items()}
        self.ch: dict[str, dict[int, int]] = {k: {int(e): v for e, v in d.items()} for k, d in raw["ch"].items()}

    def dist(self, st: str, hr: float, d: float) -> tuple[dict[int, float], int]:
        """Return ``(error_probs, sample_count)`` for ``(station, int(LST hour), cooling_drop)``."""
        counts = self.c.get(f"{st}|{int(hr)}|{dbucket(d)}")
        if not counts or sum(counts.values()) < self.min_n:
            counts = self.ch.get(f"{st}|{int(hr)}") or {}
        sample_count = sum(counts.values())
        return ({err: cnt / sample_count for err, cnt in counts.items()} if sample_count else {}), sample_count

    def p_yes(
        self,
        st: str,
        hr: float,
        M: int,
        T: float,
        kind: str,
        lo: int | None,
        hi: int | None,
    ) -> tuple[float, int]:
        """Estimate ``P(CLI high in bin)`` with Laplace floor ``1 / (n + 1)`` and return ``(p, n)``."""
        error_dist, sample_count = self.dist(st, hr, M - T)
        if sample_count == 0:
            return 1.0, 0
        prob = 0.0
        for err, mass in error_dist.items():
            temp = M + err
            if err == self.emax:
                if kind == "ge" or (kind == "range" and hi is not None and hi >= temp):
                    prob += mass
                continue
            if err == self.emin:
                if kind == "le" or (kind == "range" and lo is not None and lo <= temp):
                    prob += mass
                continue
            if bin_contains(kind, lo, hi, temp):
                prob += mass
        return max(prob, 1.0 / (sample_count + 1)), sample_count


class MetarSource:
    """Recent METAR/SPECI temps per station, converted to whole F exactly like IEM's tmpf (round half up)."""

    def __init__(
        self,
        awc_url: str = "https://aviationweather.gov/api/data/metar",
        iem_url: str = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py",
        poll_sec: float = 120,
        lag_sec: int = 600,
    ) -> None:
        self.awc_url = awc_url
        self.iem_url = iem_url
        self.poll_sec = poll_sec
        self.lag_sec = lag_sec
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        self.obs: dict[str, dict[int, int]] = {}  # station -> {obs_ts: temp_F}
        self.last_fetch = 0.0
        self.last_source = ""
        self.errors = 0

    def _awc(self, stations: list[str]) -> dict[str, dict[int, int]]:
        resp = self.session.get(
            self.awc_url,
            params={"ids": ",".join(stations), "format": "json", "hours": 30},
            timeout=30,
        )
        resp.raise_for_status()
        out: dict[str, dict[int, int]] = {s: {} for s in stations}
        for item in resp.json() or []:
            station = item.get("icaoId")
            obs_ts = item.get("obsTime")
            temp_c = item.get("temp")
            if station in out and obs_ts is not None and temp_c is not None:
                temp_f = float(temp_c) * 9 / 5 + 32
                if -40 <= temp_f <= 130:
                    out[station][int(obs_ts)] = rnd(temp_f)
        return out

    def _iem(self, stations: list[str]) -> dict[str, dict[int, int]]:
        now = datetime.now(timezone.utc)
        start, end = now - timedelta(hours=30), now + timedelta(hours=1)
        params: list[tuple[str, Any]] = [
            ("station", s[1:] if s.startswith("K") else s) for s in stations
        ] + [
            ("data", "tmpf"),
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
        resp = self.session.get(self.iem_url, params=params, timeout=60)
        resp.raise_for_status()
        out: dict[str, dict[int, int]] = {s: {} for s in stations}
        for line in resp.text.splitlines()[1:]:
            parts = line.split(",")
            if len(parts) < 3 or parts[2] in ("M", ""):
                continue
            station = "K" + parts[0] if "K" + parts[0] in out else parts[0]
            if station not in out:
                continue
            obs_ts = int(datetime.strptime(parts[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
            out[station][obs_ts] = rnd(float(parts[2]))
        return out

    def refresh(self, stations: list[str], force: bool = False) -> None:
        """Poll AWC METAR (with IEM ASOS fallback) and merge into the rolling 36-hour cache."""
        if not force and time.time() - self.last_fetch < self.poll_sec:
            return
        self.last_fetch = time.time()
        fetched: dict[str, dict[int, int]] | None = None
        try:
            fetched = self._awc(stations)
            self.last_source = "aviationweather.gov METAR"
            if not all(fetched.values()):
                raise ValueError("empty station list")
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log.warning("AWC METAR fetch failed (%s); falling back to IEM ASOS", type(exc).__name__)
            try:
                fetched = self._iem(stations)
                self.last_source = "IEM ASOS (fallback)"
            except Exception as exc2:  # noqa: BLE001
                self.errors += 1
                log.warning("IEM ASOS fetch failed too (%s)", type(exc2).__name__)
                return
        cutoff = time.time() - _METAR_RETENTION_SEC
        for station, station_obs in fetched.items():
            cur = self.obs.setdefault(station, {})
            cur.update(station_obs)
            for ts in [t for t in cur if t < cutoff]:
                cur.pop(ts)

    def running(self, station: str, day_start: float, asof: float) -> dict[str, Any] | None:
        """Running max over obs in [day_start, asof - lag]. Returns {M, T, n, last_ts} or None."""
        cutoff = asof - self.lag_sec
        rows = sorted(
            (ts, temp_f)
            for ts, temp_f in (self.obs.get(station) or {}).items()
            if day_start <= ts <= cutoff
        )
        if not rows:
            return None
        max_raw = max(temp_f for _, temp_f in rows)
        return {
            "M": rnd(max_raw),
            "T": float(rows[-1][1]),
            "n": len(rows),
            "last_ts": rows[-1][0],
            "max_raw": max_raw,
        }
