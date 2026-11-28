"""Golden-master parity suite + legacy offline script wrappers.

1. Runs all deterministic parity scenarios against the NEW codebase (in an isolated
   subprocess with network blocked and Slack disabled) and compares every scenario's
   canonical JSON byte-for-byte against the committed golden oracle under tests\\golden\\.
2. When PM_BASELINE_ROOT is set in the environment, also runs a live direct differential
   comparison against that baseline checkout.
3. Wraps the unchanged legacy test scripts (tests\\test_offline.py and tests\\test_rain.py)
   so `pytest` verifies everything in one command.
"""
from __future__ import annotations

import difflib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIR = PROJECT_ROOT / "tests" / "golden"
DEV_DB = PROJECT_ROOT / "tests" / "fixtures" / "dev_paper.db"

sys.path.insert(0, str(PROJECT_ROOT))
from tools.gen_golden import run_scenarios_subprocess  # noqa: E402


def _load_manifest() -> dict:
    manifest_path = GOLDEN_DIR / "manifest.json"
    if not manifest_path.exists():
        return {"scenarios": {}}
    return json.loads(manifest_path.read_text(encoding="utf-8"))


_MANIFEST = _load_manifest()
_SCENARIO_NAMES = sorted(_MANIFEST.get("scenarios", {}).keys())


@pytest.fixture(scope="module")
def new_outputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out_dir = tmp_path_factory.mktemp("new_parity")
    proc = run_scenarios_subprocess(PROJECT_ROOT, out_dir, dev_db=DEV_DB)
    assert proc.returncode == 0, f"NEW scenario runner failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return out_dir


@pytest.fixture(scope="module")
def baseline_outputs(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    base = os.environ.get("PM_BASELINE_ROOT", "").strip()
    if not base:
        return None
    base_path = Path(base).resolve()
    assert base_path.exists(), f"PM_BASELINE_ROOT does not exist: {base_path}"
    out_dir = tmp_path_factory.mktemp("baseline_parity")
    proc = run_scenarios_subprocess(base_path, out_dir, dev_db=DEV_DB)
    assert proc.returncode == 0, f"BASELINE scenario runner failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return out_dir


def _assert_json_equal(expected_path: Path, actual_path: Path, label: str) -> None:
    exp_text = expected_path.read_text(encoding="utf-8")
    act_text = actual_path.read_text(encoding="utf-8")
    if exp_text != act_text:
        diff = "".join(
            difflib.unified_diff(
                exp_text.splitlines(keepends=True),
                act_text.splitlines(keepends=True),
                fromfile=f"expected/{expected_path.name}",
                tofile=f"actual/{actual_path.name}",
                n=3,
            )
        )
        pytest.fail(f"Parity diff in {label}:\n{diff[:8000]}")
    # Sanity-parse both to confirm valid canonical JSON.
    assert json.loads(exp_text) == json.loads(act_text)


def test_golden_manifest_present() -> None:
    assert _SCENARIO_NAMES, f"No golden scenarios found in {GOLDEN_DIR}"


@pytest.mark.parametrize("scenario_name", _SCENARIO_NAMES)
def test_parity_vs_golden(scenario_name: str, new_outputs: Path) -> None:
    golden_file = GOLDEN_DIR / f"{scenario_name}.json"
    actual_file = new_outputs / f"{scenario_name}.json"
    assert golden_file.exists(), f"Missing golden file: {golden_file}"
    assert actual_file.exists(), f"Missing actual output: {actual_file}"
    _assert_json_equal(golden_file, actual_file, f"{scenario_name} (new vs golden)")


@pytest.mark.parametrize("scenario_name", _SCENARIO_NAMES)
def test_parity_vs_live_baseline(scenario_name: str, new_outputs: Path, baseline_outputs: Path | None) -> None:
    if baseline_outputs is None:
        pytest.skip("Set PM_BASELINE_ROOT to run direct differential parity against a baseline checkout")
    base_file = baseline_outputs / f"{scenario_name}.json"
    actual_file = new_outputs / f"{scenario_name}.json"
    _assert_json_equal(base_file, actual_file, f"{scenario_name} (new vs PM_BASELINE_ROOT)")


@pytest.mark.parametrize(
    ("script_name", "expected_marker"),
    [
        ("test_offline.py", "ALL OFFLINE TESTS PASSED"),
        ("test_rain.py", "ALL RAIN TESTS PASSED"),
    ],
)
def test_legacy_script(script_name: str, expected_marker: str) -> None:
    env = os.environ.copy()
    for var in ("SLACK_WEBHOOK_URL", "POLYMARKET_US_KEY_ID", "POLYMARKET_US_SECRET_KEY", "LIVE_TRADING"):
        env.pop(var, None)
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "tests" / script_name)],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"{script_name} exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    assert expected_marker in proc.stdout, f"Expected {expected_marker!r} in stdout:\n{proc.stdout}"
