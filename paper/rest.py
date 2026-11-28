"""GET-only REST client for the public Polymarket US gateway with rate limiting and backoff."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests

log = logging.getLogger("paper.http")

ALLOWED_HOSTS = ("gateway.polymarket.us",)
FORBIDDEN_PATH_PARTS = ("/orders", "/order", "/rfqs", "/combos", "/portfolio", "/account")


class NotFound(Exception):
    """Raised when the gateway returns HTTP 404 for a requested resource."""


class RestClient:
    """Rate-limited, read-only (GET-only) client for the public Polymarket US gateway."""

    def __init__(self, base_url: str, max_rps: float = 5.0, timeout: float = 20.0) -> None:
        parsed = urlparse(base_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ALLOWED_HOSTS
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("RestClient may only talk to the Polymarket US public gateway")
        self.base = base_url.rstrip("/")
        self.min_interval = 1.0 / max(0.5, max_rps)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "pmus-paper-bot/1.0"
        self._lock = threading.Lock()
        self._last = 0.0
        self.request_count = 0

    def _throttle(self) -> None:
        with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    @staticmethod
    def _backoff_sleep(delay: float) -> float:
        time.sleep(delay + random.random() * 0.5)
        return min(delay * 2, 60)

    def get(self, path: str, params: dict[str, Any] | None = None, retries: int = 4) -> Any:
        """GET only. There is deliberately no post/put/delete method on this client."""
        if any(part in path for part in FORBIDDEN_PATH_PARTS):
            raise PermissionError(f"Paper bot refuses to call {path}")
        url = f"{self.base}{path}"
        delay = 1.0
        for attempt in range(retries + 1):
            self._throttle()
            self.request_count += 1
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= retries:
                    raise
                log.warning("GET %s failed (%s); retry in %.1fs", path, type(exc).__name__, delay)
                delay = self._backoff_sleep(delay)
                continue
            if resp.status_code == 404:
                raise NotFound(path)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= retries:
                    resp.raise_for_status()
                log.warning("GET %s -> %s; backing off %.1fs", path, resp.status_code, delay)
                delay = self._backoff_sleep(delay)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError("unreachable")

    # ---- convenience wrappers (all read-only, public) ----
    def events_for_series(self, series_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch open events for a Polymarket US series ID."""
        data = self.get("/v1/events", {"seriesId": series_id, "closed": "false", "limit": limit})
        return data.get("events") or []

    def all_series(self) -> list[dict[str, Any]]:
        """Paginate through all available series metadata from the gateway."""
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            data = self.get("/v1/series", {"limit": 300, "offset": offset})
            batch = data.get("series") or []
            out.extend(batch)
            if len(batch) < 300 or offset > 20000:
                return out
            offset += len(batch)

    def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Search public events by free-text query."""
        data = self.get("/v1/search", {"query": query, "limit": limit})
        return data.get("events") or []

    def book(self, slug: str) -> dict[str, Any]:
        """Fetch live order book ``marketData`` for ``slug`` (with cache-busting query param)."""
        # The gateway's CDN caches /book for up to 30s; a unique query param returns the live book.
        data = self.get(f"/v1/markets/{slug}/book", {"_": int(time.time() * 1000)}) or {}
        return data.get("marketData") or {}

    def market(self, slug: str) -> dict[str, Any] | None:
        """Market detail (status, outcomePrices, assetPriceTerms incl. settlementPrice)."""
        try:
            data = self.get(f"/v1/market/slug/{slug}", {"_": int(time.time())}, retries=2) or {}
            return data.get("market")
        except NotFound:
            return None

    def settlement(self, slug: str) -> float | None:
        """Fetch official long-side settlement price (0.0 or 1.0) for ``slug``, or None if unsettled."""
        try:
            data = self.get(f"/v1/markets/{slug}/settlement", {"_": int(time.time())}, retries=2)
        except NotFound:
            return None
        val = data.get("settlement")
        return None if val is None else float(val)
