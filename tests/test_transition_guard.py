"""Offline tests for the transition safety guard (paper/transition_guard.py).

Uses temporary directories and a patched process lister (no live bot access,
no Slack posts, no network).
Run: .venv\\Scripts\\python.exe tests\\test_transition_guard.py
"""
from __future__ import annotations

import re
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

# Ensure tests never post to Slack even if SLACK_WEBHOOK_URL is set in the shell.
os.environ.pop("SLACK_WEBHOOK_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_paper  # noqa: E402
from paper import config as C  # noqa: E402
from paper import engine as E  # noqa: E402
from paper import slack  # noqa: E402
from paper.config import load_config  # noqa: E402
from paper.db import DB  # noqa: E402
from paper.engine import Engine  # noqa: E402
from paper.transition_guard import EXIT_OLD_BOT_RUNNING, TransitionGuard  # noqa: E402
from test_offline import FakeRest, FakeStream  # noqa: E402


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def write_hb(root: Path, ts: float) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    hb = data / "heartbeat.json"
    hb.write_text(json.dumps({"ts": ts, "pid": 99999}), encoding="utf-8")
    return hb


def write_stop(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    stop = data / "STOP"
    stop.write_text("", encoding="utf-8")
    return stop


def test_config_section() -> None:
    cfg = load_config()
    tr = cfg.raw.get("transition") or {}
    # Off by default in the shipped config.toml; set old_bot_dir and old_bot_guard = true to enable.
    assert tr.get("old_bot_guard") is False
    assert tr.get("old_bot_dir") == ""
    assert float(tr.get("old_heartbeat_max_age_min")) == 10.0


def test_disabled_guard_is_noop() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    write_hb(old_dir, now - 10)
    called = []
    guard = TransitionGuard(
        enabled=False,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: called.append(1) or [f'pythonw.exe "{old_dir}\\run_paper.py"'],
    )
    assert not guard.active
    assert guard.check(now=now) == (False, "")
    assert not called


def test_same_folder_guard_is_noop() -> None:
    tmp = Path(tempfile.mkdtemp())
    same = tmp / "Same Folder"
    same.mkdir()
    now = 1_800_000_000.0
    write_hb(same, now - 5)
    # Different slashes and case should still resolve as the same directory on Windows.
    alt_str = str(same).replace("\\", "/").upper()
    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=alt_str,
        heartbeat_max_age_min=10,
        project_dir=same,
        process_lister=lambda: [f'pythonw.exe "{same}\\run_paper.py"'],
    )
    assert not guard.active
    assert guard.check(now=now) == (False, "")


def test_heartbeat_fresh_vs_stale() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    write_hb(old_dir, now - 9 * 60)  # 9 min old < 10 min -> ALIVE
    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: [],
    )
    alive, reason = guard.check(now=now)
    assert alive and "heartbeat" in reason, (alive, reason)

    write_hb(old_dir, now - 11 * 60)  # 11 min old >= 10 min -> stale; no process -> NOT alive
    alive, reason = guard.check(now=now)
    assert not alive and reason == "", (alive, reason)


def test_process_detection_matching_and_exclusions() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir = tmp / "polymarket-bot"
    new_dir = tmp / "software projects" / "polymarket weather market paper trader"
    sibling = tmp / "polymarket-bot-v2"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    sibling.mkdir(parents=True)
    now = 1_800_000_000.0

    # Own folder and sibling prefix must NOT match
    safe_procs = [
        f'"{new_dir}\\.venv\\Scripts\\pythonw.exe" "{new_dir}\\run_paper.py"',
        f'python.exe "{sibling}\\run_paper.py"',
        "powershell.exe -NoProfile -Command Get-CimInstance Win32_Process",
    ]
    g_safe = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: safe_procs,
    )
    assert g_safe.check(now=now) == (False, "")

    # Forward slashes and mixed case for old_dir MUST match
    old_slash = str(old_dir).replace("\\", "/").upper()
    g_match = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: safe_procs + [f'pythonw.exe "{old_slash}/RUN_PAPER.PY"'],
    )
    alive, reason = g_match.check(now=now)
    assert alive and "running process" in reason, (alive, reason)


def test_process_detection_fails_closed() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()

    def boom():
        raise TimeoutError("CIM query timed out")

    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=boom,
    )
    alive, reason = guard.check(now=1_800_000_000.0)
    assert alive and "process detection failed" in reason and "TimeoutError" in reason, (alive, reason)


def test_cmd_run_refuses_startup_with_code_3_and_no_side_effects() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    (new_dir / "data").mkdir(parents=True)
    (new_dir / "logs").mkdir(parents=True)
    now = time.time()
    write_hb(old_dir, now - 30)

    cfg_path = new_dir / "config.toml"
    cfg_text = Path(C.CONFIG_PATH).read_text(encoding="utf-8")
    cfg_text = re.sub(r'(?m)^old_bot_dir\s*=\s*.*$', lambda _m: f"old_bot_dir = '{old_dir}'", cfg_text)
    cfg_text = re.sub(r"(?m)^old_bot_guard\s*=\s*(true|false)", "old_bot_guard = true", cfg_text)
    cfg_path.write_text(cfg_text, encoding="utf-8")

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    slack_calls = []

    try:
        with (
            mock.patch.object(run_paper, "setup_logging", return_value=logging.getLogger("paper")),
            mock.patch.object(run_paper, "load_config", side_effect=lambda: load_config(cfg_path)),
            mock.patch.object(run_paper, "InstanceLock") as mock_lock,
            mock.patch.object(run_paper, "build") as mock_build,
            mock.patch.object(slack, "post", side_effect=lambda *a, **kw: slack_calls.append(a)),
        ):
            rc = run_paper.cmd_run(minutes=None, console=False)
            assert rc == EXIT_OLD_BOT_RUNNING == 3, rc
            mock_lock.assert_not_called()
            mock_build.assert_not_called()
            assert not slack_calls
            assert not (new_dir / "data" / "paper.db").exists()
            assert not (new_dir / "data" / "heartbeat.json").exists()
            assert not (new_dir / "data" / "bot.lock").exists()

            # Also check --minutes mode is blocked identically
            rc2 = run_paper.cmd_run(minutes=1.0, console=False)
            assert rc2 == 3, rc2
            mock_lock.assert_not_called()
    finally:
        tr_log.removeHandler(handler)

    err_msgs = [
        (r.levelname, r.name, r.getMessage())
        for r in handler.records
        if r.levelname == "ERROR" and r.name == "paper.transition"
    ]
    assert err_msgs, "expected ERROR log on paper.transition"
    assert f"old bot at {old_dir} is still running (" in err_msgs[0][2]
    assert err_msgs[0][2].endswith("); refusing to start")


def test_mid_run_recheck_interval_skips_entries_and_logs_once_per_state_change() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    hb_out = new_dir / "hb.json"

    cfg_path = new_dir / "config.toml"
    cfg_text = Path(C.CONFIG_PATH).read_text(encoding="utf-8").replace("rain_enabled = true", "rain_enabled = false")
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)

    eng = Engine(cfg, DB(new_dir / "t.db"), FakeRest(), FakeStream(), dry_slack=True)
    eng.last_disc = 1e18  # skip discovery

    lister_calls = [0]
    proc_list: list[str] = []

    def lister() -> list[str]:
        lister_calls[0] += 1
        return list(proc_list)

    eng.transition_guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        recheck_interval_sec=60.0,
        process_lister=lister,
    )

    entries_calls = []
    settle_calls = []
    hb_calls = []
    eng.evaluate_entries = lambda now: entries_calls.append(now)  # type: ignore[method-assign]
    eng.settle = lambda now: settle_calls.append(now)  # type: ignore[method-assign]
    eng.heartbeat = lambda now: hb_calls.append(now)  # type: ignore[method-assign]

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    t0 = 1_800_000_000.0

    try:
        with mock.patch.object(E, "HEARTBEAT_PATH", hb_out), mock.patch.object(E.time, "time") as mock_time:
            # t0: old bot NOT alive -> entries run
            mock_time.return_value = t0
            eng.step()
            assert len(entries_calls) == 1 and len(settle_calls) == 1 and len(hb_calls) == 1
            assert lister_calls[0] == 1

            # t0 + 30s: old bot starts, but within 60s cache -> still uses cached False (no extra process query)
            proc_list.append(f'pythonw.exe "{old_dir}\\run_paper.py"')
            mock_time.return_value = t0 + 30
            eng.step()
            assert lister_calls[0] == 1
            assert len(entries_calls) == 2

            # t0 + 61s: 60s elapsed -> re-checks -> detects old bot -> skips entries, settle & heartbeat continue
            mock_time.return_value = t0 + 61
            eng.step()
            assert lister_calls[0] == 2
            assert len(entries_calls) == 2  # skipped!
            assert len(settle_calls) == 3 and len(hb_calls) == 3

            # t0 + 122s: still alive -> still skips entries, NO duplicate state-change log
            mock_time.return_value = t0 + 122
            eng.step()
            assert lister_calls[0] == 3
            assert len(entries_calls) == 2
            assert len(settle_calls) == 4 and len(hb_calls) == 4

            warns = [r for r in handler.records if r.levelname == "WARNING" and r.name == "paper.transition"]
            assert len(warns) == 1, f"expected 1 warning on state change, got {len(warns)}"

            # t0 + 183s: old bot stops -> logs recovery once and resumes entries
            proc_list.clear()
            mock_time.return_value = t0 + 183
            eng.step()
            assert lister_calls[0] == 4
            assert len(entries_calls) == 3
            infos = [r for r in handler.records if r.levelname == "INFO" and r.name == "paper.transition"]
            assert len(infos) == 1, f"expected 1 recovery info log, got {len(infos)}"
    finally:
        tr_log.removeHandler(handler)


def test_read_only_cli_modes_not_blocked() -> None:
    tmp = Path(tempfile.mkdtemp())
    hb = tmp / "no_hb.json"
    stop = tmp / "no_stop"
    # Even if TransitionGuard.refuse_startup would return True, --status / --discover / --report must not invoke it.
    with (
        mock.patch.object(TransitionGuard, "refuse_startup", side_effect=AssertionError("must not run")),
        mock.patch.object(run_paper, "HEARTBEAT_PATH", hb),
        mock.patch.object(run_paper, "STOP_FLAG", stop),
        mock.patch("paper.db.DB", return_value=DB(tmp / "s.db")),
    ):
        assert run_paper.cmd_status() == 0

    # --report daily (dry, no --post) must not invoke refuse_startup
    cfg = load_config()
    eng = Engine(cfg, DB(tmp / "r.db"), FakeRest(), FakeStream(), dry_slack=True)
    with (
        mock.patch.object(TransitionGuard, "refuse_startup", side_effect=AssertionError("must not run")),
        mock.patch.object(run_paper, "build", return_value=eng),
    ):
        assert run_paper.cmd_report("daily", post=False) == 0

    # --discover must not invoke refuse_startup
    with (
        mock.patch.object(TransitionGuard, "refuse_startup", side_effect=AssertionError("must not run")),
        mock.patch.object(run_paper, "build", return_value=eng),
    ):
        assert run_paper.cmd_discover(any_time=False) == 0


def test_powershell_process_lister_parsing_and_error() -> None:
    from paper.transition_guard import list_process_command_lines

    fake_ok = mock.Mock(returncode=0, stdout='python.exe "C:\\a\\b.py"\n\n  powershell.exe  \n', stderr="")
    with mock.patch("paper.transition_guard.subprocess.run", return_value=fake_ok) as m_run:
        lines = list_process_command_lines(timeout_sec=5.0)
        assert lines == ['python.exe "C:\\a\\b.py"', "powershell.exe"], lines
        assert m_run.call_args.kwargs["timeout"] == 5.0

    fake_err = mock.Mock(returncode=1, stdout="", stderr="Access denied")
    with mock.patch("paper.transition_guard.subprocess.run", return_value=fake_err):
        try:
            list_process_command_lines()
            raise AssertionError("expected RuntimeError on non-zero exit")
        except RuntimeError as exc:
            assert "exited 1" in str(exc)


def test_stop_flag_and_no_process_ignores_fresh_heartbeat_and_logs_info() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    write_hb(old_dir, now - 30)  # 0.5 min old (fresh)
    stop = write_stop(old_dir)

    own_proc = f'"{new_dir}\\.venv\\Scripts\\pythonw.exe" "{new_dir}\\run_paper.py"'
    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: [own_proc],
    )

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    try:
        assert guard.check(now=now) == (False, "")
        assert not guard.refuse_startup(now=now)
        infos = [r for r in handler.records if r.levelname == "INFO" and r.name == "paper.transition"]
        errs = [r for r in handler.records if r.levelname == "ERROR" and r.name == "paper.transition"]
        assert len(infos) == 2, f"expected 2 INFO logs (check + refuse_startup), got {len(infos)}"
        assert not errs, f"expected no ERROR logs, got {errs}"
        msg = infos[0].getMessage()
        assert "STOP" in msg and "heartbeat" in msg and "no matching process" in msg, msg

        # Without STOP, the same fresh heartbeat MUST still treat the old bot as alive.
        stop.unlink()
        alive, reason = guard.check(now=now)
        assert alive and "heartbeat" in reason, (alive, reason)
    finally:
        tr_log.removeHandler(handler)


def test_stop_flag_with_matching_process_still_alive() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    hb = write_hb(old_dir, now - 30)
    write_stop(old_dir)

    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: [f'pythonw.exe "{old_dir}\\run_paper.py"'],
    )

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    try:
        alive, reason = guard.check(now=now)
        assert alive and "running process" in reason, (alive, reason)
        assert guard.refuse_startup(now=now)
        infos = [r for r in handler.records if r.levelname == "INFO" and r.name == "paper.transition"]
        errs = [r for r in handler.records if r.levelname == "ERROR" and r.name == "paper.transition"]
        assert not infos, f"expected no INFO override log when process is running, got {infos}"
        assert len(errs) == 1

        # Even without heartbeat.json, STOP + matching process is still alive.
        hb.unlink()
        alive2, reason2 = guard.check(now=now)
        assert alive2 and "running process" in reason2, (alive2, reason2)
    finally:
        tr_log.removeHandler(handler)


def test_stop_flag_with_process_detection_error_fails_closed() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    write_hb(old_dir, now - 30)
    write_stop(old_dir)

    def boom() -> list[str]:
        raise TimeoutError("CIM query timed out")

    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=boom,
    )

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    try:
        alive, reason = guard.check(now=now)
        assert alive and "process detection failed" in reason and "TimeoutError" in reason, (alive, reason)
        infos = [r for r in handler.records if r.levelname == "INFO" and r.name == "paper.transition"]
        assert not infos, f"expected no INFO override log on detection error, got {infos}"
    finally:
        tr_log.removeHandler(handler)


def test_stop_flag_with_stale_or_missing_heartbeat_no_info_spam() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    hb = write_hb(old_dir, now - 11 * 60)  # stale (>= 10 min)
    write_stop(old_dir)

    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=lambda: [],
    )

    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    try:
        assert guard.check(now=now) == (False, "")
        hb.unlink()
        assert guard.check(now=now) == (False, "")
        infos = [r for r in handler.records if r.levelname == "INFO" and r.name == "paper.transition"]
        assert not infos, f"expected no INFO log when heartbeat is stale/missing, got {infos}"
    finally:
        tr_log.removeHandler(handler)


def test_stop_flag_same_folder_is_noop() -> None:
    tmp = Path(tempfile.mkdtemp())
    same = tmp / "Same Folder"
    same.mkdir()
    now = 1_800_000_000.0
    write_hb(same, now - 10)
    write_stop(same)
    called = []
    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=str(same).replace("\\", "/").upper(),
        heartbeat_max_age_min=10,
        project_dir=same,
        process_lister=lambda: called.append(1) or [f'pythonw.exe "{same}\\run_paper.py"'],
    )
    handler = ListHandler()
    tr_log = logging.getLogger("paper.transition")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    try:
        assert not guard.active
        assert guard.check(now=now) == (False, "")
        assert not called
        assert not handler.records
    finally:
        tr_log.removeHandler(handler)


def test_stop_flag_without_process_check_capability_fails_closed() -> None:
    tmp = Path(tempfile.mkdtemp())
    old_dir, new_dir = tmp / "old-bot", tmp / "new-bot"
    old_dir.mkdir()
    new_dir.mkdir()
    now = 1_800_000_000.0
    write_hb(old_dir, now - 30)
    write_stop(old_dir)

    guard = TransitionGuard(
        enabled=True,
        old_bot_dir=old_dir,
        heartbeat_max_age_min=10,
        project_dir=new_dir,
        process_lister=None,
        is_windows=False,
    )
    alive, reason = guard.check(now=now)
    assert alive and "heartbeat" in reason, (alive, reason)


def main() -> None:
    test_config_section()
    test_disabled_guard_is_noop()
    test_same_folder_guard_is_noop()
    test_heartbeat_fresh_vs_stale()
    test_process_detection_matching_and_exclusions()
    test_process_detection_fails_closed()
    test_cmd_run_refuses_startup_with_code_3_and_no_side_effects()
    test_mid_run_recheck_interval_skips_entries_and_logs_once_per_state_change()
    test_read_only_cli_modes_not_blocked()
    test_powershell_process_lister_parsing_and_error()
    test_stop_flag_and_no_process_ignores_fresh_heartbeat_and_logs_info()
    test_stop_flag_with_matching_process_still_alive()
    test_stop_flag_with_process_detection_error_fails_closed()
    test_stop_flag_with_stale_or_missing_heartbeat_no_info_spam()
    test_stop_flag_same_folder_is_noop()
    test_stop_flag_without_process_check_capability_fails_closed()
    print("ALL TRANSITION GUARD TESTS PASSED")


if __name__ == "__main__":
    main()
