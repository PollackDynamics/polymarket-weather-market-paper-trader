# Quirk Fixes Log

Documents each of the 12 baseline quirks fixed after parity verification,
including exact code changes, tests, golden-master diffs, and any user-visible format changes.

---

## Quirk #1 (`80bf6bd`) - Rebate EV respects `fees.rebate_until`
- **What changed:**
  - `paper/pricing.py::effective_rebate(fees_cfg, on_date)`: added helper returning `api_taker_rebate` when `on_date <= rebate_until` else `0.0`.
  - `paper/pricing.py::taker_fee`: now delegates rebate lookup to `effective_rebate(fees_cfg, on)`.
  - `paper/evaluation.py::evaluate_w1` and `paper/evaluation.py::evaluate_rain`: replaced unconditional `float(fees.get("api_taker_rebate", 0.0))` with `effective_rebate(fees, et(now).date())`.
- **Tests:** `tests/test_fixes.py::test_quirk1_effective_rebate_and_taker_fee`, `tests/test_fixes.py::test_quirk1_w1_and_rain_ev_rebate_sunset` (verifies identical EV on `2026-12-31`, EV lower by exact `0.70 * theta * ask * (1 - ask)` on `2027-01-01` across W1/R1/R2, and 97c boundary candidates rejected on `2027-01-01`).
- **Golden files updated:**
  - `tests/golden/d01_fees_rebate_sunset_and_theta.json`:
    - `eval_ev_pre_vs_post.ev_post` (`2027-01-01`, `ask=0.96`, `theta=0.095`): `0.03837789551451192` -> `0.03582429551451192` (exact drop of `0.70 * 0.095 * 0.96 * 0.04 = 0.0025536`; `ev_pre` unchanged at `0.03820509551451192`).
- **User-visible format changes:** None.

## Quirk #2 (`7989320`) - Recompute EV after websocket `rest-confirm`
- **What changed:**
  - `paper/evaluation.py::evaluate_entries`: after `confirm_book` and price-band verification, recomputes `ev = (1 - p) - ask - theta * ask * (1 - ask) * (1 - effective_rebate(fees, et(now).date()))` using `res["info"]["p"]` (W1 chosen-bin `p`, R1 `r1_p_fail`, or R2 `r2_p_model`). If `ev <= 0`, skips entry and logs a `WAIT` signal with reason `rest-confirm: EV <= 0 at <ask>c` (`book_source = "rest-confirm"`).
- **Tests:** `tests/test_fixes.py::test_quirk2_rest_confirm_ev_w1_both_outcomes`, `tests/test_fixes.py::test_quirk2_rest_confirm_ev_rain_r1_and_r2` (both EV <= 0 rejection with WAIT signal and EV > 0 entry for W1, R1, and R2).
- **Golden files updated:** None (all 16 golden scenarios identical; `a02` rest-confirm fill at 96c remains +EV).
- **User-visible format changes:** New signal log / `signals.reason` detail text `rest-confirm: EV <= 0 at <ask>c` (action `WAIT`, `book_source='rest-confirm'`) when a WS candidate turns non-positive EV upon REST confirmation.

## Quirk #3 (`9179007`) - Heartbeat METAR prints `<STATION>=n/a` when `running_max_f` is `None`
- **What changed:**
  - `paper/telemetry.py::heartbeat`: changed METAR log token from `f"{k}={v.get('running_max_f')}F"` to `f"{k}={v.get('running_max_f')}F" if v.get("running_max_f") is not None else f"{k}=n/a"`. `heartbeat.json` still records `"running_max_f": null`.
- **Tests:** `tests/test_fixes.py::test_quirk3_heartbeat_metar_none_prints_na` (checks `KSFO=n/a KNYC=n/a` with `running_max_f: null` in JSON, and verifies `0` formats as `KNYC=0F`).
- **Golden files updated:**
  - `tests/golden/b01_heartbeat_variants.json`:
    - `heartbeat_log_lines[1][2]`: `metar KSFO=NoneF KNYC=NoneF` -> `metar KSFO=n/a KNYC=n/a`
    - `heartbeat_log_lines[2][2]`: `metar KSFO=NoneF KNYC=NoneF` -> `metar KSFO=n/a KNYC=n/a`
    - `heartbeat.json` entries (`hb_nonef_halted_ws_down`, `hb_rain_off_ws_off`) retain `"running_max_f": null` unchanged.
  - `tests/golden/c03_slack_alerts_and_watchdog.json`:
    - Two heartbeat log lines in `logs` changed from `metar KSFO=NoneF KNYC=NoneF` -> `metar KSFO=n/a KNYC=n/a`.
- **User-visible format changes:** Heartbeat log line METAR token changes from `KSFO=NoneF` / `KNYC=NoneF` to `KSFO=n/a` / `KNYC=n/a` when `running_max_f` is `None`.

## Quirk #4 (`1679976`) - Heartbeat rain `metar_age_min` checks `is not None`
- **What changed:**
  - `paper/telemetry.py::heartbeat`: changed `round(o["age_min"], 1) if o["age_min"] else None` to `round(o["age_min"], 1) if o["age_min"] is not None else None` (matching `evaluate_rain`).
- **Tests:** `tests/test_fixes.py::test_quirk4_heartbeat_rain_age_min_zero` (verifies `age_min == 0.0` writes `0.0` rather than `null`, while missing obs still writes `null`).
- **Golden files updated:** None (all 16 golden scenarios identical).
- **User-visible format changes:** None (only affects `age_min == 0.0`, which cannot occur under the normal 10-min obs lag).

## Quirk #5 (`d963c42`) - Exclude `TRACE` (`P0000 = 0.0001`) from `in_day_track` / `completed` totals
- **What changed:**
  - `paper/rain.py::in_day_track`: ignores non-measurable values (`raw_p < 0.01 - 1e-9`, i.e., `TRACE = 0.0001`) when accumulating `contrib` and `completed`. `parse_p`, `wet_any`, and `RainCli._val` are unchanged so trace is still reported as trace/wet everywhere else.
- **Tests:** `tests/test_fixes.py::test_quirk5_trace_not_added_to_in_day_total` (100 routine `P0000` trace reports -> `in_day_total == 0.0`, `r1_trigger is None`; `parse_p == TRACE` and `wet_any is True`; subsequent measurable `0.01` still triggers R1).
- **Golden files updated:**
  - `tests/golden/a04_rain_r1_triggers_and_gates.json`:
    - `cases.trace_only.rain.in_day_precip_in`: `0.0001` -> `0.0` (`wet_today` remains `true`).
    - `db.rain_gates[1].gates` (`trace_only`): `"in_day_precip_in": 0.0001` -> `"in_day_precip_in": 0.0`.
  - `tests/golden/a05_rain_r2_gates_in_order.json`:
    - `cases.wet_trace_p0000.rain.in_day_precip_in`: `0.0001` -> `0.0` (`wet_today` remains `true`, R2 still skips on trace).
- **User-visible format changes:** None (trace-only days now report `in_day_precip_in = 0.0` instead of `0.0001` in `rain_gates` / `heartbeat.json`; heartbeat log already formatted `0.00in/wet`).

## Quirk #6 (`937e66c`) - `try_enter` budget check includes net taker fee
- **What changed:**
  - `paper/execution.py::try_enter`: updated the contract-reduction loop condition from `filled * vwap <= budget + PRICE_EPS` to `filled * vwap + net <= budget + PRICE_EPS`, ensuring `cost + net_fee <= budget` (both `stake` and `open_risk_cap_pct` room) in addition to the 10% cash-floor check (`cents(filled * vwap) + net <= avail + PRICE_EPS`).
- **Tests:** `tests/test_fixes.py::test_quirk6_try_enter_budget_includes_net_fee` (verifies contract count drops by 1 at both exact `stake` boundary: 10 -> 9 at `$9.50` stake / `95c` ask, and exact `open_risk_cap_pct` room boundary: 5 -> 4 at `$4.75` cap room / `95c` ask).
- **Golden files updated:** None (0 changed contract counts across all 16 golden scenarios, including `a03` and `d04`, because none sat on the `cost <= budget < cost + net` boundary).
- **User-visible format changes:** None.

## Quirk #7 (`9ace95b`) - Remove stale "Oil/gas strategy retired (compliance)." sentence from fresh-start Slack post
- **What changed:**
  - `run_paper.py::cmd_run`: removed `" Oil/gas strategy retired (compliance)."` from the fresh-book `:rocket:` startup Slack message; remainder is identical.
- **Tests:** `tests/test_fixes.py::test_quirk7_fresh_start_slack_no_oil_gas_sentence` (asserts exact fresh-start Slack text and absence of `"Oil/gas"`).
- **Golden files updated:**
  - `tests/golden/c01_slack_start_and_restart.json`:
    - `slack[0].text` before: `:rocket: Paper bot v3 started with a fresh $50 paper book (PAPER ONLY, no real orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. Same-day halt after a loss; half-HWM monthly withdrawals. Oil/gas strategy retired (compliance).`
    - `slack[0].text` after: `:rocket: Paper bot v3 started with a fresh $50 paper book (PAPER ONLY, no real orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. Same-day halt after a loss; half-HWM monthly withdrawals.`
- **User-visible format changes:** Fresh-book startup Slack message drops the trailing sentence `" Oil/gas strategy retired (compliance)."`.

## Quirk #8 (`f97db6d`) - Add crypto keywords to `FORBIDDEN` compliance regex
- **What changed:**
  - `paper/discovery.py::FORBIDDEN`: added `btc|bitcoin|crypto|ethereum|eth` inside the case-insensitive word-boundary alternation `\b(...)\b`.
- **Tests:** `tests/test_fixes.py::test_quirk8_forbidden_crypto_keywords_and_dev_db_markets` (verifies `btc`, `bitcoin`, `crypto`, `ethereum`, `eth` are blocked in titles/slugs, benign words like `"method"`, `"Seth"`, `"weather"`, `"whether"` are not matched, and every market row in `data/paper.db` opened `?mode=ro` still passes `allowed()`).
- **Golden files updated:** None (all 16 golden scenarios identical).
- **User-visible format changes:** None (belt-and-braces layer 2 compliance guard; crypto was already blocked at layer 1/series check).

## Quirk #9 (`ac19fda`) - Strict `urlparse` scheme + hostname check in `RestClient`
- **What changed:**
  - `paper/rest.py::RestClient.__init__`: replaced substring check `any(h in base_url for h in ALLOWED_HOSTS)` with `urllib.parse.urlparse(base_url)` requiring `scheme == "https"`, `hostname in ALLOWED_HOSTS`, and no userinfo (`username is None and password is None`).
- **Tests:** `tests/test_fixes.py::test_quirk9_rest_client_strict_host_and_scheme` (verifies configured `https://gateway.polymarket.us` is accepted; rejects suffix-spoofed hosts, subdomains, `http://`, path/query smuggling, and `@` userinfo tricks).
- **Golden files updated:** None (all 16 golden scenarios identical).
- **User-visible format changes:** None.

## Quirk #10 (`0b9d15b`) - Mark daily/weekly reports sent only after Slack post succeeds (with bounded retries)
- **What changed:**
  - `paper/slack.py`: added `is_configured()` helper; `post(text, dry_run=False) -> bool` returns `True` on HTTP < 300 and `False` otherwise.
  - `paper/engine.py::Engine.__init__`: added in-memory `self.report_attempts: dict[tuple[str, str], int] = {}`.
  - `paper/telemetry.py::check_reports` (and helper `_send_report`): marks `last_daily`/`last_weekly` only when `slack.post` returns `True` OR when Slack is unconfigured / `dry_slack=True`. On failure with Slack configured, retries on subsequent `check_reports` calls up to 3 attempts (`REPORT_MAX_ATTEMPTS = 3`) per report per day, then logs a `WARNING` and marks sent so it never spins or sends duplicates.
- **Tests:** `tests/test_fixes.py::test_quirk10_slack_post_returns_bool`, `tests/test_fixes.py::test_quirk10_check_reports_retry_and_cap` (covers False-then-True retry without duplicates, 3-attempt cap with WARNING log, and immediate marking when unconfigured/dry).
- **Golden files updated:** None (all 16 golden scenarios identical; `c04` runs with `dry_slack=True` and unconfigured Slack).
- **User-visible format changes:** New `WARNING` log line on `paper.engine` (`<daily|weekly> report Slack post failed 3 times for <YYYY-MM-DD>; marking sent to avoid further retries`) only if Slack fails 3 times in a row.

## Quirk #11 (`9076a25`) - Watchdog detects and stops hung bot process before restarting task
- **What changed:**
  - `check_heartbeat.py`: when the heartbeat is stale (and `STOP` is absent), queries running Windows processes via PowerShell CIM and matches PIDs running THIS project's normalized absolute `PROJECT_DIR/run_paper.py` only (never any other folder).
    - If hung PID(s) match: runs `schtasks /End /TN PolymarketPaperBot`, waits up to 20 s (`END_WAIT_SEC`) for exit, force-terminates any still-alive matched PIDs with `taskkill /PID <pid> /T /F` and waits up to 5 s (`KILL_WAIT_SEC`), then runs `schtasks /Run /TN PolymarketPaperBot`. Slack alert (same 2 h cooldown) appends ` (hung process <pid> stopped)`.
    - If no process matches: follows the existing `schtasks /Run` + Slack alert path unchanged.
  - Verified `paper/util.py::InstanceLock` (`msvcrt.locking` on Windows / `fcntl.flock` on POSIX): kernel-held byte-range lock releases automatically on hard process termination, so `data/bot.lock` never blocks the restarted instance.
- **Tests:** `tests/test_fixes.py::test_quirk11_watchdog_hung_bot_all_paths` (all subprocess calls mocked: STOP present, fresh heartbeat, stale + process from another folder ignored, stale + hung process exited after `/End` within 2 h cooldown, stale + hung process surviving 20 s -> `taskkill` + `/Run` + Slack alert after cooldown), `tests/test_fixes.py::test_quirk11_instance_lock_released_after_hard_kill` (real throwaway subprocess hard-killed to prove `bot.lock` releases immediately).
- **Golden files updated:**
  - `tests/golden/c03_slack_alerts_and_watchdog.json`:
    - `schtasks_calls`: now records the `powershell` CIM process-inspection call before each of the 3 `schtasks /Run /TN PolymarketPaperBot` calls (all Slack messages and logs in `c03` unchanged because no hung process exists in that scenario).
- **User-visible format changes:**
  - Slack watchdog alert when a hung process was stopped: `:warning: Paper bot heartbeat is stale (<age>). Watchdog tried to restart it (hung process <pid> stopped).` (unchanged when no hung process is found).
  - Watchdog log (`paper`): new warnings `watchdog: heartbeat stale (<age>) with hung process <pid>; ending task PolymarketPaperBot` and (if still alive after 20 s) `watchdog: hung process <pid> still alive after schtasks /End; terminating`.
- **Addendum (startup safety via process creation time):**
  - `check_heartbeat.py`: the CIM query now includes a third tab field (`$_.CreationDate.ToUniversalTime().ToString('o')`) parsed via `_parse_creation_ts()`. A matched `run_paper.py` process is treated as hung **only** if it has been alive longer than `stale_after` (`proc_age > stale_after`), preventing the watchdog from killing a freshly started bot after logon/reboot before its first heartbeat.
  - If creation time cannot be parsed, the process is treated as NOT hung (logged as `WARNING` `watchdog: could not parse creation time for bot process <pid>; not treating as hung`, no `/End` or `taskkill`, falls through to `schtasks /Run`, which `IgnoreNew` makes a harmless no-op while it runs).
  - If every matched process is younger than `stale_after`, logs `INFO` `watchdog: heartbeat stale (<age>) but bot process <pid> started <n> s ago; not treating as hung` and returns immediately (no `/End`, no `taskkill`, no `/Run`, no Slack alert).
  - Mixed young + old PIDs handle only the old PID(s).
  - **Tests:** `tests/test_fixes.py::test_quirk11_watchdog_startup_safety_creation_time` (young + stale, unparseable/missing creation time, old + stale with/without taskkill, mixed young/old).
  - **Golden files updated:** `tests/golden/c03_slack_alerts_and_watchdog.json` (`schtasks_calls` PowerShell CIM command string updated to include the 3rd creation-time field; all Slack messages and logs unchanged).

## Quirk #12 (`d58d05a`) - Minor formatting and cleanup edge cases
- **What changed:**
  - **(a)** `paper/execution.py::try_enter`: joined `(label, f"({rule})" if rule else "", title)` with single spaces for rain trades, eliminating the double space when `rule` is empty/missing.
  - **(b)** `paper/evaluation.py::evaluate_rain`: R1 `info["note"]` now formats `prior CLI n/a` instead of `prior CLI {} in` when `r1_require_prior_cli=False` (unchanged `prior CLI <val> in` when enabled).
  - **(c)** `paper/rain.py::RainCli._nws`: skips products whose `issuanceTime` is missing or unparseable (`_iso(...) is None`) instead of storing `None` or raising `TypeError` on `issued > prev["issued"]`.
  - **(d)** `config.toml`: removed unused legacy placeholder `[backtest].expected_weather_win_rate = 0.96`.
  - **(e)** `paper/db.py`: legacy `trades` columns `official_high`, `cli_product`, `cli_issued` are **intentionally kept** unchanged (schema v3 preserved).
- **Tests:** `tests/test_fixes.py::test_quirk12a_rain_buy_label_no_double_space`, `tests/test_fixes.py::test_quirk12b_r1_note_prior_cli_na_when_disabled`, `tests/test_fixes.py::test_quirk12c_rain_cli_nws_skips_bad_issuance_time`.
- **Golden files updated:** None (all 16 golden scenarios identical).
- **User-visible format changes:** None under current config (only affects edge cases where a rain BUY has no `rule` or `r1_require_prior_cli=false`, which prints `prior CLI n/a` instead of `prior CLI {} in`).

---

## User- and Monitor-Visible Format Changes Summary

Exact summary of every user-/monitor-visible format change across all 12 fixes:

1. **Heartbeat log line (`logs/bot.log`, logger `paper.engine`) - Quirk #3:**
   - Before: `metar KSFO=NoneF KNYC=NoneF` when a station has no usable METAR yet after LST midnight.
   - After: `metar KSFO=n/a KNYC=n/a` (no `"F"`). `data/heartbeat.json` is unchanged (`"running_max_f": null`).
2. **Fresh-start Slack post (`paper/slack.py`) - Quirk #7:**
   - Removed trailing sentence `" Oil/gas strategy retired (compliance)."` from the fresh-book `:rocket:` startup post.
   - Exact new text:
     `:rocket: Paper bot v3 started with a fresh $50 paper book (PAPER ONLY, no real orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. Same-day halt after a loss; half-HWM monthly withdrawals.`
3. **Watchdog Slack alert and log (`check_heartbeat.py`, logger `paper`) - Quirk #11:**
   - When a hung bot process is detected and stopped before restart, the Slack alert appends ` (hung process <pid> stopped)`:
     `:warning: Paper bot heartbeat is stale (<age>). Watchdog tried to restart it (hung process <pid> stopped).`
     (When no hung process is running, the Slack text is unchanged.)
   - New watchdog log warnings: `watchdog: heartbeat stale (<age>) with hung process <pid>; ending task PolymarketPaperBot` and (only if still alive after 20 s) `watchdog: hung process <pid> still alive after schtasks /End; terminating`.
   - New watchdog startup-safety log lines: `INFO` `watchdog: heartbeat stale (<age>) but bot process <pid> started <n> s ago; not treating as hung` (when a freshly started process has not outlived `stale_after`), and `WARNING` `watchdog: could not parse creation time for bot process <pid>; not treating as hung` (when a matched process's creation time is missing/unparseable).
4. **Websocket `rest-confirm` signal log and `signals` table (`paper.engine`) - Quirk #2:**
   - When a websocket candidate's EV turns `<= 0` at the confirmed REST ask, logs and inserts a `WAIT` signal with `book_source = 'rest-confirm'` and `reason = 'rest-confirm: EV <= 0 at <ask>c'`.
5. **Scheduled report failure warning (`logs/bot.log`, logger `paper.engine`) - Quirk #10:**
   - Only if Slack posting fails 3 consecutive times for a daily/weekly report: logs `WARNING` `<daily|weekly> report Slack post failed 3 times for <YYYY-MM-DD>; marking sent to avoid further retries`.
6. **Edge-case formatting (`paper.engine` / `rain_gates`) - Quirks #5 and #12:**
   - Trace-only rain days record `in_day_precip_in = 0.0` (was `0.0001`) in `rain_gates` JSON and `heartbeat.json` (`wet_today` remains `true`; heartbeat log stays `0.00in/wet`).
   - Rain BUY text has no double space if `rule` is empty, and R1 `model_note` prints `prior CLI n/a` instead of `prior CLI {} in` if `r1_require_prior_cli = false`.
7. **Database (`data/paper.db`):**
   - Schema v3 unchanged (all tables and columns preserved, including legacy `trades` columns `official_high`, `cli_product`, `cli_issued`).
