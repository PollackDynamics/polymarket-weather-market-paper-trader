# Architecture: Polymarket US Paper Weather Trader

This document maps the original monolithic layout (`be115c9`) to the refactored module structure.
External contracts (DB schema v3, `heartbeat.json`, heartbeat log line, logger names,
Slack texts, CLI flags, reports, and strategy math) are documented here alongside post-baseline fixes in `docs/FIXES.md`.

## High-Level Structure

```text
run_paper.py                 CLI entry point (--minutes, --discover, --status, --report, --deposit/--withdraw/--withdraw-to)
check_heartbeat.py           Windows Task Scheduler 15-min watchdog (restarts stale/hung bot)
config.toml                  Book, sleeve, fee, weather, reporting, and [transition] config
paper/
  engine.py                  Thin Engine orchestrator (public API + main loop)
  accounting.py              Book balances, cents() rounding, side_label(), external cash flows, month-end withdrawals
  discovery.py               Compliance guard (ALLOWED_SERIES/FORBIDDEN), discovery, windows, books
  evaluation.py              Signal logging, W1 daily-high evaluation, rain R1/R2 evaluation
  execution.py               Sizing, cash floor, 55% open-risk cap, book walking, trade persistence
  settlement.py              Official settlement polling, provisional CLI check, same-day halts
  telemetry.py               Heartbeat JSON/log line (incl. optional top-level cash_flows), equity snapshots, alerts, scheduled reports
  transition_guard.py        Optional startup & mid-run safety guard against a legacy bot folder
  config.py                  TOML/env loading and compliance config validation (layer 1)
  db.py                      SQLite WAL persistence (schema_version = 3, cash_flows table, state_txn())
  pricing.py                 Book normalization, walk(), bankers_cents(), effective_rebate(), taker_fee()
  w1.py                      W1Model (w1_model.json), MetarSource, lst_day_start()
  weather.py                 Temperature bin parser (parse_bin/bin_contains/bin_text), CliSource
  rain.py                    METAR precip tracking (in_day_track/r1_trigger/wet_any), MOS, NWS, RainCli
  rest.py                    GET-only Polymarket US REST client (ALLOWED_HOSTS, FORBIDDEN_PATH_PARTS)
  ws.py                      Authenticated read-only markets websocket (MarketStream)
  reports.py                 Daily/weekly Slack summaries and weekly .md / trades .csv files
  slack.py                   Slack Incoming Webhook poster (logs locally if unconfigured)
  util.py                    Rotating log setup + secret redaction, ET time helpers, InstanceLock
  live_stub.py               Deliberately unimplemented live-broker stub (always raises)
```

## Baseline to Refactored Function and Symbol Map

All symbols previously defined in `paper/engine.py` remain accessible on `paper.engine`
(via `Engine` methods or module-level re-exports) so callers and tests need no import changes.

| Baseline (`be115c9` `paper/engine.py`) | Refactored Home | `Engine` / `paper.engine` Export |
|---|---|---|
| `TERMINAL`, `CATEGORY_FOR_KIND`, `FORBIDDEN` | `paper/discovery.py` | Re-exported in `paper.engine` |
| `cents`, `side_label` | `paper/accounting.py` | Re-exported in `paper.engine` |
| `Engine.__init__` book init block | `paper/accounting.py::init_books` | Called by `Engine.__init__` |
| `Engine.k` | `paper/accounting.py::book_key` | `Engine.k` |
| `Engine.sget`, `Engine.sset`, `Engine.cash`, `Engine.withdrawn`, `Engine.equity`, `Engine.total_value` | `paper/accounting.py` | `Engine.*` (delegates / uses `self.sget` & `self.sset`) |
| `Engine.open_cost` | `paper/accounting.py::open_cost` | `Engine.open_cost` |
| `Engine.update_peak` | `paper/accounting.py::update_peak` | `Engine.update_peak` |
| `Engine.check_month_end`, `Engine.withdraw` | `paper/accounting.py::check_month_end`, `withdraw` | `Engine.check_month_end`, `Engine.withdraw` |
| External cash flows and contributed capital (post-baseline) | `paper/accounting.py::deposit`, `withdraw_manual`, `withdraw_to`, `cash_flow_summary`, `max_withdrawable`, `contributed`, `total_deposits` | `Engine.contributed`, `Engine.total_deposits`, `Engine.cash_flow_summary`; CLI `run_paper.py::cmd_deposit`, `cmd_withdraw` |
| Atomic state transactions and `cash_flows` table (post-baseline) | `paper/db.py::DB.state_txn` (`get`/`set`/`execute`/`query`), `cash_flows` table | Used by `deposit`, `withdraw_manual`, `withdraw_to`, `execution`, `settlement`, `withdraw`, `update_peak` |
| `Engine._load_markets` | `paper/discovery.py::load_markets` | `Engine._load_markets` |
| `Engine.allowed` | `paper/discovery.py::allowed` | `Engine.allowed` |
| `Engine.discover` | `paper/discovery.py::discover` | `Engine.discover` |
| `Engine._coef` | `paper/discovery.py::parse_fee_coef` | `Engine._coef` |
| `Engine.fee_theta` | `paper/discovery.py::fee_theta` | `Engine.fee_theta` |
| `Engine.need_discovery` | `paper/discovery.py::need_discovery` | `Engine.need_discovery` |
| `Engine.get_book`, `Engine.confirm_book` | `paper/discovery.py::get_book`, `confirm_book` | `Engine.get_book`, `Engine.confirm_book` |
| `Engine.mark_closed`, `Engine.check_book_state` | `paper/discovery.py::mark_closed`, `check_book_state` | `Engine.mark_closed`, `Engine.check_book_state` |
| `Engine.entry_bounds`, `Engine.in_window`, `Engine.desired_stream` | `paper/discovery.py::entry_bounds`, `in_window`, `desired_stream` | `Engine.entry_bounds`, `Engine.in_window`, `Engine.desired_stream` |
| `Engine._signal` | `paper/evaluation.py::record_signal` | `Engine._signal` |
| `Engine.events_in_window`, `Engine.traded_events` | `paper/evaluation.py::events_in_window`, `traded_events` | `Engine.events_in_window`, `Engine.traded_events` |
| `Engine.evaluate_event`, `Engine.evaluate_w1` | `paper/evaluation.py::evaluate_event`, `evaluate_w1` | `Engine.evaluate_event`, `Engine.evaluate_w1` |
| `Engine._rain_log`, `Engine.rain_obs_state`, `Engine.evaluate_rain` | `paper/evaluation.py::log_rain_gate`, `rain_obs_state`, `evaluate_rain` | `Engine._rain_log`, `Engine.rain_obs_state`, `Engine.evaluate_rain` |
| `Engine.evaluate_entries` | `paper/evaluation.py::evaluate_entries` | `Engine.evaluate_entries` |
| `Engine.try_enter` | `paper/execution.py::try_enter` | `Engine.try_enter` |
| `Engine.halted`, `Engine.halt` | `paper/settlement.py::halted`, `halt` | `Engine.halted`, `Engine.halt` |
| `Engine._provisional`, `Engine.settle` | `paper/settlement.py::check_provisional`, `settle` | `Engine._provisional`, `Engine.settle` |
| `Engine.record_error`, `Engine.alert` | `paper/telemetry.py::record_error`, `alert` | `Engine.record_error`, `Engine.alert` |
| `Engine.heartbeat`, `Engine.check_reports` | `paper/telemetry.py::heartbeat`, `check_reports` | `Engine.heartbeat`, `Engine.check_reports` |
| `Engine.step`, `Engine.run` | `paper/engine.py` | `Engine.step`, `Engine.run` |
| Startup + mid-run legacy-bot guard | `paper/transition_guard.py::TransitionGuard` | Wired into `run_paper.py::cmd_run` and `Engine._step_entries` |

## Logger Names

All modules split out of `paper/engine.py` (`accounting`, `discovery`, `evaluation`, `execution`,
`settlement`, `telemetry`) intentionally log under `logging.getLogger("paper.engine")` so
`logs/bot.log` retains consistent logger names.

| Logger name | Modules |
|---|---|
| `paper` | `run_paper.py`, `check_heartbeat.py` (via `setup_logging`) |
| `paper.engine` | `engine.py`, `accounting.py`, `discovery.py`, `evaluation.py`, `execution.py`, `settlement.py`, `telemetry.py` |
| `paper.http` | `rest.py` |
| `paper.ws` | `ws.py` |
| `paper.w1` | `w1.py` |
| `paper.weather` | `weather.py` |
| `paper.rain` | `rain.py` |
| `paper.slack` | `slack.py` |
| `paper.transition` | `transition_guard.py` |

## Main Loop Execution Order (`Engine.step`)

Each step executes in order, each wrapped in `try/except -> record_error(name, exc)`:

1. `discovery`: `need_discovery() and discover()`
2. `stream`: `stream.set_desired(desired_stream(now))`
3. `entries`: check `transition_guard.blocks_entries(now)` (at most every 60 s); if not blocked, `evaluate_entries(now)`
4. `settle`: `settle(now)` (official settlement poll + provisional CLI halt check)
5. `withdraw`: `check_month_end(now)` (ET month rollover withdrawal)
6. `reports`: `check_reports(now)` (daily 20:00 ET, weekly Thursday 20:00 ET)
7. `heartbeat`: `heartbeat(now)` (60 s `heartbeat.json` + log line; 300 s `equity_snapshots`)

## Safety and Compliance Invariants

- **Paper only:** `paper/rest.py` is GET-only, enforces `ALLOWED_HOSTS = ("gateway.polymarket.us",)` via `urllib.parse.urlparse` (HTTPS only, no userinfo) and `FORBIDDEN_PATH_PARTS`, and `paper/live_stub.py` raises on all methods.
- **Compliance allow-list:** Three layers are enforced: config allow-list (`paper/config.py`), per-market series/category/keyword/prefix check (`paper/discovery.py::allowed`), and active-sleeve-only discovery with rain station suffix filtering (`paper/discovery.py::discover`).
- **Optional transition guard:** `run_paper.py::cmd_run` runs `TransitionGuard.refuse_startup()` before acquiring `data/bot.lock`, opening `data/paper.db`, writing `data/heartbeat.json`, or posting to Slack (exit code 3 if alive; fails closed on process-query errors). Read-only CLI modes (`--discover`, `--status`, `--report`) are not blocked.
- **Patchability:** `paper.engine.HEARTBEAT_PATH`, `paper.engine.STOP_FLAG`, and `paper.reports.REPORT_DIR` are checked alongside `paper.config.*` so test suites patching either module namespace redirect output safely.
- **Cross-process state concurrency (`DB.state_txn`):** Because `run_paper.py --deposit`, `--withdraw`, and `--withdraw-to` can run in a separate process while the bot is running against the same SQLite WAL database (30 s busy timeout), all state read-modify-write paths (`paper/accounting.py::deposit`, `withdraw_manual`, `withdraw_to`, `paper/execution.py::try_enter`, `paper/settlement.py::settle`, `paper/accounting.py::withdraw`, and `paper/accounting.py::update_peak`) execute inside `DB.state_txn()` (`BEGIN IMMEDIATE` while holding `DB.lock`, exposing `get`, `set`, `execute`, and `query`). Bot cash writes re-read current `cash` (and `withdrawn` / `hwm` / `peak_total`) inside the transaction so a concurrent deposit or manual withdrawal is never lost and its HWM/peak adjustment is never overwritten. All external cash flows must go through the `paper/accounting.py` helpers; never edit `cash` in `state` by hand.

### Transition Guard STOP-File Behavior and Defaults

- If `<old_bot_dir>/data/STOP` exists AND no process command line matches `<old_bot_dir>/run_paper.py`, the legacy bot is treated as stopped even if its `heartbeat.json` is still fresh (logged at INFO on `paper.transition`).
- A matching process always means alive; a fresh heartbeat without STOP means alive; process-detection errors fail closed.
- Shipped defaults in `config.toml`: `old_bot_guard = false`, `old_bot_dir = ""`, `old_heartbeat_max_age_min = 10`. `DEFAULT_OLD_BOT_DIR = ""` in `paper/transition_guard.py`, so the guard is inactive (`active == False`) unless an operator explicitly sets `old_bot_dir` and enables `old_bot_guard = true`.

### Support Module Readability Pass

A readability-only cleanup was applied across the 12 non-engine support modules (`paper/rain.py`, `w1.py`, `weather.py`, `pricing.py`, `ws.py`, `rest.py`, `config.py`, `db.py`, `util.py`, `reports.py`, `slack.py`, `live_stub.py`): adding docstrings and type annotations, clarifying local variable names, pre-compiling regexes, removing an unused `import websockets` in `ws.py`, and extracting small private helpers (`_parse_sleeve`/`_parse_book` in `config.py`, `_sync_subscriptions`/`_handle_message` in `ws.py`, `_backoff_sleep` in `rest.py`, `_init_schema` in `db.py`, `_format_book_weekly`/`_write_trades_csv` in `reports.py`, `_prune_old_obs` in `rain.py`). All public names, signatures, log/Slack/heartbeat strings, SQL/schema v3, config keys/defaults, numeric operation ordering, golden outputs (16/16 byte-identical), and backtest parity results remained unchanged.
