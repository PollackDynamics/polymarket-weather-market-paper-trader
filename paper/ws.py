"""Polymarket US markets websocket in a background thread (read-only market data).

Keeps the latest order book per subscribed market slug, plus recent trades (for the
hypothetical maker-at-bid variant). Connects only while there is something to watch.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import threading
import time
from collections import deque
from typing import Any

from .pricing import Book

log = logging.getLogger("paper.ws")
WS_PATH = "/v1/ws/markets"

_SUB_CHUNK_SIZE = 100
_SUBSCRIPTION_TYPES = (
    ("md", "SUBSCRIPTION_TYPE_MARKET_DATA"),
    ("tr", "SUBSCRIPTION_TYPE_TRADE"),
)


def _auth_headers() -> dict[str, str] | None:
    """Build Ed25519 signed authentication headers for the markets websocket, or None if unconfigured."""
    key_id = os.environ.get("POLYMARKET_US_KEY_ID")
    secret = os.environ.get("POLYMARKET_US_SECRET_KEY")
    if not key_id or not secret:
        return None
    from nacl.signing import SigningKey

    ts = str(int(time.time() * 1000))
    raw = base64.b64decode(secret)
    if len(raw) == 64:
        raw = raw[:32]
    sig = SigningKey(raw).sign(f"{ts}GET{WS_PATH}".encode()).signature
    return {
        "X-PM-Access-Key": key_id,
        "X-PM-Timestamp": ts,
        "X-PM-Signature": base64.b64encode(sig).decode(),
    }


def _extract_value(field: Any) -> Any:
    """Unwrap PM US ``{'value': ...}`` numeric envelopes when present."""
    return field.get("value") if isinstance(field, dict) else field


class MarketStream:
    """Background authenticated read-only markets websocket maintaining per-slug books and trades."""

    def __init__(self, url: str, enabled: bool = True, idle_disconnect_sec: int = 300) -> None:
        self.url = url
        self.enabled = enabled and _auth_headers() is not None
        self.idle_disconnect_sec = idle_disconnect_sec
        self.books: dict[str, Book] = {}
        self.trades: dict[str, deque[tuple[float, float, float]]] = {}
        self._desired: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.connected = False
        self.subscribed: set[str] = set()
        self.last_msg = 0.0
        self.consecutive_failures = 0
        self.total_failures = 0
        self.messages = 0
        self.last_error = ""
        self._thread: threading.Thread | None = None
        if enabled and not self.enabled:
            log.warning("Websocket disabled: POLYMARKET_US_KEY_ID / SECRET not set; using REST polling.")

    # ---- public (main thread) ----
    def start(self) -> None:
        """Start the background websocket daemon thread if streaming is enabled."""
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._run, name="pmus-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the background websocket loop to stop."""
        self._stop.set()

    def set_desired(self, slugs: set[str]) -> None:
        """Update the target set of market slugs to stay subscribed to."""
        with self._lock:
            self._desired = set(slugs)

    def fresh_book(self, slug: str) -> Book | None:
        """Book from the stream if connected and subscribed (PM US pushes full snapshots on change)."""
        if not (self.connected and slug in self.subscribed):
            return None
        with self._lock:
            return self.books.get(slug)

    def recent_trades(self, slug: str) -> list[tuple[float, float, float]]:
        """Return buffered ``(ts, price, qty)`` trade tuples for ``slug``."""
        with self._lock:
            return list(self.trades.get(slug, ()))

    # ---- thread ----
    def _run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        from websockets.asyncio.client import connect

        backoff = 2.0
        while not self._stop.is_set():
            with self._lock:
                want = bool(self._desired)
            if not want:
                await asyncio.sleep(2)
                continue
            try:
                headers = _auth_headers()
                async with connect(
                    self.url,
                    additional_headers=headers,
                    open_timeout=20,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=2**23,
                    close_timeout=5,
                ) as ws:
                    self.connected = True
                    self.subscribed = set()
                    self.last_msg = time.time()
                    log.info("websocket connected")
                    backoff = 2.0
                    await self._session(ws)
            except Exception as exc:  # noqa: BLE001
                self.consecutive_failures += 1
                self.total_failures += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("websocket error (%d in a row): %s", self.consecutive_failures, self.last_error)
            finally:
                if self.connected:
                    log.info("websocket disconnected")
                self.connected = False
                self.subscribed = set()
            if self._stop.is_set():
                break
            sleep_for = backoff + random.random() * backoff * 0.3
            await asyncio.sleep(sleep_for)
            backoff = min(backoff * 2, 300.0)

    async def _sync_subscriptions(self, ws: Any, desired: set[str], req_ids: list[str]) -> list[str]:
        """Replace active subscriptions on ``ws`` to match ``desired`` slugs and prune dropped state."""
        for rid in req_ids:
            await ws.send(json.dumps({"unsubscribe": {"requestId": rid}}))
        new_req_ids: list[str] = []
        slugs = sorted(desired)
        for idx in range(0, len(slugs), _SUB_CHUNK_SIZE):
            chunk = slugs[idx:idx + _SUB_CHUNK_SIZE]
            stamp = f"{int(time.time())}-{idx}"
            for kind, sub_type in _SUBSCRIPTION_TYPES:
                rid = f"{kind}-{stamp}"
                await ws.send(json.dumps({
                    "subscribe": {
                        "requestId": rid,
                        "subscriptionType": sub_type,
                        "marketSlugs": chunk,
                        "responsesDebounced": True,
                    }
                }))
                new_req_ids.append(rid)
        with self._lock:
            for slug in list(self.books):
                if slug not in desired:
                    self.books.pop(slug, None)
                    self.trades.pop(slug, None)
        self.subscribed = desired
        if desired:
            log.info("websocket subscribed to %d market(s): %s", len(desired), ", ".join(slugs))
        return new_req_ids

    def _handle_message(self, raw: str | bytes, got_data: bool) -> bool:
        """Process one incoming JSON frame; return updated ``got_data`` flag."""
        try:
            msg = json.loads(raw)
        except Exception:
            return got_data
        if "heartbeat" in msg:
            return got_data
        if "error" in msg:
            log.warning("websocket subscription error: %s", str(msg.get("error"))[:300])
            return got_data
        market_data = msg.get("marketData") or msg.get("market_data")
        if market_data:
            book = Book.from_market_data(market_data, time.time(), "ws")
            if book.slug:
                with self._lock:
                    self.books[book.slug] = book
                if not got_data:
                    got_data = True
                    self.consecutive_failures = 0
            return got_data
        trade = msg.get("trade")
        if trade:
            slug = trade.get("marketSlug") or trade.get("market_slug")
            px = _extract_value(trade.get("price") or {})
            qty = _extract_value(trade.get("quantity") or {})
            try:
                rec = (time.time(), float(px), float(qty or 0))
            except (TypeError, ValueError):
                return got_data
            with self._lock:
                self.trades.setdefault(slug, deque(maxlen=500)).append(rec)
        return got_data

    async def _session(self, ws: Any) -> None:
        req_ids: list[str] = []
        empty_since: float | None = None
        got_data = False
        while not self._stop.is_set():
            with self._lock:
                desired = set(self._desired)
            if desired != self.subscribed:
                req_ids = await self._sync_subscriptions(ws, desired, req_ids)
            if not desired:
                empty_since = empty_since or time.time()
                if time.time() - empty_since > self.idle_disconnect_sec:
                    log.info("websocket idle; closing until a market enters its window")
                    return
            else:
                empty_since = None
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if not self.subscribed and time.time() - self.last_msg > 60:
                    log.info("websocket idle (nothing in an entry window); closing")
                    return
                if time.time() - self.last_msg > 120:
                    raise ConnectionError("no websocket messages for 120s")
                continue
            self.last_msg = time.time()
            self.messages += 1
            got_data = self._handle_message(raw, got_data)
