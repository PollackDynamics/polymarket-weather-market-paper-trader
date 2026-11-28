"""Configuration and environment loading."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_DIR / "data"
LOG_DIR = PROJECT_DIR / "logs"
REPORT_DIR = PROJECT_DIR / "reports"
CONFIG_PATH = PROJECT_DIR / "config.toml"
ENV_PATH = PROJECT_DIR / ".env"
STOP_FLAG = DATA_DIR / "STOP"
HEARTBEAT_PATH = DATA_DIR / "heartbeat.json"

# Hard compliance allow-list. Anything else is refused at load time.
#   35  = Highest temperature in NYC (KNYC)      43 = Highest temperature in San Francisco (KSFO)
#   582 = Where will it rain? (weather; RAINCLI contracts only; Miami excluded) -> [strategy].rain_enabled
ALLOWED_SERIES = {35: "weather_high", 43: "weather_high", 582: "rain"}
ALLOWED_KINDS = {"weather_high", "rain"}
RAIN_STATIONS = {"KLAX", "KSFO", "KPHL", "KNYC", "KMDW"}     # Miami excluded

_SLEEVE_CORE_KEYS = (
    "name",
    "label",
    "kind",
    "series_ids",
    "min_price",
    "max_price",
    "sides",
    "station",
    "nws_location",
    "tz",
    "rule",
    "p_max",
    "entry_start_lst_hour",
    "close_buffer_sec",
    "lst_offset_hours",
    "model_station",
)


@dataclass(eq=False)
class Sleeve:
    """A market type the bot watches."""

    name: str
    label: str
    kind: str
    series_ids: list[int]
    min_price: float
    max_price: float
    sides: list[str] = field(default_factory=list)
    station: str = ""
    nws_location: str = ""
    tz: str = "America/New_York"
    rule: str = ""
    p_max: float = 0.01
    entry_start_lst_hour: float = 10.0
    close_buffer_sec: int = 60
    lst_offset_hours: int = -5
    model_station: str = ""
    params: dict[str, Any] = field(default_factory=dict)   # rain sleeve gates (see config.toml)

    @property
    def is_weather(self) -> bool:
        return self.kind == "weather_high"

    @property
    def is_rain(self) -> bool:
        return self.kind == "rain"


@dataclass
class BookCfg:
    """Capital and sleeve-allocation configuration for a single paper book."""

    id: str
    name: str
    start_equity: float
    cash_buffer_pct: float
    alloc: dict[str, float]

    @property
    def tag(self) -> str:
        return f"[Book {self.id}]"

    def split_text(self, cfg: "Config | None" = None) -> str:
        """Format non-zero sleeve allocations and cash floor for logs/reports."""
        parts: list[str] = []
        for sleeve_name, weight in self.alloc.items():
            if weight <= 0:
                continue
            is_off = (
                cfg is not None
                and cfg.sleeve(sleeve_name) is not None
                and cfg.sleeve(sleeve_name) not in cfg.active_sleeves()
            )
            parts.append(f"{sleeve_name} {round(weight * 100, 2):g}%" + (" (OFF, in cash)" if is_off else ""))
        return ", ".join(parts) + f", cash floor {self.cash_buffer_pct * 100:g}%"


@dataclass
class Config:
    """Validated top-level bot configuration loaded from ``config.toml``."""

    raw: dict[str, Any]
    sleeves: list[Sleeve]
    books: list[BookCfg]

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    @property
    def strategy(self) -> dict[str, Any]:
        return self.raw.get("strategy", {})

    def sleeve(self, name: str) -> Sleeve | None:
        return next((s for s in self.sleeves if s.name == name), None)

    def book(self, book_id: str) -> BookCfg | None:
        return next((b for b in self.books if b.id == book_id), None)

    @property
    def rain_enabled(self) -> bool:
        return bool(self.strategy.get("rain_enabled", False))

    def sleeve_enabled(self, s: Sleeve) -> bool:
        if s.is_rain:
            return self.rain_enabled
        return True

    def active_sleeves(self) -> list[Sleeve]:
        """Sleeves with a non-zero allocation in at least one book and not switched off."""
        used = {k for b in self.books for k, v in b.alloc.items() if v > 0}
        return [s for s in self.sleeves if s.name in used and self.sleeve_enabled(s)]


def _parse_sleeve(raw_sleeve: dict[str, Any]) -> Sleeve:
    """Validate compliance allow-list rules and construct a ``Sleeve`` from one TOML entry."""
    kind = raw_sleeve.get("kind", "")
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"sleeve {raw_sleeve.get('name')}: kind {kind!r} is not allowed (compliance allow-list)")
    series_ids = [int(x) for x in raw_sleeve.get("series_ids", [])]
    for sid in series_ids:
        if ALLOWED_SERIES.get(sid) != kind:
            raise ValueError(
                f"sleeve {raw_sleeve['name']}: series {sid} is not on the compliance allow-list "
                f"{sorted(ALLOWED_SERIES)} for kind {kind}"
            )
    if kind == "rain":
        station = str(raw_sleeve.get("station", "")).upper()
        if station not in RAIN_STATIONS:
            raise ValueError(
                f"sleeve {raw_sleeve.get('name')}: rain station {station!r} not allowed "
                f"(allowed {sorted(RAIN_STATIONS)}; Miami is excluded)"
            )
        rules = [str(x).lower() for x in raw_sleeve.get("rules", [])]
        if not rules or set(rules) - {"r1", "r2"}:
            raise ValueError(f"sleeve {raw_sleeve.get('name')}: rain rules must be a subset of ['r1', 'r2']")
        if "r2" in rules and float(raw_sleeve.get("r2_p_model", 1.0)) > float(raw_sleeve.get("p_max", 0.01)) + 1e-12:
            raise ValueError(f"sleeve {raw_sleeve.get('name')}: R2 needs a calibrated p(Yes) <= p_max")
    sides = [x.lower() for x in raw_sleeve.get("sides", ["no"] if kind == "weather_high" else ["up", "down"])]
    if kind == "weather_high" and sides != ["no"]:
        raise ValueError(f"sleeve {raw_sleeve['name']}: weather sleeves are No-only")
    if kind == "weather_high" and not raw_sleeve.get("station"):
        raise ValueError(f"sleeve {raw_sleeve['name']}: weather sleeve needs an NWS station")
    if kind == "weather_high" and (raw_sleeve.get("rule") != "w1" or not raw_sleeve.get("model_station")):
        raise ValueError(f"sleeve {raw_sleeve['name']}: weather sleeves must use rule = 'w1' with a model_station")
    return Sleeve(
        name=raw_sleeve["name"],
        label=raw_sleeve.get("label", raw_sleeve["name"]),
        kind=kind,
        series_ids=series_ids,
        min_price=float(raw_sleeve["min_price"]),
        max_price=float(raw_sleeve["max_price"]),
        sides=sides,
        station=raw_sleeve.get("station", ""),
        nws_location=raw_sleeve.get("nws_location", ""),
        tz=raw_sleeve.get("tz", "America/New_York"),
        rule=raw_sleeve.get("rule", ""),
        p_max=float(raw_sleeve.get("p_max", 0.01)),
        entry_start_lst_hour=float(raw_sleeve.get("entry_start_lst_hour", 10)),
        close_buffer_sec=int(raw_sleeve.get("close_buffer_sec", 60)),
        lst_offset_hours=int(raw_sleeve.get("lst_offset_hours", -5)),
        model_station=raw_sleeve.get("model_station", ""),
        params={k: v for k, v in raw_sleeve.items() if k not in _SLEEVE_CORE_KEYS},
    )


def _parse_book(raw_book: dict[str, Any], raw: dict[str, Any], sleeves: list[Sleeve]) -> BookCfg:
    """Validate book allocations/cash-buffer/risk-cap constraints and construct a ``BookCfg``."""
    sleeve_names = {s.name for s in sleeves}
    sleeve_kinds = {s.name: s.kind for s in sleeves}
    alloc = {k: float(v) for k, v in raw_book.get("alloc", {}).items()}
    unknown = set(alloc) - sleeve_names
    if unknown:
        raise ValueError(f"book {raw_book['id']}: unknown sleeves {unknown}")
    buf = float(raw_book.get("cash_buffer_pct", raw["general"].get("cash_buffer_pct", 0.10)))
    if buf < 0.10 - 1e-9:
        raise ValueError(f"book {raw_book['id']}: cash buffer must be at least 10%")
    core = sum(v for k, v in alloc.items() if sleeve_kinds.get(k) != "rain")
    rain = {k: v for k, v in alloc.items() if sleeve_kinds.get(k) == "rain" and v > 0}
    if core + buf > 1.0001:
        raise ValueError(f"book {raw_book['id']}: allocations + cash buffer exceed 100%")
    # Rain city sleeves (10% each) sit on top of the core split, like the live-gates backtest (2026-11-27):
    # they are bounded by the shared open-cost cap and the cash floor, which must therefore be set.
    if rain:
        if any(v > 0.10 + 1e-9 for v in rain.values()):
            raise ValueError(f"book {raw_book['id']}: rain sleeves are limited to 10% each")
        if not raw.get("strategy", {}).get("open_risk_cap_pct"):
            raise ValueError(f"book {raw_book['id']}: rain sleeves need [strategy].open_risk_cap_pct")
    return BookCfg(
        id=str(raw_book["id"]),
        name=raw_book.get("name", raw_book["id"]),
        start_equity=float(raw_book.get("start_equity", raw["general"]["start_equity"])),
        cash_buffer_pct=buf,
        alloc=alloc,
    )


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Load and validate ``config.toml`` (enforces paper-only mode and compliance allow-list)."""
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    if raw["general"].get("mode", "paper") != "paper" or raw["general"].get("live_trading", False):
        raise ValueError("Only paper mode is supported (mode='paper', live_trading=false).")
    sleeves = [_parse_sleeve(s) for s in raw.get("sleeves", [])]
    books = [_parse_book(b, raw, sleeves) for b in raw.get("books", [])]
    if not books:
        raise ValueError("config needs at least one [[books]] entry")
    return Config(raw=raw, sleeves=sleeves, books=books)


def load_env() -> None:
    """Load .env into os.environ without printing anything."""
    try:
        from dotenv import load_dotenv

        load_dotenv(ENV_PATH, override=False)
    except Exception:
        pass


def secret_values() -> list[str]:
    """Return currently configured secret environment values for log redaction."""
    names = ("POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "SLACK_WEBHOOK_URL")
    return [os.environ[n] for n in names if os.environ.get(n)]


for _dir in (DATA_DIR, LOG_DIR, REPORT_DIR):
    _dir.mkdir(parents=True, exist_ok=True)
