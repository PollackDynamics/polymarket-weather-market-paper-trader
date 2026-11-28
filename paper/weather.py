"""Official NWS daily high (Climatological Report, Daily = "CLI") for the weather sleeves.

Primary source: Iowa Environmental Mesonet JSON (the same CLI product data the backtest used).
Fallback: api.weather.gov CLI products (raw NWS text). Read-only GETs; not market data.

A report only counts as POSTED for climate day D if it was issued after local midnight that ends D
(the final daily report). Same-day preliminary CLIs (e.g. the ~5 PM local one) are ignored.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("paper.weather")
UA = "pmus-paper-bot/3.0 (paper trading research; contact via Polymarket #polymarket)"

_BIN_LE_RE = re.compile(r"(-?\d+)\s*(?:f)?\s*or\s*(below|under)")
_BIN_GE_RE = re.compile(r"(-?\d+)\s*(?:f)?\s*or\s*(above|higher|over)")
_BIN_RANGE_RE = re.compile(r"(-?\d+)\s*to\s*(-?\d+)")
_BIN_LE_SYM_RE = re.compile(r"(?:less than or equal to|<=|at most)\s*(-?\d+)")
_BIN_GE_SYM_RE = re.compile(r"(?:greater than or equal to|>=|at least)\s*(-?\d+)")
_CLIMATE_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_IEM_PRODUCT_RE = re.compile(r"(\d{12})-")
_NWS_SUMMARY_RE = re.compile(r"CLIMATE SUMMARY FOR ([A-Z]+) (\d{1,2}) (\d{4})")
_NWS_MAX_RE = re.compile(r"^\s*MAXIMUM\s+(-?\d+)", re.M)


# ------------------------------------------------------------------ bins (identical to the backtest)
def parse_bin(title: str) -> tuple[str, int | None, int | None]:
    """Market titles are inclusive whole-degree bins: '45 to 46', '44 or below', '53 or above'."""
    text = (title or "").replace("°", "").replace("º", "").strip().lower()
    match = _BIN_LE_RE.search(text)
    if match:
        return ("le", None, int(match.group(1)))
    match = _BIN_GE_RE.search(text)
    if match:
        return ("ge", int(match.group(1)), None)
    match = _BIN_RANGE_RE.search(text)
    if match:
        lo_val, hi_val = int(match.group(1)), int(match.group(2))
        return ("range", min(lo_val, hi_val), max(lo_val, hi_val))
    match = _BIN_LE_SYM_RE.search(text)
    if match:
        return ("le", None, int(match.group(1)))
    match = _BIN_GE_SYM_RE.search(text)
    if match:
        return ("ge", int(match.group(1)), None)
    return ("unknown", None, None)


def bin_contains(kind: str, lo: int | None, hi: int | None, temp: int | None) -> bool:
    """Return True if whole-degree ``temp`` falls inside the parsed bin ``(kind, lo, hi)``."""
    if temp is None or kind == "unknown":
        return False
    if kind == "le":
        return temp <= hi  # type: ignore[operator]
    if kind == "ge":
        return temp >= lo  # type: ignore[operator]
    if kind == "range":
        return lo <= temp <= hi  # type: ignore[operator]
    return False


def bin_text(b: tuple[str, int | None, int | None]) -> str:
    """Format a parsed bin tuple as compact human text (e.g. ``<=44F``, ``>=53F``, ``45-46F``)."""
    kind, lo, hi = b
    return {"le": f"<={hi}F", "ge": f">={lo}F", "range": f"{lo}-{hi}F"}.get(kind, "?")


def climate_date(event_slug: str) -> str | None:
    """Extract the ``YYYY-MM-DD`` climate date embedded in an event slug, or None."""
    match = _CLIMATE_DATE_RE.search(event_slug or "")
    return match.group(1) if match else None


def final_after(climate_day: str, tz: str) -> datetime:
    """Local midnight ending the climate day (a final CLI is issued after this)."""
    next_day = date.fromisoformat(climate_day) + timedelta(days=1)
    return datetime(next_day.year, next_day.month, next_day.day, tzinfo=ZoneInfo(tz))


# ------------------------------------------------------------------ CLI source
class CliSource:
    """Cached NWS Daily Climate Report high temperatures (IEM JSON with api.weather.gov fallback)."""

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

    def __init__(self, iem_url: str, nws_url: str, poll_sec: float = 300) -> None:
        self.iem_url = iem_url
        self.nws_url = nws_url.rstrip("/")
        self.poll_sec = poll_sec
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        self.cache: dict[tuple[str, str], dict[str, Any]] = {}  # (station, climate_day) -> record
        self.last_fetch: dict[str, float] = {}
        self.errors = 0

    def _iem(self, station: str, year: int) -> dict[str, dict[str, Any]]:
        resp = self.session.get(self.iem_url, params={"station": station, "year": year}, timeout=30)
        resp.raise_for_status()
        out: dict[str, dict[str, Any]] = {}
        for item in resp.json().get("results") or []:
            high = item.get("high")
            if high in ("M", "", None):
                continue
            product = item.get("product") or ""
            match = _IEM_PRODUCT_RE.match(product)
            if not match:
                continue
            issued = datetime.strptime(match.group(1), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
            out[item["valid"]] = {
                "high": int(float(high)),
                "issued": issued.timestamp(),
                "product": product,
                "source": "IEM CLI",
            }
        return out

    def _nws(self, location: str, limit: int = 6) -> dict[str, dict[str, Any]]:
        resp = self.session.get(f"{self.nws_url}/products/types/CLI/locations/{location}", timeout=30)
        resp.raise_for_status()
        out: dict[str, dict[str, Any]] = {}
        for item in (resp.json().get("@graph") or [])[:limit]:
            prod_resp = self.session.get(f"{self.nws_url}/products/{item['id']}", timeout=30)
            if prod_resp.status_code != 200:
                continue
            text = prod_resp.json().get("productText") or ""
            summary_match = _NWS_SUMMARY_RE.search(text)
            max_match = _NWS_MAX_RE.search(text)
            if not (summary_match and max_match and summary_match.group(1) in self.MONTHS):
                continue
            day = date(
                int(summary_match.group(3)),
                self.MONTHS[summary_match.group(1)],
                int(summary_match.group(2)),
            ).isoformat()
            issued = datetime.fromisoformat(item["issuanceTime"].replace("Z", "+00:00")).timestamp()
            prev = out.get(day)
            if prev is None or issued > prev["issued"]:
                out[day] = {
                    "high": int(max_match.group(1)),
                    "issued": issued,
                    "product": item["id"],
                    "source": "NWS CLI",
                }
        return out

    def refresh(self, station: str, location: str, climate_day: str, force: bool = False) -> None:
        """Poll IEM CLI (falling back to api.weather.gov if ``climate_day`` is missing) and update cache."""
        if not force and time.time() - self.last_fetch.get(station, 0) < self.poll_sec:
            return
        self.last_fetch[station] = time.time()
        fetched: dict[str, dict[str, Any]] = {}
        try:
            fetched = self._iem(station, int(climate_day[:4]))
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log.warning("IEM CLI fetch failed for %s (%s); trying api.weather.gov", station, type(exc).__name__)
        if climate_day not in fetched and location:
            try:
                fetched.update({k: v for k, v in self._nws(location).items() if k not in fetched})
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                log.warning("NWS CLI fetch failed for %s (%s)", location, type(exc).__name__)
        for day, rec in fetched.items():
            old = self.cache.get((station, day))
            if old and old["high"] != rec["high"]:
                log.warning(
                    "CLI high CHANGED for %s %s: %s -> %s (%s)",
                    station,
                    day,
                    old["high"],
                    rec["high"],
                    rec["product"],
                )
                rec = dict(rec, changed_from=old["high"])
            self.cache[(station, day)] = rec

    def official(
        self,
        station: str,
        location: str,
        climate_day: str,
        tz: str,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any] | None:
        """Final official high for the climate day if posted (issued after local midnight ending it), else None."""
        now = time.time() if now is None else now
        self.refresh(station, location, climate_day, force=force)
        rec = self.cache.get((station, climate_day))
        if not rec:
            return None
        if rec["issued"] < final_after(climate_day, tz).timestamp() or rec["issued"] > now:
            return None
        return rec
