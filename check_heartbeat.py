"""Watchdog (run every 15 min by Task Scheduler): alert + restart if the bot's heartbeat is stale.

If a live process running THIS project's ``run_paper.py`` exists while the heartbeat is stale
AND that process has been alive longer than the stale threshold, the watchdog ends the scheduled
task, waits up to 20 s for clean exit, force-terminates only those matched hung PIDs if still
alive, and then starts the task again. Freshly started processes that have not outlived the
stale threshold are not treated as hung (and do not trigger restarts or alerts).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Sequence

from paper.config import DATA_DIR, HEARTBEAT_PATH, PROJECT_DIR, STOP_FLAG, load_config, load_env
from paper.util import setup_logging

TASK_NAME = "PolymarketPaperBot"
END_WAIT_SEC = 20.0
KILL_WAIT_SEC = 5.0
POLL_INTERVAL_SEC = 1.0

_PS_LIST_PROCS = (
    "Get-CimInstance Win32_Process | "
    "Where-Object { $_.CommandLine } | "
    "ForEach-Object { "
    "$c = if ($_.CreationDate) { $_.CreationDate.ToUniversalTime().ToString('o') } else { '' }; "
    '"$($_.ProcessId)`t$($_.CommandLine)`t$c" }'
)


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


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _parse_creation_ts(raw: str | None) -> float | None:
    """Parse an ISO-8601/CIM process creation timestamp into UTC epoch seconds, or None."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or ("T" not in s and "t" not in s and " " not in s):
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # .NET 'o' format emits 7 fractional digits; Python fromisoformat accepts up to 6.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def list_processes() -> list[tuple[int, str, str]]:
    """Return ``(pid, cmdline, created_iso)`` triples for running Windows processes."""
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", _PS_LIST_PROCS],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=_creationflags(),
    )
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        return []
    out: list[tuple[int, str, str]] = []
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        parts = line.split("\t")
        pid_s = parts[0]
        if len(parts) >= 3:
            cmd = "\t".join(parts[1:-1]).strip()
            created_raw = parts[-1].strip()
        else:
            cmd = parts[1].strip()
            created_raw = ""
        try:
            pid = int(pid_s.strip())
        except ValueError:
            continue
        if pid > 0 and cmd:
            out.append((pid, cmd, created_raw))
    return out


def match_bot_procs(
    procs: Sequence[tuple[int, str] | tuple[int, str, str]],
    project_dir: Path | str | None = None,
) -> list[tuple[int, float | None]]:
    """Return sorted ``(pid, created_ts)`` pairs running THIS project's ``run_paper.py``."""
    root = PROJECT_DIR if project_dir is None else project_dir
    target = _norm_cmdline(os.path.join(_norm_path(root), "run_paper.py"))
    pat = re.compile(r'(?:^|[\s"\'])' + re.escape(target) + r'(?:$|[\s"\'])')
    self_pid = os.getpid()
    matched: dict[int, float | None] = {}
    for entry in procs:
        pid = entry[0]
        cmd = entry[1]
        created_raw = entry[2] if len(entry) >= 3 else ""
        if pid <= 0 or pid == self_pid:
            continue
        if pat.search(_norm_cmdline(cmd)):
            if pid not in matched:
                matched[pid] = _parse_creation_ts(created_raw)
    return sorted(matched.items())


def match_bot_pids(
    procs: Sequence[tuple[int, str] | tuple[int, str, str]],
    project_dir: Path | str | None = None,
) -> list[int]:
    """Return PIDs whose command line runs THIS project's ``run_paper.py`` (never another folder)."""
    return [pid for pid, _ in match_bot_procs(procs, project_dir=project_dir)]


def find_bot_procs(project_dir: Path | str | None = None) -> list[tuple[int, float | None]]:
    """Query running processes and return ``(pid, created_ts)`` running THIS project's ``run_paper.py``."""
    return match_bot_procs(list_processes(), project_dir=project_dir)


def find_bot_pids(project_dir: Path | str | None = None) -> list[int]:
    """Query running processes and return PIDs running THIS project's ``run_paper.py``."""
    return [pid for pid, _ in find_bot_procs(project_dir=project_dir)]


def _wait_until_gone(
    target_pids: list[int],
    project_dir: Path | str | None,
    timeout_sec: float,
    poll_sec: float = POLL_INTERVAL_SEC,
) -> list[int]:
    """Poll until none of ``target_pids`` remain alive or ``timeout_sec`` elapses; return remaining PIDs."""
    want = set(target_pids)
    deadline = time.time() + timeout_sec
    while True:
        alive = [p for p in find_bot_pids(project_dir) if p in want]
        if not alive:
            return []
        remaining_sec = deadline - time.time()
        if remaining_sec <= 0:
            return alive
        time.sleep(min(poll_sec, remaining_sec))


def main() -> None:
    load_env()
    log = setup_logging()
    if STOP_FLAG.exists():
        return
    cfg = load_config()
    stale_after = float(cfg["reporting"].get("watchdog_stale_min", 10)) * 60
    age = None
    if HEARTBEAT_PATH.exists():
        try:
            age = time.time() - json.loads(HEARTBEAT_PATH.read_text())["ts"]
        except Exception:
            age = None
    if age is not None and age < stale_after:
        return

    state_path = DATA_DIR / "watchdog_state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    age_short = "missing" if age is None else f"{age/60:.0f} min"
    age_alert = "missing" if age is None else f"{age/60:.0f} min old"

    matched_procs: list[tuple[int, float | None]] = []
    try:
        matched_procs = find_bot_procs(PROJECT_DIR)
    except Exception as exc:  # noqa: BLE001
        log.warning("watchdog could not query running processes: %s", exc)

    hung_pids: list[int] = []
    young_procs: list[tuple[int, float]] = []
    unknown_age_pids: list[int] = []
    now_check = time.time()
    for pid, created_ts in matched_procs:
        if created_ts is None:
            unknown_age_pids.append(pid)
            log.warning(
                "watchdog: could not parse creation time for bot process %d; not treating as hung",
                pid,
            )
            continue
        proc_age = max(0.0, now_check - created_ts)
        if proc_age > stale_after:
            hung_pids.append(pid)
        else:
            young_procs.append((pid, proc_age))

    for pid, proc_age in young_procs:
        log.info(
            "watchdog: heartbeat stale (%s) but bot process %d started %.0f s ago; not treating as hung",
            age_short,
            pid,
            proc_age,
        )

    if matched_procs and not hung_pids and not unknown_age_pids:
        return

    if hung_pids:
        pid_label = ",".join(str(p) for p in hung_pids)
        log.warning(
            "watchdog: heartbeat stale (%s) with hung process %s; ending task %s",
            age_short,
            pid_label,
            TASK_NAME,
        )
        try:
            subprocess.run(
                ["schtasks", "/End", "/TN", TASK_NAME],
                capture_output=True,
                timeout=30,
                creationflags=_creationflags(),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("watchdog could not end task: %s", exc)

        still_alive = _wait_until_gone(hung_pids, PROJECT_DIR, END_WAIT_SEC, POLL_INTERVAL_SEC)
        if still_alive:
            for pid in still_alive:
                log.warning(
                    "watchdog: hung process %d still alive after schtasks /End; terminating",
                    pid,
                )
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=30,
                        creationflags=_creationflags(),
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("watchdog could not terminate pid %d: %s", pid, exc)
            _wait_until_gone(still_alive, PROJECT_DIR, KILL_WAIT_SEC, POLL_INTERVAL_SEC)
    else:
        log.warning("watchdog: heartbeat stale (%s); starting task %s", age_short, TASK_NAME)

    try:
        subprocess.run(
            ["schtasks", "/Run", "/TN", TASK_NAME],
            capture_output=True,
            timeout=30,
            creationflags=_creationflags(),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("watchdog could not start task: %s", exc)

    if time.time() - state.get("last_alert", 0) > 2 * 3600:
        from paper import slack

        suffix = f" (hung process {','.join(str(p) for p in hung_pids)} stopped)" if hung_pids else ""
        slack.post(
            f":warning: Paper bot heartbeat is stale ({age_alert}). "
            f"Watchdog tried to restart it{suffix}."
        )
        state["last_alert"] = time.time()
        state_path.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
