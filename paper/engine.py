"""Paper-trading engine (strategy v3): SF/NYC daily-high weather (No only) + rain (series 582).

PAPER ONLY. Nothing here can place, modify or cancel an order: the REST client is GET-only and
refuses order/portfolio paths, and there is no order code. Commodities (oil, gas, lumber, gold,
GPU compute), financial-industry, markets/indexes and company-event markets are excluded by the
compliance allow-list and are refused by an allow-list plus a keyword guard on every discovered market.

This module provides the thin ``Engine`` orchestrator and re-exports key constants/helpers so legacy
import paths remain stable. Implementation details live in cohesive sibling modules:
  - ``paper.accounting``  book balances, rounding, external cash flows, month-end withdrawals
  - ``paper.discovery``   compliance guard, market discovery, entry windows, book access
  - ``paper.evaluation``  W1 & R1/R2 rule evaluation and signal logging
  - ``paper.execution``   sizing, cash floor, open-risk cap, simulated fills
  - ``paper.settlement``  official settlement polling, provisional CLI checks, same-day halts
  - ``paper.telemetry``   heartbeat JSON/log line, equity snapshots, alerts, report triggers
"""
from __future__ import annotations

import logging
import time
from collections import deque

from . import accounting, discovery, evaluation, execution, settlement, telemetry
from . import config as _config
from .accounting import cents, side_label
from .config import ALLOWED_SERIES, Config
from .db import DB
from .discovery import CATEGORY_FOR_KIND, FORBIDDEN, TERMINAL
from .pricing import Book
from .rain import MosSource, NwsHourly, RainCli, RainMetarSource
from .rest import RestClient
from .transition_guard import TransitionGuard
from .w1 import MetarSource, W1Model
from .weather import CliSource
from .ws import MarketStream

log = logging.getLogger("paper.engine")

# Preserved at module level so tests patching either paper.engine.* or paper.config.* work.
_DEFAULT_HEARTBEAT_PATH = _config.HEARTBEAT_PATH
_DEFAULT_STOP_FLAG = _config.STOP_FLAG
HEARTBEAT_PATH = _DEFAULT_HEARTBEAT_PATH
STOP_FLAG = _DEFAULT_STOP_FLAG

__all__ = [
    "ALLOWED_SERIES",
    "CATEGORY_FOR_KIND",
    "FORBIDDEN",
    "HEARTBEAT_PATH",
    "STOP_FLAG",
    "TERMINAL",
    "Engine",
    "cents",
    "side_label",
]


class Engine:
    """Thin orchestrator for the paper-trading loop (HANDOFF section 8)."""

    def __init__(
        self,
        cfg: Config,
        db: DB,
        rest: RestClient,
        stream: MarketStream,
        dry_slack: bool = False,
        dry_run: bool = False,
    ):
        self.cfg, self.db, self.rest, self.stream = cfg, db, rest, stream
        self.dry_slack = dry_slack or dry_run
        self.dry_run = dry_run
        self.api = cfg["api"]
        self.rep = cfg["reporting"]
        w = cfg.raw.get("weather", {})
        self.cli = CliSource(
            w.get("iem_url", "https://mesonet.agron.iastate.edu/json/cli.py"),
            w.get("nws_url", "https://api.weather.gov"),
            float(w.get("cli_poll_sec", 300)),
        )
        self.metar = MetarSource(
            w.get("metar_url", "https://aviationweather.gov/api/data/metar"),
            w.get("iem_asos_url", "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"),
            float(w.get("metar_poll_sec", 120)),
            int(w.get("obs_lag_sec", 600)),
        )
        self.max_obs_age = float(w.get("max_obs_age_min", 90)) * 60
        self.w1 = W1Model()
        self.wx_stations = sorted({s.station for s in cfg.sleeves if s.is_weather})
        # Rain (series 582): raw METARs for rain stations + R2 neighbours, LAMP/NBM, NWS hourly, CLI precip.
        self.rain_metar = RainMetarSource(
            w.get("metar_url", "https://aviationweather.gov/api/data/metar"),
            w.get("iem_asos_url", "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"),
            float(w.get("metar_poll_sec", 120)),
            int(w.get("obs_lag_sec", 600)),
        )
        self.mos = MosSource(w.get("mos_url", "https://mesonet.agron.iastate.edu/api/1/mos.json"))
        self.nws_hourly = NwsHourly(w.get("nws_url", "https://api.weather.gov"))
        self.rain_cli = RainCli(
            w.get("iem_url", "https://mesonet.agron.iastate.edu/json/cli.py"),
            w.get("nws_url", "https://api.weather.gov"),
        )
        self.rain_stations = sorted({
            x
            for s in cfg.sleeves
            if s.is_rain
            for x in [s.station] + list(s.params.get("neighbors", []))
        })
        self.rain_status: dict[str, dict] = {}
        self.rain_gate_sig: dict[tuple, str] = {}
        now = time.time()
        self.fresh = accounting.init_books(cfg, db, now)
        self.markets: dict[str, dict] = {}
        self._load_markets()
        self.book_cache: dict[str, Book] = {}
        self.skip_seen: set = set()
        self.settle_polled: dict[int, float] = {}
        self.settle_alerted: set = set()
        self.errors: deque = deque(maxlen=200)
        self.last_alert: dict[str, float] = {}
        self.report_attempts: dict[tuple[str, str], int] = {}
        self.last_disc = 0.0
        self.last_heartbeat = 0.0
        self.last_snapshot = 0.0
        self.rejected: list[str] = []
        self.transition_guard = TransitionGuard.from_config(cfg)

    # ------------------------------------------------------------------ accounting
    @staticmethod
    def k(book: str, key: str) -> str:
        return accounting.book_key(book, key)

    def sget(self, book: str, key: str, default=None):
        return self.db.get(self.k(book, key), default)

    def sset(self, book: str, key: str, value) -> None:
        self.db.set(self.k(book, key), value)

    def cash(self, book: str) -> float:
        return float(self.sget(book, "cash"))

    def withdrawn(self, book: str) -> float:
        return float(self.sget(book, "withdrawn", 0.0))

    def open_cost(self, book: str) -> float:
        return accounting.open_cost(self.db, book)

    def equity(self, book: str) -> float:
        """Cash + open positions at cost (same marking as the backtest)."""
        return self.cash(book) + self.open_cost(book)

    def total_value(self, book: str) -> float:
        return self.equity(book) + self.withdrawn(book)

    def contributed(self, book: str, default: float = 0.0) -> float:
        return accounting.contributed(self.db, book, default)

    def total_deposits(self, book: str) -> float:
        return accounting.total_deposits(self.db, book)

    def cash_flow_summary(self, book: str) -> dict:
        return accounting.cash_flow_summary(self.db, book)

    def update_peak(self, book: str) -> tuple[float, float]:
        return accounting.update_peak(self, book)

    # ------------------------------------------------------------------ halts
    def halted(self, book: str, now: float) -> str | None:
        return settlement.halted(self, book, now)

    def halt(self, book: str, now: float, trade_id: int, reason: str) -> None:
        settlement.halt(self, book, now, trade_id, reason)

    # ------------------------------------------------------------------ discovery & books
    def _load_markets(self) -> None:
        discovery.load_markets(self)

    def allowed(self, s, ev: dict, m: dict) -> str | None:
        """Return a rejection reason, or None if the market is on the compliance allow-list."""
        return discovery.allowed(s, ev, m)

    def discover(self) -> int:
        return discovery.discover(self)

    @staticmethod
    def _coef(v) -> float | None:
        return discovery.parse_fee_coef(v)

    def fee_theta(self, m: dict) -> float:
        return discovery.fee_theta(self.cfg, m)

    def need_discovery(self) -> bool:
        return discovery.need_discovery(self)

    def get_book(self, slug: str) -> Book | None:
        return discovery.get_book(self, slug)

    def mark_closed(self, slug: str, status: str, why: str) -> None:
        discovery.mark_closed(self, slug, status, why)

    def check_book_state(self, slug: str, bk: Book | None) -> Book | None:
        return discovery.check_book_state(self, slug, bk)

    def confirm_book(self, slug: str) -> Book | None:
        return discovery.confirm_book(self, slug)

    def entry_bounds(self, s, m: dict) -> tuple[float, float]:
        return discovery.entry_bounds(s, m)

    def in_window(self, m: dict, now: float, pad: float = 0.0) -> bool:
        return discovery.in_window(self.cfg, m, now, pad)

    def desired_stream(self, now: float) -> set[str]:
        return discovery.desired_stream(self, now)

    # ------------------------------------------------------------------ signals & evaluation
    def _signal(self, book, sleeve, slug, side, best_ask, best_bid, vwap, contracts, action, reason, src, once=True):
        evaluation.record_signal(
            self, book, sleeve, slug, side, best_ask, best_bid, vwap, contracts, action, reason, src, once=once
        )

    def events_in_window(self, s, now: float, ignore_window: bool = False) -> dict[str, list[dict]]:
        return evaluation.events_in_window(self, s, now, ignore_window=ignore_window)

    def evaluate_event(self, s, ev_slug: str, mkts: list[dict], now: float, force_cli: bool = False) -> dict:
        return evaluation.evaluate_event(self, s, ev_slug, mkts, now, force_cli=force_cli)

    def evaluate_w1(self, s, ev_slug: str, mkts: list[dict], now: float, out: dict) -> dict:
        return evaluation.evaluate_w1(self, s, ev_slug, mkts, now, out)

    def is_rain(self, sleeve_name: str) -> bool:
        s = self.cfg.sleeve(sleeve_name)
        return bool(s is not None and s.is_rain)

    def _rain_log(self, s, ev_slug: str, rule: str, status: str, detail: str, gates: dict, now: float) -> None:
        evaluation.log_rain_gate(self, s, ev_slug, rule, status, detail, gates, now)

    def rain_obs_state(self, s, day: str, now: float) -> dict:
        return evaluation.rain_obs_state(self, s, day, now)

    def evaluate_rain(self, s, ev_slug: str, mkts: list[dict], now: float, out: dict) -> dict:
        return evaluation.evaluate_rain(self, s, ev_slug, mkts, now, out)

    def traded_events(self, book: str) -> set[tuple[str, str]]:
        return evaluation.traded_events(self, book)

    def evaluate_entries(self, now: float) -> None:
        evaluation.evaluate_entries(self, now)

    # ------------------------------------------------------------------ execution
    def try_enter(self, b, s, alloc: float, m, side, bk: Book, now: float, info: dict | None) -> bool:
        return execution.try_enter(self, b, s, alloc, m, side, bk, now, info)

    # ------------------------------------------------------------------ settlement
    def _provisional(self, t, now: float) -> None:
        settlement.check_provisional(self, t, now)

    def settle(self, now: float) -> None:
        settlement.settle(self, now)

    # ------------------------------------------------------------------ withdrawals
    def check_month_end(self, now: float) -> None:
        accounting.check_month_end(self, now)

    def withdraw(self, b, month: str, now: float) -> None:
        accounting.withdraw(self, b, month, now)

    # ------------------------------------------------------------------ telemetry & reports
    def record_error(self, where: str, exc: BaseException) -> None:
        telemetry.record_error(self, where, exc)

    def alert(self, kind: str, text: str) -> None:
        telemetry.alert(self, kind, text)

    def heartbeat(self, now: float) -> None:
        hb_path = HEARTBEAT_PATH if HEARTBEAT_PATH != _DEFAULT_HEARTBEAT_PATH else _config.HEARTBEAT_PATH
        telemetry.heartbeat(self, now, heartbeat_path=hb_path)

    def check_reports(self, now: float) -> None:
        telemetry.check_reports(self, now)

    # ------------------------------------------------------------------ main loop
    def _step_entries(self, now: float) -> None:
        if self.transition_guard.blocks_entries(now):
            return
        self.evaluate_entries(now)

    def step(self) -> bool:
        now = time.time()
        for name, fn in (
            ("discovery", lambda: self.need_discovery() and self.discover()),
            ("stream", lambda: self.stream.set_desired(self.desired_stream(now))),
            ("entries", lambda: self._step_entries(now)),
            ("settle", lambda: self.settle(now)),
            ("withdraw", lambda: self.check_month_end(now)),
            ("reports", lambda: self.check_reports(now)),
            ("heartbeat", lambda: self.heartbeat(now)),
        ):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                self.record_error(name, exc)
        active = any(self.in_window(m, now) for m in self.markets.values() if m.get("status") not in TERMINAL)
        return active

    def run(self, max_seconds: float | None = None) -> None:
        start = time.time()
        log.info("paper engine running (PAPER ONLY, live_trading=%s)", self.cfg["general"].get("live_trading"))
        for b in self.cfg.books:
            log.info(
                "book %s '%s' loaded: %s | equity $%.2f, cash $%.2f, open %d",
                b.id,
                b.name,
                b.split_text(self.cfg),
                self.equity(b.id),
                self.cash(b.id),
                len(self.db.open_trades(b.id)),
            )
        while True:
            stop_flag = STOP_FLAG if STOP_FLAG != _DEFAULT_STOP_FLAG else _config.STOP_FLAG
            if stop_flag.exists():
                log.info("STOP flag found (%s); exiting cleanly", stop_flag)
                break
            if max_seconds is not None and time.time() - start >= max_seconds:
                log.info("foreground run time limit reached; exiting")
                break
            active = self.step()
            time.sleep(float(self.api["active_tick_sec"] if active else self.api["idle_tick_sec"]))
