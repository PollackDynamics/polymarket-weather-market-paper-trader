"""Live-trading interface: INTENTIONALLY NOT IMPLEMENTED.

This bot is paper-only. Every method here raises. The guard requires BOTH
config [general].live_trading = true AND env LIVE_TRADING=true, and even then
raises NotImplementedError until a reviewed live implementation is written.

Nothing in this package calls an order create / modify / cancel endpoint.
"""
from __future__ import annotations

import os
from typing import Any, NoReturn


class LiveTradingDisabled(RuntimeError):
    """Raised whenever live-order execution is attempted while paper-only safeguards are active."""


def require_live(config: Any) -> None:
    """Verify both ``[general].live_trading`` and ``LIVE_TRADING=true`` are enabled, else raise."""
    cfg_flag = bool(config["general"].get("live_trading", False))
    env_flag = os.environ.get("LIVE_TRADING", "false").strip().lower() == "true"
    if not (cfg_flag and env_flag):
        raise LiveTradingDisabled(
            "LIVE_TRADING is false: paper mode only. Refusing to touch any order endpoint."
        )


class LiveBroker:
    """Placeholder for a future live broker. Do not use."""

    def __init__(self, config: Any) -> None:
        self.config = config

    def buy(self, market_slug: str, side: str, contracts: int, limit_price: float) -> NoReturn:
        """Refuse order submission in paper mode."""
        require_live(self.config)
        raise NotImplementedError("Live order placement is not implemented (paper phase).")

    def cancel(self, order_id: str) -> NoReturn:
        """Refuse order cancellation in paper mode."""
        require_live(self.config)
        raise NotImplementedError("Live order cancel is not implemented (paper phase).")

    def modify(self, order_id: str, **changes: Any) -> NoReturn:
        """Refuse order modification in paper mode."""
        require_live(self.config)
        raise NotImplementedError("Live order modify is not implemented (paper phase).")
