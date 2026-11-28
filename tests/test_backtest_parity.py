"""Run C backtest parity pytest suite.

Skipped cleanly when the gitignored local archive ``data/backtest_inputs`` is absent.
All runs use a temporary ``subst`` drive that is always unmapped in ``finally``, never
overwrite reference files under ``results/``, never post to Slack, and never touch the
live bot folder.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools import backtest_parity as bp  # noqa: E402

pytestmark = pytest.mark.skipif(
    not bp.inputs_available(),
    reason="Backtest inputs not present under data/backtest_inputs/workspace/pm-vol",
)


def baseline_commit_available(commit: str | None = None) -> bool:
    """Return True when ``commit`` exists in local git history (``git cat-file -e``)."""
    rev = bp.BASELINE_COMMIT if commit is None else commit
    proc = subprocess.run(
        ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _require_baseline_commit(commit: str | None = None) -> None:
    rev = bp.BASELINE_COMMIT if commit is None else commit
    if not baseline_commit_available(rev):
        pytest.skip(f"Baseline commit {rev} is not available in local git history")


@pytest.fixture(scope="module")
def primary_new() -> dict:
    return bp.run_livegates("new", "primary")


@pytest.fixture(scope="module")
def primary_orig() -> dict:
    _require_baseline_commit()
    return bp.run_livegates("orig", "primary")


@pytest.fixture(scope="module")
def repro_new() -> dict:
    return bp.run_livegates("new", "repro")


@pytest.fixture(scope="module")
def repro_orig() -> dict:
    _require_baseline_commit()
    return bp.run_livegates("orig", "repro")


@pytest.fixture(scope="module")
def w1_new() -> dict:
    return bp.run_w1_decisions("new")


@pytest.fixture(scope="module")
def w1_orig() -> dict:
    _require_baseline_commit()
    return bp.run_w1_decisions("orig")


@pytest.fixture(scope="module")
def gate_new() -> dict:
    return bp.run_gate_crosscheck("new")


@pytest.fixture(scope="module")
def gate_orig() -> dict:
    _require_baseline_commit()
    return bp.run_gate_crosscheck("orig")


def _assert_livegates_files_match(res: dict) -> None:
    assert res["returncode"] == 0, f"livegates failed:\nSTDOUT:\n{res['stdout']}\nSTDERR:\n{res['stderr']}"
    for suffix in bp.LIVEGATES_OUTPUT_SUFFIXES:
        fcmp = res["files"][suffix]
        assert fcmp["ok"], (
            f"Mismatch in {res['mode']} ({res['code_kind']}) {suffix}: "
            f"{fcmp.get('error') or fcmp.get('diff_preview')}"
        )


def test_livegates_primary_new_matches_reference(primary_new: dict) -> None:
    _assert_livegates_files_match(primary_new)
    hl = primary_new["headline"]
    assert hl["fills_total"] == 176
    assert hl["fills_by_sleeve"] == {
        "temp_high_nyc": 72,
        "temp_high_sf": 74,
        "rain_kphl": 10,
        "rain_klax": 11,
        "rain_ksfo": 8,
        "rain_knyc": 1,
    }
    assert hl["tv_in_sample"] == "177.35"
    assert hl["ending_equity"] == "113.67"
    assert hl["total_withdrawn"] == "63.68"
    assert hl["worst_stress_tv"] == "94.84"
    assert hl["max_dd_any"] == "0.2793"
    assert hl["rain_fills"] == 30
    assert hl["rain_wins"] == 30
    assert hl["rain_pnl_in_sample"] == "16.6"


def test_livegates_primary_orig_matches_reference(primary_orig: dict, primary_new: dict) -> None:
    _assert_livegates_files_match(primary_orig)
    assert primary_new["headline"] == primary_orig["headline"]
    assert primary_new["sleeves"] == primary_orig["sleeves"]


def test_livegates_repro_new_and_orig_match_reference(repro_new: dict, repro_orig: dict) -> None:
    _assert_livegates_files_match(repro_new)
    _assert_livegates_files_match(repro_orig)
    assert repro_new["headline"]["tv_in_sample"] == "177.78"
    assert repro_new["headline"]["fills_total"] == 177
    assert repro_new["headline"]["rain_fills"] == 31
    assert repro_new["headline"]["rain_pnl_in_sample"] == "17.03"
    assert repro_new["headline"] == repro_orig["headline"]


def test_w1_decisions_new_and_orig_match_reference(w1_new: dict, w1_orig: dict) -> None:
    for res in (w1_new, w1_orig):
        assert res["returncode"] == 0, f"w1_us ({res['code_kind']}) failed:\n{res['stderr']}"
        assert res["meta"]["n"] == 146
        assert res["meta"]["nyc"] == 72
        assert res["meta"]["sfo"] == 74
        assert res["meta"]["losses"] == 0
        assert res["file"]["ok"], (
            f"w1_deployed_weather_trades.csv diff ({res['code_kind']}):\n"
            f"{res['file'].get('error') or res['file'].get('diff_preview')}"
        )


def test_gate_crosscheck_new_and_orig_identical(gate_new: dict, gate_orig: dict) -> None:
    assert gate_new["returncode"] == 0, f"gate_new failed:\n{gate_new['stderr']}"
    assert gate_orig["returncode"] == 0, f"gate_orig failed:\n{gate_orig['stderr']}"
    assert gate_new["ok"], f"gate_new check failed: {gate_new['summary']}"
    assert gate_orig["ok"], f"gate_orig check failed: {gate_orig['summary']}"
    assert gate_new["data"] == gate_orig["data"], "NEW and ORIGINAL (be115c9) gate cross-check outputs differ"

    s = gate_new["summary"]
    assert s["rain_total"] == 30
    assert s["rain_direct_signal"] == 29
    assert len(s["rain_non_signal"]) == 1
    gap = s["rain_non_signal"][0]
    assert gap["slug"] == "raincli-rain-daily-2026-11-04-kphl"
    assert gap["nbm_archive_gap"] is True
    assert gap["status"] == "wait"
    assert gap["status_if_nbm_gap_passed"] == "signal"
    assert s["rain_legacy_rainc_count"] == 5

    assert s["w1_total"] == 146
    assert s["w1_exact_csv_match_bt_theta"] == 146
    assert s["w1_same_slug_p_live_theta"] == 146


def test_no_subst_drive_left_mapped(primary_new: dict, repro_new: dict, w1_new: dict) -> None:
    # Ensure our subst drives were cleaned up after all subst-backed fixtures ran.
    proc = subprocess.run(["subst"], capture_output=True, text=True, check=True)
    inputs_resolved = str(bp.BACKTEST_INPUTS_DIR.resolve()).lower()
    assert inputs_resolved not in proc.stdout.lower(), f"Subst drive still mapped:\n{proc.stdout}"
