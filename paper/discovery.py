"""Market discovery, compliance allow-list/keyword guard, entry windows, and order-book access.

See HANDOFF sections 2 (compliance), 4 (feeCoefficient / D5), 7 (endpoints), 8 (discovery & books).
Uses logger ``paper.engine`` so log lines keep the exact legacy logger contract.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .config import ALLOWED_SERIES, Config, Sleeve
from .pricing import Book
from .util import parse_ts
from .w1 import lst_day_start
from .weather import climate_date, parse_bin

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("paper.engine")

TERMINAL = {
    "MARKET_STATUS_RESOLVED",
    "MARKET_STATUS_SETTLED",
    "MARKET_STATUS_CLOSED",
    "MARKET_STATUS_EXPIRED",
    "MARKET_STATUS_CANCELLED",
    "MARKET_STATUS_VOIDED",
}
CATEGORY_FOR_KIND = {
    "weather_high": {"climate", "weather"},
    "rain": {"climate", "weather"},
}
# Compliance allow-list guard layer 2 (HANDOFF section 2 / D8):
# Belt and braces: never touch anything that looks like a banned market, even if a series changed.
FORBIDDEN = re.compile(
    r"\b(wti|crude|oil|brent|natgas|natural[\s-]?gas|gasoline|gas|lumber|gold|silver|copper|platinum|"
    r"commodit\w*|gpu|compute|h100|h200|b200|a100|ornn|s&p|spx|nasdaq|dow|index|indices|stock|stocks|"
    r"earnings|ipo|fed|fomc|interest[\s-]?rate|cpi|treasury|bank|banks|"
    r"btc|bitcoin|crypto|ethereum|eth)\b",
    re.I,
)

MARKET_HISTORY_RETENTION_SEC = 6 * 3600
MISSING_SLEEVE_REDISCOVER_SEC = 60
DEFAULT_WINDOW_SPAN_SEC = 14 * 3600
DAY_SEC = 86400
OPEN_BOOK_STATE = "MARKET_STATE_OPEN"


def load_markets(eng: Engine) -> None:
    """Reload tracked markets whose ``window_end`` is within the last 6 hours."""
    cutoff = time.time() - MARKET_HISTORY_RETENTION_SEC
    rows = eng.db.q("SELECT * FROM markets WHERE window_end > ?", (cutoff,))
    eng.markets = {r["slug"]: dict(r) for r in rows if eng.cfg.sleeve(r["sleeve"]) is not None}


def allowed(s: Sleeve, ev: dict, m: dict) -> str | None:
    """Return a rejection reason, or None if the market passes the compliance allow-list (HANDOFF section 2)."""
    sid = int(m.get("_series_id") or 0)
    if ALLOWED_SERIES.get(sid) != s.kind:
        return f"series {sid} not allowed"
    cat = (m.get("category") or ev.get("category") or "").lower()
    if cat and cat not in CATEGORY_FOR_KIND[s.kind]:
        return f"category {cat!r} not allowed for {s.kind}"
    # slug/question/title only: free-text descriptions can mention banned words in passing
    text = " ".join(
        str(x or "")
        for x in (m.get("slug"), m.get("question"), m.get("title"), ev.get("slug"), ev.get("title"))
    )
    text = re.sub(r"\b(gte|lt)\d+", " ", text.replace("-", " "))
    hit = FORBIDDEN.search(text)
    if hit:
        return f"banned keyword {hit.group(0)!r}"
    if s.is_rain:
        if not str(m.get("slug") or "").startswith("raincli-"):
            return "not a RAINCLI contract"
        if not climate_date(ev.get("slug") or ""):
            return "no climate date in event slug"
    if s.is_weather:
        if parse_bin(m.get("title") or "")[0] == "unknown":
            return f"unparseable temperature bin {m.get('title')!r}"
        if not climate_date(ev.get("slug") or ""):
            return "no climate date in event slug"
    return None


def parse_fee_coef(v) -> float | None:
    """Parse market ``feeCoefficient`` if strictly between 0 and 1, else None (HANDOFF section 4 / D5)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if 0 < x < 1 else None


def fee_theta(cfg: Config, m: dict) -> float:
    """Effective taker fee coefficient theta for a market (per-market feeCoefficient, fallback taker_theta)."""
    f = cfg["fees"]
    if f.get("use_market_fee_coefficient", True) and m.get("fee_coef"):
        return float(m["fee_coef"])
    return float(f["taker_theta"])


def discover(eng: Engine) -> int:
    """Poll open events for all active sleeves, enforce compliance, upsert markets, and close delisted ones."""
    found = 0
    eng.rejected = []
    seen: set[str] = set()
    listed_sleeves: set[str] = set()
    ev_cache: dict[int, list] = {}
    for s in eng.cfg.active_sleeves():
        for sid in s.series_ids:
            if sid not in ev_cache:
                ev_cache[sid] = eng.rest.events_for_series(sid)
            for ev in ev_cache[sid]:
                for m in ev.get("markets") or []:
                    m["_series_id"] = sid
                    if s.is_rain and not re.search(rf"-{s.station.lower()}$", str(m.get("slug") or "")):
                        continue  # another city's rain market (Miami is never configured)
                    why = eng.allowed(s, ev, m)
                    if why:
                        eng.rejected.append(f"{m.get('slug')}: {why}")
                        log.warning("refusing market %s for %s: %s", m.get("slug"), s.name, why)
                        continue
                    # Trading stops at local STANDARD-time midnight (end of the NWS climate day); the API's
                    # endDate (5:00 AM local) is the resolution deadline, not the trading close.
                    d0 = lst_day_start(climate_date(ev.get("slug") or ""), s.lst_offset_hours)
                    api_end = parse_ts(m.get("endDate"))
                    close = d0 + DAY_SEC
                    if api_end is not None and api_end.timestamp() < close:
                        close = api_end.timestamp()
                    we = datetime.fromtimestamp(close, timezone.utc)
                    wst = datetime.fromtimestamp(d0 + s.entry_start_lst_hour * 3600, timezone.utc)
                    if not we or not m.get("slug"):
                        continue
                    seen.add(m["slug"])
                    rec = {
                        "slug": m["slug"],
                        "sleeve": s.name,
                        "series_id": sid,
                        "event_slug": ev.get("slug"),
                        "market_id": str(m.get("id")),
                        "question": m.get("question") or ev.get("title"),
                        "title": m.get("title"),
                        "category": m.get("category"),
                        "fee_coef": parse_fee_coef(m.get("feeCoefficient")),
                        "window_start": wst.timestamp() if wst else None,
                        "window_end": we.timestamp(),
                        "status": m.get("status") or "",
                    }
                    eng.db.upsert_market(rec)
                    found += 1
            listed_sleeves.add(s.name)
    # Markets whose event dropped out of the open listing are closed: never trade or stream them.
    for slug, m in list(eng.markets.items()):
        if m["sleeve"] in listed_sleeves and slug not in seen and m.get("status") not in TERMINAL:
            eng.mark_closed(slug, "MARKET_STATUS_CLOSED", "no longer listed as open")
    eng._load_markets()
    eng.last_disc = time.time()
    return found


def need_discovery(eng: Engine) -> bool:
    """True when discovery interval elapsed or >= 60s elapsed while an active sleeve has no unexpired market."""
    now = time.time()
    if now - eng.last_disc >= float(eng.api["discovery_interval_sec"]):
        return True
    if now - eng.last_disc >= MISSING_SLEEVE_REDISCOVER_SEC:
        for s in eng.cfg.active_sleeves():
            if not any(m["sleeve"] == s.name and m["window_end"] > now for m in eng.markets.values()):
                return True
    return False


def get_book(eng: Engine, slug: str) -> Book | None:
    """Return live order book from websocket if subscribed, else cached/fresh REST book."""
    bk = eng.stream.fresh_book(slug)
    if bk is not None:
        return bk
    cached = eng.book_cache.get(slug)
    if cached and time.time() - cached.ts < float(eng.api["rest_book_poll_sec"]):
        return cached
    md = eng.rest.book(slug)
    if not md:
        return None
    bk = Book.from_market_data(md, time.time(), "rest")
    bk.slug = bk.slug or slug
    eng.book_cache[slug] = bk
    return bk


def mark_closed(eng: Engine, slug: str, status: str, why: str) -> None:
    """Persist a terminal status for ``slug`` and log the reason."""
    m = eng.markets.get(slug)
    if m is None or m.get("status") in TERMINAL:
        return
    m["status"] = status
    eng.db.x("UPDATE markets SET status=? WHERE slug=?", (status, slug))
    log.info("market %s marked %s (%s)", slug, status, why)


def check_book_state(eng: Engine, slug: str, bk: Book | None) -> Book | None:
    """A book whose state is not MARKET_STATE_OPEN marks its market closed (drops it from trading & ws)."""
    if bk is not None and bk.state and bk.state != OPEN_BOOK_STATE:
        eng.mark_closed(slug, "MARKET_STATUS_CLOSED", f"book state {bk.state}")
        return None
    return bk


def confirm_book(eng: Engine, slug: str) -> Book | None:
    """Re-fetch a fresh REST book (source='rest-confirm') before acting on a websocket quote."""
    md = eng.rest.book(slug)
    if not md:
        return None
    bk = Book.from_market_data(md, time.time(), "rest-confirm")
    bk.slug = bk.slug or slug
    eng.book_cache[slug] = bk
    return bk


def entry_bounds(s: Sleeve, m: dict) -> tuple[float, float]:
    """Return ``(entry_opens, entry_stops)`` timestamps for a market.

    Weather W1: 10:00 LST .. close - 1 min.
    Rain: LST midnight .. close - 1 min (R2 additionally waits for 12:00 LST).
    """
    start = m.get("window_start") or (m["window_end"] - DEFAULT_WINDOW_SPAN_SEC)
    return float(start), m["window_end"] - s.close_buffer_sec


def in_window(cfg: Config, m: dict, now: float, pad: float = 0.0) -> bool:
    s = cfg.sleeve(m["sleeve"])
    if not s:
        return False
    a, b = entry_bounds(s, m)
    return a - pad <= now < b


def desired_stream(eng: Engine, now: float) -> set[str]:
    """Slugs of open markets of active sleeves inside (or within pre_window_subscribe_sec of) their entry window."""
    pad = float(eng.api["pre_window_subscribe_sec"])
    active = {s.name for s in eng.cfg.active_sleeves()}
    return {
        slug
        for slug, m in eng.markets.items()
        if m["sleeve"] in active
        and m.get("status") not in TERMINAL
        and now < m["window_end"]
        and eng.in_window(m, now, pad)
    }
