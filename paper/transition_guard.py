"""Startup and mid-run transition safety guard against a legacy bot folder.

Prevents a new checkout from trading alongside a legacy bot folder
(configured via ``[transition].old_bot_dir``) during cutover (HANDOFF section 24).
Because ``InstanceLock`` (``data\\bot.lock``) and ``data\\paper.db`` are per-folder,
two checkouts would otherwise not exclude each other.

The guard treats the old bot as ALIVE if either:
  1. Any running Windows process has a command line containing
     ``<old_bot_dir>\\run_paper.py`` (case-insensitive, normalized slashes;
     never matching this project's own folder), OR
  2. ``<old_bot_dir>\\data\\heartbeat.json`` exists with ``ts`` younger than
     ``old_heartbeat_max_age_min`` minutes, UNLESS ``<old_bot_dir>\\data\\STOP``
     exists and no running process matches ``<old_bot_dir>\\run_paper.py``
     (clean shutdown: allows immediate cutover without waiting for the
     heartbeat window to expire).

Process detection fails closed: if querying running processes fails or times out,
the old bot is treated as ALIVE and the reason is logged.

Remove or disable via ``[transition] old_bot_guard = false`` in ``config.toml``
only after cutover is verified.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

from .config import PROJECT_DIR, Config

log = logging.getLogger("paper.transition")

EXIT_OLD_BOT_RUNNING = 3
RECHECK_INTERVAL_SEC = 60.0
PROCESS_QUERY_TIMEOUT_SEC = 10.0


def _norm_path(p: Path | str) -> str:
    raw = str(p).strip().replace("/", "\\")
    try:
        resolved = str(Path(raw).resolve())
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(resolved)).replace("/", "\\")


def _norm_cmdline(text: str) -> str:
    s = text.replace("/", "\\").lower()
    return re.sub(r"(?<!^)\\{2,}", r"\\", s)


def list_process_command_lines(timeout_sec: float = PROCESS_QUERY_TIMEOUT_SEC) -> list[str]:
    """Return command lines of all running Windows processes via PowerShell CIM query."""
    ps = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine } | "
        "ForEach-Object { $_.CommandLine }"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:200]
        raise RuntimeError(f"powershell exited {proc.returncode}: {err}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


DEFAULT_OLD_BOT_DIR = ""


class TransitionGuard:
    """Checks whether a legacy bot instance is still alive in ``old_bot_dir``."""

    def __init__(
        self,
        enabled: bool,
        old_bot_dir: Path | str,
        heartbeat_max_age_min: float = 10.0,
        project_dir: Path | str | None = None,
        recheck_interval_sec: float = RECHECK_INTERVAL_SEC,
        process_lister: Callable[[], list[str]] | None = None,
        is_windows: bool | None = None,
    ):
        self.enabled = bool(enabled)
        self.old_bot_dir = str(old_bot_dir).strip()
        self.heartbeat_max_age_min = float(heartbeat_max_age_min)
        self.project_dir = str(PROJECT_DIR if project_dir is None else project_dir)
        self.recheck_interval_sec = float(recheck_interval_sec)
        self._process_lister = process_lister
        self._is_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
        self._last_check: float | None = None
        self._alive: bool = False
        self._last_reason: str = ""

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        project_dir: Path | str | None = None,
        process_lister: Callable[[], list[str]] | None = None,
    ) -> "TransitionGuard":
        tr = cfg.raw.get("transition", {})
        return cls(
            enabled=bool(tr.get("old_bot_guard", True)),
            old_bot_dir=str(tr.get("old_bot_dir", DEFAULT_OLD_BOT_DIR)),
            heartbeat_max_age_min=float(tr.get("old_heartbeat_max_age_min", 10.0)),
            project_dir=project_dir,
            process_lister=process_lister,
        )

    @property
    def active(self) -> bool:
        """False when disabled or when ``old_bot_dir`` points to this project's own folder."""
        if not self.enabled or not self.old_bot_dir:
            return False
        if _norm_path(self.old_bot_dir) == _norm_path(self.project_dir):
            return False
        return True

    def _fresh_heartbeat_reason(self, now: float) -> str | None:
        """Return a reason string if ``<old_bot_dir>/data/heartbeat.json`` is fresh, else None."""
        hb = Path(self.old_bot_dir) / "data" / "heartbeat.json"
        if not hb.exists():
            return None
        try:
            data = json.loads(hb.read_text(encoding="utf-8"))
            ts = float(data["ts"])
            age_sec = now - ts
            if age_sec < self.heartbeat_max_age_min * 60.0:
                return (
                    f"heartbeat {max(0.0, age_sec) / 60.0:.1f} min old "
                    f"(< {self.heartbeat_max_age_min:g} min)"
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "could not parse old bot heartbeat %s (%s); falling through to process check",
                hb,
                type(exc).__name__,
            )
        return None

    def _check_process(self) -> tuple[bool, str]:
        """Check running process command lines. Fails closed on error."""
        lister = self._process_lister or list_process_command_lines
        try:
            cmdlines = lister()
        except Exception as exc:  # noqa: BLE001
            return True, f"process detection failed: {type(exc).__name__}: {exc}"
        old_target = _norm_cmdline(os.path.join(_norm_path(self.old_bot_dir), "run_paper.py"))
        own_target = _norm_cmdline(os.path.join(_norm_path(self.project_dir), "run_paper.py"))
        for cmd in cmdlines:
            norm = _norm_cmdline(cmd)
            if own_target in norm:
                continue
            if old_target in norm:
                return True, f"running process matches {old_target}"
        return False, ""

    def check(self, now: float | None = None) -> tuple[bool, str]:
        """Return ``(is_alive, reason)`` for the configured ``old_bot_dir``."""
        if not self.active:
            return False, ""
        now = time.time() if now is None else now
        stop_flag = Path(self.old_bot_dir) / "data" / "STOP"
        try:
            stop_exists = stop_flag.exists()
        except OSError as exc:
            return True, f"STOP flag check failed: {type(exc).__name__}: {exc}"

        hb_reason = self._fresh_heartbeat_reason(now)

        # Fresh heartbeat without STOP flag -> alive (no process query needed).
        if hb_reason and not stop_exists:
            return True, hb_reason

        if self._is_windows or self._process_lister is not None:
            proc_alive, proc_reason = self._check_process()
            if proc_alive:
                return True, proc_reason
            if stop_exists and hb_reason:
                log.info(
                    "old bot at %s has STOP flag (%s) and no matching process; "
                    "ignoring fresh %s and treating as not alive",
                    self.old_bot_dir,
                    stop_flag,
                    hb_reason,
                )
            return False, ""

        # Non-Windows without an injected process lister cannot verify no process is running;
        # fail closed if heartbeat is still fresh.
        if hb_reason:
            return True, hb_reason
        return False, ""

    def refuse_startup(self, now: float | None = None) -> bool:
        """Check at startup; log ERROR and return True if the old bot is alive."""
        alive, reason = self.check(now=now)
        if alive:
            log.error("old bot at %s is still running (%s); refusing to start", self.old_bot_dir, reason)
            return True
        return False

    def blocks_entries(self, now: float | None = None) -> bool:
        """Mid-run cached check (at most once per ``recheck_interval_sec``).

        Returns True while the old bot is alive, logging once per state transition.
        """
        if not self.active:
            return False
        now = time.time() if now is None else now
        if self._last_check is None or now - self._last_check >= self.recheck_interval_sec:
            alive, reason = self.check(now=now)
            self._last_check = now
            if alive != self._alive:
                if alive:
                    log.warning(
                        "old bot at %s is running (%s); skipping new entries (settlement/heartbeat continue)",
                        self.old_bot_dir,
                        reason,
                    )
                else:
                    log.info(
                        "old bot at %s is no longer running; resuming entry evaluation",
                        self.old_bot_dir,
                    )
            self._alive = alive
            self._last_reason = reason
        return self._alive
