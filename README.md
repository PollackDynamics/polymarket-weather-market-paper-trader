# Polymarket US Paper Weather Trading Bot (PAPER ONLY)

A **paper-only** (simulated) trading bot for Polymarket US weather markets, implementing strategy v3:

- **Daily high temperature markets (rule W1, No only):** San Francisco (`KSFO`, series 43) and New York City (`KNYC`, series 35).
- **Daily rain markets (series 582, `raincli-` contracts only):** Los Angeles (`KLAX`), San Francisco (`KSFO`), Philadelphia (`KPHL`), New York City (`KNYC`), and Chicago Midway (`KMDW`). Miami (`KMIA`) and legacy `rainc-` contracts are never traded.

The bot reads **Polymarket US** market data only (`https://gateway.polymarket.us` public REST and `wss://api.polymarket.us/v1/ws/markets` authenticated read-only market websocket). It **never** places real orders:

- `paper/rest.py` is GET-only, enforces a strict host allow-list, and raises `PermissionError` on any order, RFQ, combo, portfolio, or account path.
- `paper/live_stub.py` always raises and contains no order-execution code.
- `paper/config.py` enforces `[general].mode = "paper"`, `[general].live_trading = false`, and a hard-coded series/station allow-list (`ALLOWED_SERIES = {35, 43, 582}`, `RAIN_STATIONS`).
- `paper/discovery.py` applies a keyword guard (`FORBIDDEN`) refusing any non-weather or disallowed market.

Weather inputs come from public, read-only government and university weather feeds: live METAR observations from `aviationweather.gov` (Iowa Environmental Mesonet ASOS fallback), official NWS Daily Climate Reports (CLI) from IEM (`api.weather.gov` fallback), LAMP/NBM MOS runs from IEM, and NWS hourly forecasts from `api.weather.gov`.

> **Disclaimer:** Paper trading only. All fills, fees, equity curves, and reports are simulated against displayed order-book depth. Nothing in this repository is financial advice, and simulated or backtested results do not guarantee future performance.

---

## Requirements

- Python **3.11 or newer** (`tomllib` and `zoneinfo` from the standard library)
- `pip`

## Quick Start

1. Clone the repository and enter the folder (quote the path if `<project folder>` contains spaces):

   PowerShell:
   ```powershell
   git clone <repo-url> "<project folder>"
   cd "<project folder>"
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements-paper.txt
   # Optional: install test and development dependencies
   .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
   Copy-Item .env.example .env
   ```

   Bash (macOS / Linux):
   ```bash
   git clone <repo-url> "<project folder>"
   cd "<project folder>"
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements-paper.txt
   # Optional: install test and development dependencies
   .venv/bin/python -m pip install -r requirements-dev.txt
   cp .env.example .env
   ```

2. Edit `.env` (gitignored; never print or commit it). The bot reads only these three variables:

   - `POLYMARKET_US_KEY_ID` and `POLYMARKET_US_SECRET_KEY`: create API credentials at [polymarket.us/developer](https://polymarket.us/developer). They are used **only** to authenticate the read-only market-data websocket (`wss://api.polymarket.us/v1/ws/markets`). If left blank, the websocket is disabled and the bot falls back to public REST polling.
   - `SLACK_WEBHOOK_URL`: optional Slack Incoming Webhook URL for trade alerts and daily/weekly summaries. Leave blank to log messages locally only.

   Official Polymarket US documentation: [docs.polymarket.us](https://docs.polymarket.us).

---

## How to Run

### Entry point options (`run_paper.py`)

| Command | Description |
|---|---|
| `python run_paper.py --discover` | Dry run using a throwaway DB (records nothing, no websocket). Lists open markets per sleeve, entry windows (ET), live METAR / W1 probabilities, rain gate states, prices, and trade verdicts. |
| `python run_paper.py --discover --any-time` | Same dry run, but evaluates all listed events even outside their entry windows. |
| `python run_paper.py --minutes 5` | Foreground run for `N` minutes with console logging (and file logging). |
| `python run_paper.py` | Foreground continuous run until `Ctrl+C` or `data/STOP` is created. |
| `pythonw run_paper.py` | Hidden background run on Windows (used by Task Scheduler). |
| `python run_paper.py --status` | Prints latest heartbeat age/state, STOP flag status, book equity/cash/withdrawn/halt state, open positions, and the last 6 settled trades. |
| `python run_paper.py --report daily` | Prints the daily summary without posting to Slack. Add `--post` to send to Slack. |
| `python run_paper.py --report weekly` | Prints the weekly summary and writes `reports/weekly_YYYY-MM-DD.md` and `reports/trades_YYYY-MM-DD.csv`. Add `--post` to send to Slack. |
| `python run_paper.py --deposit 500 --note "top up"` | Records a cash deposit for the paper book (optional `--book ID`, `--note TEXT`, `--yes` to skip confirmation). |
| `python run_paper.py --withdraw 100 --note "harvest"` | Records a manual cash withdrawal (profit first, then capital; optional `--book ID`, `--note TEXT`, `--yes`). |
| `python run_paper.py --withdraw-to 50 --note "reset"` | Withdraws enough cash to reduce book equity to `BALANCE` USD (subject to the 10% cash floor guard). |

### Depositing and withdrawing

To add or remove simulated capital on an existing paper book without distorting P&L or drawdown, use `--deposit`, `--withdraw`, or `--withdraw-to` (mutually exclusive). All three work while the bot is running; no restart is needed, and the bot picks up the updated cash on its next loop tick.

PowerShell:
```powershell
.\.venv\Scripts\python.exe run_paper.py --deposit 500 --note "top up"
.\.venv\Scripts\python.exe run_paper.py --withdraw 100 --note "harvest"
.\.venv\Scripts\python.exe run_paper.py --withdraw-to 50 --note "reset" --yes
```

Bash (macOS / Linux):
```bash
.venv/bin/python run_paper.py --deposit 500 --note "top up"
.venv/bin/python run_paper.py --withdraw 100 --note "harvest"
.venv/bin/python run_paper.py --withdraw-to 50 --note "reset" --yes
```

Or with `python` directly (add `--book ID` if multiple books are configured, `--note TEXT` for a ledger note, or `--yes` to skip the interactive confirmation prompt):
```text
python run_paper.py --deposit 500 --note "top up"
python run_paper.py --withdraw 100 --note "harvest"
python run_paper.py --withdraw-to 50 --note "reset" --yes
```

How external cash flows work (each recorded atomically in `cash_flows` inside a single SQLite `BEGIN IMMEDIATE` transaction):

- **Deposits (`--deposit AMOUNT`):** adds the rounded amount to `cash`, `contributed` (contributed capital), the withdrawal high-water mark (`hwm`), and `peak_total`, so a deposit is never counted as trading profit, never skimmed by the month-end split, and never masks a dollar drawdown. Position stakes scale up automatically because sizing is a percentage of equity (`cash + open cost`).
- **Manual withdrawals (`--withdraw AMOUNT` and `--withdraw-to BALANCE`) - profit part vs capital part:** unharvested profit is `H = max(0, equity - contributed)`. A manual withdrawal of `A` takes profit first (`profit_part = min(A, H)`) and capital second (`capital_part = A - profit_part`):
  - The **profit part** reduces `cash` and adds to `withdrawn`, leaving `total_value` and `peak_total` unchanged (no P&L change, no drawdown). It also advances `hwm` by `min(profit_part, max(0, total_value - hwm))` so the next monthly automatic split does not double-skim profit already harvested by hand.
  - The **capital part** reduces `cash`, `contributed`, `hwm`, and `peak_total` (clamped at `>= 0`), dropping `total_value` by the returned capital while keeping dollar drawdown (`peak_total - total_value`) unchanged.
- **Manual harvests vs. automatic monthly 50% split:**
  - **Automatic monthly withdrawal:** runs once at ET month rollover, taking 50% of new total-value profit above `hwm` only when free cash above the 10% buffer allows, logged in `withdrawals` (and in `cash_flows` as `auto_withdrawal` when non-zero).
  - **Manual withdrawal:** any permitted amount at any time (even while halted or with open positions), split profit-first then capital, never counted as P&L or drawdown, logged in `cash_flows` as `manual_withdrawal` (no Slack post).
- **Cash floor guard:** manual withdrawals require `amount <= cash` and post-withdrawal `cash_after >= cash_buffer_pct * equity_after` (10% of remaining equity, where equity includes the cost basis of open positions). If a requested withdrawal or `--withdraw-to` target would breach the floor, the command refuses (exit code 2, nothing written) and reports the maximum withdrawable amount (and lowest reachable balance for `--withdraw-to`).
- **Return definition:** reports and `--status` compute return on contributed capital as `total_value / contributed - 1` (a simple return on current contributed capital, not a time-weighted return).

### Stopping cleanly (`data/STOP`)

Create an empty `data/STOP` file to tell a running bot to exit cleanly on its next loop check (and prevent the watchdog or scheduled tasks from restarting it). Remove `data/STOP` before starting the bot again.

### Running in the background

- **Windows:** Use `pythonw.exe` (for example `.\.venv\Scripts\pythonw.exe run_paper.py`) or register the optional Windows Task Scheduler tasks with `scripts/install_task.ps1` (see below).
- **macOS / Linux (untested):** `nohup .venv/bin/python run_paper.py >/dev/null 2>&1 &` (stop by creating `data/STOP`).

For continuous trading coverage, keep the host machine awake (disable sleep while plugged in).

---

## Data, Logs, and Reports

All runtime files live under relative folders created automatically on startup (and excluded by `.gitignore`):

- `data/paper.db` (plus `-wal` and `-shm`): SQLite WAL database (`schema_version = 3`) holding `state`, `markets`, `signals`, `trades`, `settlements`, `halts`, `equity_snapshots`, `withdrawals`, `rain_gates`, and `cash_flows`. Back up with SQLite's backup API before any manual reset.
- `data/heartbeat.json`: atomically updated every 60 s with process PID, book balances, METAR running maxes, per-city rain gate status, websocket status, and REST request count.
- `data/bot.lock`: per-folder single-instance file lock.
- `data/STOP`: presence cleanly stops the bot and suppresses restarts.
- `data/watchdog_state.json`: timestamp of the last watchdog Slack alert (2 h cooldown).
- `logs/bot.log`: rotating log file (2 MB x 5 backups) with automatic secret redaction (`RedactFilter`).
- `reports/weekly_YYYY-MM-DD.md` and `reports/trades_YYYY-MM-DD.csv`: generated by the scheduled Thursday 20:00 ET weekly report or `run_paper.py --report weekly`.

---

## Strategy and `config.toml` Overview

One paper book `W` starts at `$50.00` with at least **10% cash** kept free (`cash_buffer_pct = 0.10`) and a shared **55% open-cost cap** (`open_risk_cap_pct = 0.55`; weather positions count until `window_end`, rain positions until settled).

| Sleeve | PM US Series | Allocation | Entry Rule |
|---|---|---|---|
| SF daily high (`KSFO`) | 43 | 20% of equity | **W1, No only:** from 10:00 local standard time (LST, UTC-8) until 1 min before LST midnight close. Buy No on the highest-EV bin where model `P(Yes) <= 1%`, No ask is 90-97c, and EV after net fees > 0. |
| NYC daily high (`KNYC`) | 35 | 20% of equity | Same W1 rule; 10:00 LST (UTC-5) until 1 min before LST midnight close. |
| Rain: LA (`KLAX`), SF (`KSFO`), Philadelphia (`KPHL`) | 582 (`raincli-`) | 10% per city | **R1 Yes-lock** and **R2 dry-day No** (below). |
| Rain: NYC (`KNYC`), Chicago Midway (`KMDW`) | 582 (`raincli-`) | 10% per city | **R1 Yes-lock only** (R2 dry-day No disabled because calibrated `P(Yes) > 1%`). |

### Rain Rules (Series 582, `raincli-` only)

Contracts resolve Yes if the NWS Daily Climate Report shows `PRECIPITATION >= 0.01` in for the LST climate day; trace or missing (`M`) resolves No. Positions are held to official settlement.

- **R1 (Yes, any time in the LST day):** newest usable METAR <= 75 min old; in-day METAR precip >= 0.01 in proven to begin at or after LST midnight (`in_day_track`, excluding trace `P0000`); liquid weather code (`RA`/`DZ`) in the accumulation period; temperature >= 34F at the trigger observation; prior day's final CLI published and not missing (`M`); Yes ask 90-97c; EV > 0 with `p(fail) = 0.5%`.
- **R2 (No, `KLAX`/`KSFO`/`KPHL` only, from 12:00 LST):** newest usable METAR <= 75 min old; no precip or trace in any METAR today (`wet_any`); calibrated `r2_p_model <= 1%` (LAX 0.097%, SFO 0.105%, PHL 0.568%); configured neighbour stations have at least one observation today and none wet; LAMP (`LAV`) hourly PoP is 0% covering the rest of the day from a run <= 2 h old; NWS hourly PoP <= 5% from a forecast updated <= 6 h ago; NBM (`NBS`) 6-h PoP <= 5% from a run <= 12 h old; No ask 90-97c; EV > 0.

### Key `config.toml` Sections

- `[general]`: `mode = "paper"`, `live_trading = false` (must remain false), `start_equity`, `cash_buffer_pct`, `timezone` (`America/New_York`).
- `[strategy]`: `rain_enabled` (on/off toggle for series 582), `halt_after_loss` (same-day halt keyed by detection ET date after any official or provisional loss), `open_risk_cap_pct` (`0.55`).
- `[api]`: Polymarket US gateway/websocket URLs, `use_websocket`, rate limit (`max_requests_per_sec = 5.0`), discovery/settlement/book/tick intervals.
- `[weather]`: METAR, IEM ASOS, IEM CLI, IEM MOS, and NWS API URLs; 10-minute observation lag (`obs_lag_sec = 600`); staleness and polling intervals.
- `[fees]`: per-market `feeCoefficient` (`use_market_fee_coefficient = true`, fallback `taker_theta = 0.095`), banker's-cent rounding, 70% API taker rebate (`api_taker_rebate = 0.70`) through `rebate_until = "2026-12-31"`.
- `[transition]`: optional Windows-only cutover safety guard (`old_bot_guard = false`, `old_bot_dir = ""`, `old_heartbeat_max_age_min = 10`). When enabled with a non-empty `old_bot_dir`, refuses startup (exit code 3) or skips new entries if another checkout's bot is still alive. Off by default.
- `[withdrawals]`: at each ET month rollover, withdraws 50% (`share_of_new_profit = 0.50`) of new total-value profit above the high-water mark while respecting the 10% cash floor.
- `[reporting]`: Slack posting toggles, daily summary hour (`20:00` ET), weekly summary schedule (Thursday `20:00` ET), heartbeat (`60 s`), snapshot (`300 s`), error-burst alert thresholds, and watchdog staleness threshold (`10 min`).
- `[backtest]`: context string appended to weekly reports.
- `[[books]]` and `[[sleeves]]`: book definition, sleeve allocations, stations, LST offsets, and rule parameters.

See `docs/DESIGN.md` for the full behavioral specification and `docs/ARCHITECTURE.md` for the module layout.

---

## Running Tests

All tests run **offline** and are **self-contained** on a fresh clone (no network calls, no Slack posts, no local `data/paper.db` required). Always unset `SLACK_WEBHOOK_URL` before running tests.

DB-seeded parity and fix tests use the committed SQLite fixture `tests/fixtures/dev_paper.db`, which must never be modified by tests (every test that uses it copies it to a temporary directory first).

PowerShell:
```powershell
$env:SLACK_WEBHOOK_URL = ""
.\.venv\Scripts\python.exe -m pytest
```

Bash (macOS / Linux):
```bash
SLACK_WEBHOOK_URL= .venv/bin/python -m pytest
```

You can also run the standalone test scripts directly:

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

On a fresh clone, the 6 optional backtest parity tests (`tests/test_backtest_parity.py`) are automatically skipped when external backtest inputs under `data/backtest_inputs/` are absent, and the 16 differential `PM_BASELINE_ROOT` tests (`tests/test_parity.py`) are skipped unless `PM_BASELINE_ROOT` is set. See `docs/TESTING.md` for details on golden-master parity and backtest parity tests.

---

## Optional Windows Scheduled-Task Scripts (`scripts/`)

All PowerShell scripts under `scripts/` detect the project folder relative to their own location and require no administrator privileges (tasks run under the current Windows user). Quote paths if your project folder contains spaces.

| Script | What It Does |
|---|---|
| `scripts/install_task.ps1` | Registers two Windows Task Scheduler tasks (`PolymarketPaperBot` at logon with `pythonw.exe`, restart-on-failure, below-normal priority; `PolymarketPaperBotWatchdog` every 15 min running `check_heartbeat.py`), removes `data/STOP`, and starts the bot. |
| `scripts/status.ps1` | Shows Task Scheduler state/last run for both tasks, runs `run_paper.py --status`, and prints the last 15 lines of `logs/bot.log`. |
| `scripts/stop_bot.ps1` | Creates `data/STOP`, waits up to 40 s for the bot PID in `data/heartbeat.json` to exit (force-stopping any lingering `python*` PID), and stops the `PolymarketPaperBot` scheduled task. |
| `scripts/start_bot.ps1` | Removes `data/STOP` and starts the `PolymarketPaperBot` scheduled task. |
| `scripts/set_rain.ps1 on\|off` | Toggles `rain_enabled` in `config.toml` and restarts the bot via `stop_bot.ps1` and `start_bot.ps1` (open rain trades still settle when off). |
| `scripts/uninstall_task.ps1` | Runs `stop_bot.ps1` and unregisters both scheduled tasks while preserving `data/`, `logs/`, and `reports/`. |

Example usage in PowerShell:
```powershell
powershell -ExecutionPolicy Bypass -File "scripts\install_task.ps1"
powershell -ExecutionPolicy Bypass -File "scripts\status.ps1"
powershell -ExecutionPolicy Bypass -File "scripts\set_rain.ps1" off
powershell -ExecutionPolicy Bypass -File "scripts\stop_bot.ps1"
powershell -ExecutionPolicy Bypass -File "scripts\start_bot.ps1"
powershell -ExecutionPolicy Bypass -File "scripts\uninstall_task.ps1"
```

---

## Platform Support

- **Windows (10/11):** Primary development and runtime environment. The trading loop, instance lock (`msvcrt`), Task Scheduler scripts (`scripts/*.ps1`), watchdog (`check_heartbeat.py`), and transition guard (`paper/transition_guard.py`) are built and verified on Windows.
- **macOS / Linux:**
  - The core trading loop (`run_paper.py` and `paper/`) uses cross-platform Python stdlib/packages, and `paper/util.py::InstanceLock` includes a POSIX `fcntl` locking branch. It **should work, but is untested** on macOS and Linux by the maintainers.
  - `check_heartbeat.py` (watchdog) relies on Windows PowerShell (`Get-CimInstance Win32_Process`), `schtasks`, and `taskkill`, so it is **Windows only**.
  - `paper/transition_guard.py` uses Windows PowerShell for process inspection, so it is **Windows only** and inert unless configured (`old_bot_guard = false`, `old_bot_dir = ""` by default).
  - `scripts/*.ps1` are **Windows only** (Task Scheduler helpers).
  - Unit tests mock the Windows commands (`powershell`, `schtasks`, `taskkill`).

---

## Working with a Coding Agent

See [`AGENTS.md`](AGENTS.md) for the project map, test commands, and hard safety rules (paper-only enforcement, secret handling, golden-master parity, and market scope). `.cursor/rules/project.mdc` also points to `AGENTS.md`.

---

## Project Layout

```text
run_paper.py                  CLI entry point (--minutes, --discover, --status, --report, --deposit/--withdraw/--withdraw-to)
check_heartbeat.py            Windows Task Scheduler 15-min watchdog (restarts stale/hung bot)
config.toml                   Book, sleeve, strategy, API, weather, fee, reporting config
.env.example                  Template for local .env credentials (3 variables)
requirements-paper.txt        Runtime Python dependencies
requirements-dev.txt          Test and optional backtest parity dependencies
AGENTS.md                     Instructions and hard rules for coding agents
paper/
  engine.py                   Thin Engine orchestrator and main loop
  accounting.py               Book balances, banker's-cent rounding, external cash flows, month-end withdrawals
  discovery.py                Compliance allow-list/keyword guard, discovery, windows, books
  evaluation.py               W1 daily-high and rain R1/R2 evaluation, signal & gate logging
  execution.py                Sizing, 10% cash floor, 55% open-risk cap, fill simulation
  settlement.py               Official settlement polling, provisional CLI checks, halts
  telemetry.py                Heartbeat JSON/log line, equity snapshots, alerts, report schedule
  transition_guard.py         Optional Windows cutover guard against another bot folder
  config.py                   TOML/.env loader and compliance config validation
  db.py                       SQLite WAL persistence (schema_version = 3)
  pricing.py                  Order-book normalization, walk(), banker's rounding, taker_fee()
  w1.py                       W1 calibrated error model (w1_model.json) and METAR running max
  w1_model.json               Calibrated W1 temperature-error distribution table
  weather.py                  Temperature bin parser and official NWS CLI high source
  rain.py                     METAR precip tracker, LAMP/NBM MOS, NWS hourly, rain CLI
  rest.py                     GET-only Polymarket US REST client with path/host guards
  ws.py                       Background authenticated read-only markets websocket
  reports.py                  Daily/weekly Slack summaries and weekly .md / trades .csv files
  slack.py                    Slack Incoming Webhook poster (logs locally when unconfigured)
  util.py                     Rotating logging with secret redaction, ET helpers, InstanceLock
  live_stub.py                Intentionally unimplemented live-broker stub (always raises)
scripts/                      Optional Windows Task Scheduler PowerShell helpers
tools/                        Diagnostics, golden generator, and optional backtest parity harness
tests/                        Offline unit, fix, transition-guard, golden parity, and backtest tests
docs/                         Architecture, design spec, behavior notes, fixes log, testing guide
```
