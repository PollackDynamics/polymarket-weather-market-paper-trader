# Testing Guide

All test suites run **offline** and are **self-contained** on a fresh clone (no network calls, no Slack posts, no local `data/paper.db` required). Always unset `SLACK_WEBHOOK_URL` before running tests.

## Running the Test Suite

PowerShell:
```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe -m pytest -q
```

Bash (macOS / Linux):
```bash
SLACK_WEBHOOK_URL= .venv/bin/python -m pytest -q
```

Standalone scripts (also wrapped by `pytest`):

PowerShell:
```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe tests\test_offline.py
.\.venv\Scripts\python.exe tests\test_rain.py
.\.venv\Scripts\python.exe tests\test_transition_guard.py
```

Bash:
```bash
SLACK_WEBHOOK_URL= .venv/bin/python tests/test_offline.py
SLACK_WEBHOOK_URL= .venv/bin/python tests/test_rain.py
SLACK_WEBHOOK_URL= .venv/bin/python tests/test_transition_guard.py
```

## What Each Test File Covers

- `tests/test_offline.py`: Core unit/integration checks (fees, sizing, W1 No selection, halts, withdrawals, compliance guards).
- `tests/test_rain.py`: Rain series 582 checks (`in_day_track`, `r1_trigger`, `wet_any`, R1/R2 gates, Miami/`rainc-` exclusion).
- `tests/test_transition_guard.py`: Startup and mid-run tests for `paper/transition_guard.py` (uses temp directories and mocked process listers).
- `tests/test_fixes.py`: Focused regression tests for all 12 documented quirk fixes (`docs/FIXES.md`), including mocked Windows watchdog tests (`powershell`, `schtasks`, `taskkill`) and `InstanceLock` release after hard kill.
- `tests/test_cash_flows.py`: Offline unit, guard, concurrency (`DB.state_txn()`), report, heartbeat, CLI (`--deposit`, `--withdraw`, `--withdraw-to`, `--status`), and missing-baseline-commit skip tests for external cash flows.
- `tests/test_parity.py`: Golden-master parity suite (16 deterministic scenarios) plus wrappers for `test_offline.py` and `test_rain.py`.
- `tests/test_backtest_parity.py`: Optional backtest parity harness (automatically skipped when external backtest inputs are absent).

---

## Golden-Master Parity Suite (`tests/golden/`, `tests/parity/`, `tools/gen_golden.py`)

### How It Works

- `tests/parity/scenarios.py` runs 16 deterministic scenarios inside an isolated subprocess (`PYTHONPATH=<code_root>`, temporary working/data/report/log directories, frozen clock, mocked `paper.slack.post`, and hard network blocks raising on any `requests` or `urllib.request.urlopen` call).
- `tests/golden/*.json` (indexed by `tests/golden/manifest.json`) holds the canonical expected JSON output for each scenario (sorted keys, `pid` normalized to `<PID>`, temp directory normalized to `<TMP>`).
- `tests/test_parity.py` executes `tests/parity/scenarios.py` against the current checkout and asserts byte-for-byte JSON equality with `tests/golden/*.json`.
- If `PM_BASELINE_ROOT` is set in the environment pointing to a baseline checkout, `tests/test_parity.py` also runs direct differential comparisons (`test_parity_vs_live_baseline`); otherwise those 16 live-baseline differential tests are **skipped**.
- Do **not** regenerate `tests/golden/` files using `tools/gen_golden.py` to silence a failing test unless a human has reviewed and approved the underlying behavior change.

### Scenario Categories (16 Scenarios)

| Category | Count | Coverage |
|---|---:|---|
| **(a) Entry decisions, sizing, and DB-seeded replays** | 6 | `a01` W1 price-band edges / `p(Yes)` threshold / model fallback / highest-EV; `a02` entry windows / obs lag & staleness / WS `rest-confirm`; `a03` partial fills / depth walking / insufficient budget; `a04` R1 triggers & gates; `a05` R2 gates in order; `a06` DB-seeded replays (trade #2 reproduction and R1 armed replays) |
| **(b) Heartbeat contract** | 1 | `b01` normal METAR/rain/holding, post-midnight `n/a` running max + `HALTED`, `rain OFF` + `ws=off`, `heartbeat.json`, `equity_snapshots` |
| **(c) Slack messages, alerts, watchdog, and reports** | 4 | `c01` fresh start & restart-after-gap; `c02` BUY/WIN/LOSS/halt/withdrawal texts; `c03` error-burst, WS failing, 48 h unsettled, watchdog; `c04` daily/weekly scheduling, dedupe, `.md` & `.csv` reports |
| **(d) Fees, settlement, halts, withdrawals, and caps** | 4 | `d01` rebate sunset (`2026-12-31` vs `2027-01-01`), `feeCoefficient` vs `0.095` fallback, banker's rounding; `d02` official settlement `0.999` edge, provisional CLI, detection-date halts; `d03` month-end withdrawals, HWM ratchet, capped & no-profit cases; `d04` 55% open-risk cap & 10% cash floor |
| **(e) Config validation and safety guards** | 1 | `e01` config validation negatives, layer-2 `Engine.allowed`, `RestClient` host & `FORBIDDEN_PATH_PARTS`, `live_stub.py` |

Note on `tests/fixtures/dev_paper.db`: tests are self-contained on a fresh clone and use the committed SQLite fixture `tests/fixtures/dev_paper.db` rather than a local `data/paper.db`. This fixture must never be modified by tests: every test that uses it copies it to a temporary file first (`tools/gen_golden.py::run_scenarios_subprocess` copies it into a temp working directory before invoking `tests/parity/scenarios.py`, which also copies it per scenario in `World.open_db(..., seed_from_dev=True)`, and `tests/test_fixes.py::test_quirk8_forbidden_crypto_keywords_and_dev_db_markets` copies it into `tmp_path` before opening it with `?mode=ro`), so neither the fixture nor `tests/fixtures/` (`-wal`/`-shm` sidecars) is ever written to.

### Expected Skips on a Fresh Clone (22 Optional Tests)

Two optional test groups skip cleanly when their external inputs are absent:

1. **16 differential `PM_BASELINE_ROOT` tests** (`tests/test_parity.py::test_parity_vs_live_baseline`, parametrized over the 16 scenarios in `tests/golden/manifest.json`): skipped unless the `PM_BASELINE_ROOT` environment variable is set to a non-empty path pointing to an existing baseline checkout.
2. **6 backtest parity tests** (`tests/test_backtest_parity.py`, gated by module-level `pytest.mark.skipif(not bp.inputs_available(), ...)`): skipped unless `tools/backtest_parity.py::inputs_available()` returns `True`, which requires all four files under `data/backtest_inputs/workspace/pm-vol/`: `livegates_backtest.py`, `data/rainwind/obs.pkl`, `data/premid/state.pkl`, and `results/livegates_summary.csv`.

### Regenerating Golden Files (Reviewed Behavior Changes Only)

```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe tools\gen_golden.py --code-root "." --out tests\golden
```

---

## Optional Backtest Parity Harness (`tools/backtest_parity.py`, `tests/test_backtest_parity.py`)

### Why Backtest Parity Tests Skip by Default

The backtest parity suite validates the live strategy code against historical market/weather archives and reference backtest scripts. Those large archive files (~500+ MB of pickles and historical outputs) are **not included in this repository** and are gitignored under `data/backtest_inputs/`.

When any of the four required files under `data/backtest_inputs/workspace/pm-vol/` (`livegates_backtest.py`, `data/rainwind/obs.pkl`, `data/premid/state.pkl`, `results/livegates_summary.csv`) is absent:
- `pytest` automatically skips all 6 tests in `tests/test_backtest_parity.py` via `pytest.mark.skipif(not bp.inputs_available(), ...)`.
- **What skipping means:** Skipping the 6 backtest parity tests (and the 16 `PM_BASELINE_ROOT` live-baseline differential tests) is completely normal on a fresh clone. It does not indicate a test failure; all offline unit, fix, transition-guard, and golden-master tests still run.

### Running Backtest Parity When Inputs Are Present

Install `requirements-dev.txt` (`pytest`, `pandas==3.0.6`, `numpy==2.5.5`, `matplotlib==3.11.2`), place the external archive under `data/backtest_inputs/workspace/pm-vol/`, and run:

```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe tools\backtest_parity.py
# Or via pytest:
.\.venv\Scripts\python.exe -m pytest tests\test_backtest_parity.py -v
```

### What the Backtest Harness Checks

On Windows, `tools/backtest_parity.py` maps `data/backtest_inputs` to a temporary free drive letter (`Q..Z`) via `subst` so unmodified reference scripts using POSIX-rooted paths (`/workspace/pm-vol`, `/workspace/pmbot-rebuild/new`, `/tmp`) resolve cleanly, and always removes temp directories and unmaps `subst <L>: /D` in `finally`.

1. **`livegates_backtest.py primary`** (7 output files: `summary.csv`, `trades.csv`, `sleeves.csv`, `blocked_entries.json`, `canvas_curves.json`, `equity_points.csv`, `equity_weekly_with_stress.csv`): verifies exact content parity (after line-ending normalization) against reference outputs for both current code and baseline `be115c9`. Reference headline: 176 fills / 176 wins (`temp_high_sf` 74, `temp_high_nyc` 72, `rain_klax` 11, `rain_ksfo` 8, `rain_kphl` 10, `rain_knyc` 1), in-sample total value `$177.35` (`$113.67` equity + `$63.68` withdrawn), worst stress `$94.84`, max drawdown `27.9%`, rain `30/30` (`+$16.60`).
2. **`livegates_backtest.py repro`** (LAMP-only R2 baseline): verifies all 7 files match reference (`$177.78`, 177 fills, rain `31/31`, `+$17.03`).
3. **W1 decisions (`w1_deployed_backtest.w1_us`)**: verifies all 146 rows (72 NYC / 74 SFO, 0 losses) match `results/w1_deployed_weather_trades.csv`.
4. **Live-engine gate cross-check**: replays all 176 historical fills directly through `Engine.evaluate_event` (`evaluate_w1` / `evaluate_rain`) and confirms current code matches baseline `be115c9`:
   - W1: 146/146 `signal` at both fallback `theta=0.095` and live `fee_coefficient=0.11`.
   - Rain: 29/30 direct `signal` plus 1 `wait` on a documented IEM NBM archive gap (`2026-11-04` PHL, which becomes `signal` when the archive gap is passed); 5 legacy `rainc-` contracts in the backtest set are properly rejected by layer-2 `Engine.allowed`.
   - Documented non-replayable live gates: NWS `api.weather.gov` hourly PoP (`<= 5%`, updated `<= 6 h` ago; no historical archive) and LAMP run age (`<= 2 h`; archive is 6-hourly prior to 2026-11-19).
5. **Cleanup assertion:** `test_no_subst_drive_left_mapped` verifies no temporary `subst` drive remains mapped.
