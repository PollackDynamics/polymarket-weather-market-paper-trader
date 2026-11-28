"""Logging, time helpers and single-instance lock."""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import IO
from zoneinfo import ZoneInfo

from .config import DATA_DIR, LOG_DIR, secret_values

ET = ZoneInfo("America/New_York")


class RedactFilter(logging.Filter):
    """Scrub API keys / webhook URL from every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        secrets = secret_values()
        if secrets:
            msg = record.getMessage()
            changed = False
            for secret in secrets:
                if secret and secret in msg:
                    msg = msg.replace(secret, "[REDACTED]")
                    changed = True
            if changed:
                record.msg, record.args = msg, ()
        return True


def setup_logging(console: bool = False, level: int = logging.INFO) -> logging.Logger:
    """Configure the ``paper`` rotating file logger (and optional stdout stream) with secret redaction."""
    log = logging.getLogger("paper")
    log.setLevel(level)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(LOG_DIR / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    file_handler.addFilter(RedactFilter())
    log.addHandler(file_handler)
    if console and sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(fmt)
        stream_handler.addFilter(RedactFilter())
        log.addHandler(stream_handler)
    # Quiet noisy third-party transport loggers.
    for name in ("websockets", "urllib3", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return log


def utcnow() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def parse_ts(s: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime, or None."""
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    # Trim nanoseconds to microseconds.
    if "." in s:
        head, rest = s.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6]}{tz}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def et(dt: datetime | float) -> datetime:
    """Convert a datetime or Unix timestamp to America/New_York (ET)."""
    if isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(dt, timezone.utc)
    return dt.astimezone(ET)


def fmt_et(ts: float | datetime | None) -> str:
    """Format a timestamp in compact ET display form (e.g. ``Sat Nov 28 12:00 AM ET``), or ``'-'``."""
    if ts is None:
        return "-"
    return et(ts).strftime("%a %b %d %I:%M %p ET").replace(" 0", " ")


class InstanceLock:
    """Prevent two bot processes from running at once (works on Windows and POSIX)."""

    def __init__(self, name: str = "bot.lock") -> None:
        self.path = DATA_DIR / name
        self.fh: IO[str] | None = None

    def acquire(self) -> bool:
        """Attempt non-blocking exclusive lock acquisition; return True if acquired."""
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        """Release the exclusive file lock and close the underlying handle."""
        if not self.fh:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self.fh.close()
        self.fh = None
