# Coding Agent Instructions (`AGENTS.md`)

This repository is a **paper-only (simulated) trading bot** for Polymarket US weather markets. Read this file before making changes.

## Hard Rules

1. **Paper trading only.** Never add order placement, order modification, order cancellation, or any authenticated write endpoints or live-trading code.
   - `[general].live_trading` in `config.toml` must stay `false` and `[general].mode` must stay `"paper"`.
   - `paper/rest.py` must stay GET-only and preserve `ALLOWED_HOSTS` and `FORBIDDEN_PATH_PARTS`.
   - `paper/live_stub.py` must keep raising on every method.
2. **Never expose secrets.** Never read aloud, print, log, copy, or commit `.env`, API keys, or Slack webhook URLs. Never include secrets in commits, test fixtures, or documentation.
3. **Never post to Slack or hit the network in tests.** Always unset `SLACK_WEBHOOK_URL` before running tests. All tests must remain completely offline.
4. **Keep golden-master and parity tests passing.** Do not regenerate files under `tests/golden/` just to make a failing test pass without a human reviewing and approving the behavior change.
5. **Do not widen market scope.** Scope is strictly limited to the configured weather series:
   - SF daily high temperature (`KSFO`, series 43)
   - NYC daily high temperature (`KNYC`, series 35)
   - Rain (`raincli-` contracts only, series 582) for `KLAX`, `KSFO`, `KPHL`, `KNYC`, and `KMDW` (no Miami `KMIA`, no legacy `rainc-`)
   - Keep the hard-coded allow-list in `paper/config.py` (`ALLOWED_SERIES`, `ALLOWED_KINDS`, `RAIN_STATIONS`) and the layer-2 keyword guard (`FORBIDDEN`) in `paper/discovery.py` intact.
6. **Keep changes minimal and explicit.** Explain any behavior, schema, log-format, or Slack-format change clearly.
7. **Do not touch live runtime files.** Do not modify files in `data/` or `logs/` by hand while the bot is running.
8. **Cash flows and atomic state updates.** All external cash flows (deposits and manual withdrawals) must go through the `paper/accounting.py` helpers (`deposit`, `withdraw_manual`, `withdraw_to`); never edit `cash` in `state` by hand. Any read-modify-write of book state keys must run inside `DB.state_txn()`.

---

## Project Map

### Top-Level Files
- `run_paper.py`: CLI entry point (`--minutes`, `--discover [--any-time]`, `--status`, `--report daily|weekly [--post]`, `--deposit AMOUNT`, `--withdraw AMOUNT`, `--withdraw-to BALANCE` with shared `--note TEXT`, `--book ID`, `--yes`) and supervisor loop.
- `check_heartbeat.py`: Windows Task Scheduler 15-min watchdog (checks heartbeat staleness, detects hung processes of this project folder via PowerShell CIM, restarts via `schtasks`/`taskkill`).
- `config.toml`: Configuration for book, sleeves, strategy rails, API/weather endpoints, fees, optional `[transition]` guard, month-end withdrawals, and reporting.
- `.env.example`: Placeholder template for `POLYMARKET_US_KEY_ID`, `POLYMARKET_US_SECRET_KEY`, and optional `SLACK_WEBHOOK_URL`.
- `requirements-paper.txt` / `requirements-dev.txt`: Runtime and dev/test dependency lists.

### `paper/` Package
- `paper/engine.py`: Thin `Engine` orchestrator and main loop (`step`, `run`); re-exports key helpers/constants.
- `paper/accounting.py`: Book initialization, cash/equity/total value/contributed capital/cash-flow summary calculations, banker's-cent rounding, side labels, atomic `deposit()`, `withdraw_manual()`, `withdraw_to()`, `max_withdrawable()`, `cash_flow_summary()`, and month-end HWM withdrawals.
- `paper/discovery.py`: Layer-2 compliance guard (`allowed`, `FORBIDDEN`), event/market discovery, entry window bounds, order-book lookup and REST confirmation.
- `paper/evaluation.py`: W1 daily-high and rain R1/R2 entry evaluation, `signals` and `rain_gates` logging.
- `paper/execution.py`: Position sizing, 10% cash floor, 55% open-risk cap, order-book depth walking, trade persistence, and BUY Slack formatting.
- `paper/settlement.py`: Official Polymarket settlement polling, post-close provisional CLI loss/win checks, and same-day loss halts.
- `paper/telemetry.py`: 60 s `heartbeat.json` (with optional top-level `cash_flows` dict when a book has recorded flows) and log line, 300 s `equity_snapshots`, error-burst / websocket / 48 h unsettled alerts, and daily/weekly report scheduling.
- `paper/transition_guard.py`: Optional Windows cutover guard refusing startup (exit 3) or skipping new entries while another bot folder is alive (off by default: `old_bot_guard = false`, `old_bot_dir = ""`).
- `paper/config.py`: TOML and `.env` loader, `Sleeve`/`BookCfg`/`Config` dataclasses, and layer-1 compliance validation (`ALLOWED_SERIES`, `ALLOWED_KINDS`, `RAIN_STATIONS`).
- `paper/db.py`: SQLite WAL persistence (`schema_version = 3`, including `cash_flows` table and `DB.state_txn()` `BEGIN IMMEDIATE` context manager with `get`/`set`/`execute`/`query`).
- `paper/pricing.py`: Order-book normalization, `walk()`, banker's rounding, `effective_rebate()`, and `taker_fee()`.
- `paper/w1.py` & `paper/w1_model.json`: Calibrated W1 temperature-error distribution model and METAR running-max fetcher (`aviationweather.gov` + IEM ASOS fallback).
- `paper/weather.py`: Temperature bin parser (`parse_bin`, `bin_contains`, `bin_text`) and official NWS CLI high fetcher.
- `paper/rain.py`: Rain METAR precipitation tracker (`in_day_track`, `r1_trigger`, `wet_any`), IEM MOS (`LAV` LAMP / `NBS` NBM), NWS hourly PoP, and rain CLI fetcher.
- `paper/rest.py`: GET-only Polymarket US gateway REST client (`ALLOWED_HOSTS`, `FORBIDDEN_PATH_PARTS`, rate limiting, retries).
- `paper/ws.py`: Background authenticated read-only markets websocket (`MarketStream`).
- `paper/reports.py`: Daily/weekly Slack summary formatting (return on contributed capital, cash-flow summaries and weekly markdown Cash flows table when `n_flows > 0`) and `reports/weekly_*.md` / `reports/trades_*.csv` generation.
- `paper/slack.py`: Slack Incoming Webhook poster (logs locally when unconfigured or in dry-run mode).
- `paper/util.py`: Rotating log setup with `RedactFilter`, America/New_York (`ET`) time helpers, and `InstanceLock` (`msvcrt` on Windows, `fcntl` on POSIX).
- `paper/live_stub.py`: Deliberately unimplemented live-broker stub (always raises).

### Other Directories
- `scripts/`: Optional Windows PowerShell Task Scheduler helpers (`install_task.ps1`, `uninstall_task.ps1`, `start_bot.ps1`, `stop_bot.ps1`, `status.ps1`, `set_rain.ps1`).
- `tools/`:
 - `tools/gen_golden.py`: Generates canonical golden JSON files from a checkout (human-reviewed changes only).
 - `tools/backtest_parity.py`: Optional backtest parity harness (requires external gitignored `data/backtest_inputs/`).
 - `tools/ws_diag.py`: Read-only diagnostic comparing websocket market data to REST book.
 - `tools/inspect_paper_once.py`: Read-only state and DB inspection script.
- `tests/`:
 - `tests/test_offline.py`, `tests/test_rain.py`: Core offline unit/integration checks.
 - `tests/test_transition_guard.py`: Unit tests for `paper/transition_guard.py`.
 - `tests/test_fixes.py`: Focused regression tests for documented quirk fixes.
 - `tests/test_cash_flows.py`: Offline unit, guard, concurrency, report, heartbeat, and CLI tests for external cash flows (`cash_flows`) and `DB.state_txn()`.
  - `tests/test_parity.py`, `tests/parity/scenarios.py`, `tests/golden/`: Deterministic 16-scenario golden-master parity suite.
  - `tests/fixtures/dev_paper.db`: Committed SQLite fixture used by DB-seeded parity and fix tests (never modified by tests).
  - `tests/test_backtest_parity.py`: Optional backtest parity pytest wrapper (auto-skips when `data/backtest_inputs/` is absent).
- `docs/`:
  - `docs/DESIGN.md`: Full behavior specification (code comments citing `HANDOFF section N` refer here).
  - `docs/ARCHITECTURE.md`: Module map, symbol map, logger contracts, and main-loop order.
  - `docs/BEHAVIOR_NOTES.md`: Catalog of original baseline quirks.
  - `docs/FIXES.md`: Log of the 12 quirk fixes and any user-/monitor-visible format changes.
  - `docs/TESTING.md`: Guide to running the offline, golden-master parity, and optional backtest parity suites.

---

## Setup

Create a virtual environment (Python >= 3.11), install dependencies, and copy `.env.example` to `.env` without ever printing `.env`:

PowerShell:
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-paper.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Bash:
```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-paper.txt
.venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env
```

---

## Running Tests

Always unset `SLACK_WEBHOOK_URL` first:

PowerShell:
```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe -m pytest
```

Bash:
```bash
SLACK_WEBHOOK_URL= .venv/bin/python -m pytest
```

Expected behavior:
- Tests are self-contained on a fresh clone and use the committed fixture `tests/fixtures/dev_paper.db` (never a local `data/paper.db`). Tests must never modify `tests/fixtures/dev_paper.db` (every test that uses it copies it to a temporary file first).
- All offline unit tests, fix tests, transition-guard tests, and golden-master parity tests (`tests/golden/`) must pass.
- The 16 direct live-baseline differential tests in `tests/test_parity.py` skip unless `PM_BASELINE_ROOT` is set.
- The 6 backtest parity tests in `tests/test_backtest_parity.py` skip cleanly when `data/backtest_inputs/` is absent.
- See `docs/TESTING.md` for details on the fixture, skip conditions, golden-master parity, and optional backtest parity.
