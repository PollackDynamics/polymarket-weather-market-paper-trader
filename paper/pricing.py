"""Order-book normalisation, book walking and fee math."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

PriceLevel = tuple[float, float]


def _lv(levels: list[dict[str, Any]] | None) -> list[PriceLevel]:
    """Parse raw API price/quantity dicts into validated ``(price, qty)`` pairs in ``(0, 1)``."""
    out: list[PriceLevel] = []
    for level in levels or []:
        raw_px = level.get("px")
        raw_px = raw_px.get("value") if isinstance(raw_px, dict) else raw_px
        try:
            price = float(raw_px)
            qty = float(level.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if qty > 0 and 0 < price < 1:
            out.append((price, qty))
    return out


@dataclass
class Book:
    """Book for the LONG (Yes/Up) instrument as delivered by PM US."""

    slug: str
    bids: list[PriceLevel] = field(default_factory=list)    # best (highest) first
    offers: list[PriceLevel] = field(default_factory=list)  # best (lowest) first
    state: str = ""
    ts: float = 0.0
    source: str = ""

    @classmethod
    def from_market_data(cls, md: dict[str, Any], ts: float, source: str) -> "Book":
        """Build a normalized ``Book`` from a PM US REST or websocket ``marketData`` payload."""
        bids = sorted(_lv(md.get("bids")), key=lambda x: -x[0])
        offers = sorted(_lv(md.get("offers")), key=lambda x: x[0])
        slug = md.get("marketSlug") or md.get("market_slug") or ""
        return cls(slug, bids, offers, md.get("state") or "", ts, source)

    def side(self, side: str) -> tuple[list[PriceLevel], list[PriceLevel]]:
        """Return ``(asks, bids)`` for buying ``side`` ('up' = long/Yes, 'down' = short/No)."""
        if side == "up":
            return self.offers, self.bids
        asks = [(round(1 - p, 4), q) for p, q in self.bids]      # buy No = hit Yes bids
        bids = [(round(1 - p, 4), q) for p, q in self.offers]
        return asks, bids


def walk(
    asks: list[PriceLevel],
    contracts: int,
    max_price: float,
) -> tuple[int, float | None, list[PriceLevel]]:
    """Fill up to ``contracts`` whole contracts using only levels ``<= max_price``.

    Returns ``(filled, vwap, levels_used)``.
    """
    remaining: float = contracts
    used: list[PriceLevel] = []
    for price, qty in asks:
        if price > max_price + 1e-9 or remaining <= 0:
            break
        take = min(qty, remaining)
        used.append((price, take))
        remaining -= take
    filled_f = sum(q for _, q in used)
    filled = int(math.floor(filled_f + 1e-9))
    if filled <= 0:
        return 0, None, []
    # Trim fractional overhang to whole contracts.
    excess = filled_f - filled
    if excess > 1e-9:
        last_price, last_qty = used[-1]
        used[-1] = (last_price, last_qty - excess)
        used = [(p, q) for p, q in used if q > 1e-9]
    vwap = sum(p * q for p, q in used) / filled
    return filled, vwap, used


def bankers_cents(x: float) -> float:
    """Round ``x`` to whole cents using IEEE/banker's round-half-to-even."""
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def effective_rebate(fees_cfg: dict[str, Any], on_date: date) -> float:
    """Return active API taker rebate fraction on ``on_date`` (0.0 after ``rebate_until``)."""
    rebate = float(fees_cfg.get("api_taker_rebate", 0.0))
    until = date.fromisoformat(str(fees_cfg.get("rebate_until", "1970-01-01")))
    return rebate if on_date <= until else 0.0


def taker_fee(
    levels: list[PriceLevel],
    fees_cfg: dict[str, Any],
    on: date,
    theta: float | None = None,
) -> tuple[float, float]:
    """Return ``(gross_fee, net_fee_after_rebate)``.

    Fee = ``theta * C * p * (1 - p)``, banker's rounded to $0.01.
    ``theta`` is the per-market coefficient (PM US ``feeCoefficient``), falling back to ``[fees].taker_theta``.
    """
    theta = float(fees_cfg["taker_theta"]) if not theta else float(theta)
    exact = sum(theta * q * p * (1 - p) for p, q in levels)
    gross = bankers_cents(exact)
    rebate = effective_rebate(fees_cfg, on)
    net = gross * (1 - rebate)
    return gross, round(net, 4)
