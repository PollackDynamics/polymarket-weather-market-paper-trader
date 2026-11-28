"""Slack Incoming Webhook poster. Skips gracefully if not configured."""
from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger("paper.slack")

_SLACK_USERNAME = "Polymarket Trader"
_POST_TIMEOUT_SEC = 15


def is_configured() -> bool:
    """Return True when SLACK_WEBHOOK_URL is set to a non-empty value."""
    return bool(os.environ.get("SLACK_WEBHOOK_URL", "").strip())


def post(text: str, dry_run: bool = False) -> bool:
    """Post ``text`` to the configured Slack webhook; return True only on HTTP < 300."""
    url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if dry_run or not url:
        log.info(
            "[slack %s] %s",
            "dry-run" if dry_run else "not configured; local only",
            text.replace("\n", " | ")[:1500],
        )
        return False
    try:
        resp = requests.post(
            url,
            json={"text": text, "username": _SLACK_USERNAME},
            timeout=_POST_TIMEOUT_SEC,
        )
        if resp.status_code >= 300:
            log.warning("slack post failed: HTTP %s %s", resp.status_code, resp.text[:200])
            return False
        return True
    except requests.RequestException as exc:
        log.warning("slack post failed: %s", type(exc).__name__)
        return False
