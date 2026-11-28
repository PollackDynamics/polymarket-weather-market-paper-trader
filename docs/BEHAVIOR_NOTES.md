# Behavior Notes: Preserved Baseline Quirks and Fixes

During the modular refactor, the codebase first preserved the exact behavior of the baseline
bot (`be115c9`) until golden-master and backtest parity were verified. All 12 items below were
subsequently resolved; see `docs/FIXES.md` for full details on each change and its tests.

---

### 1. EV calculations ignored `fees.rebate_until` (diverged from `taker_fee` after 2026-12-31)
- **Where:** `paper/evaluation.py::evaluate_w1` and `paper/evaluation.py::evaluate_rain` (originally `paper/engine.py`).
- **Original behavior:** `paper/pricing.py::taker_fee()` checked `on <= rebate_until` (`2026-12-31`, see `docs/DESIGN.md` D6), charging the full unrebated gross fee from 2027-01-01 onward. However, both `evaluate_w1` and `evaluate_rain` computed `ev` using `rebate = float(fees.get("api_taker_rebate", 0.0))` unconditionally, without checking `et(now).date() <= rebate_until`.
- **Why it mattered:** Starting 2027-01-01 (if the rebate sunsets), the entry rule would overestimate EV by `0.70 * theta * ask * (1 - ask)` and could enter slightly negative-EV trades at the 97c boundary.
- **Status:** FIXED in `80bf6bd` (see `docs/FIXES.md`).

### 2. Websocket `rest-confirm` did not re-check EV (only price band)
- **Where:** `paper/evaluation.py::evaluate_entries`.
- **Original behavior:** When the selected candidate's book came from `ws`, the engine fetched a fresh REST book (`confirm_book`) and checked `s.min_price <= asks[0][0] <= s.max_price`, then proceeded to `try_enter` without re-verifying `ev > 0` at the new REST ask price.
- **Why it mattered:** If the ask moved up inside `[0.90, 0.97]` between the WS quote and the REST confirmation (for example from 0.95 to 0.97 on a bin with `p=0.009`), EV could turn slightly negative.
- **Status:** FIXED in `7989320` (see `docs/FIXES.md`).

### 3. Heartbeat METAR printed `NoneF` after LST midnight when no usable obs existed
- **Where:** `paper/telemetry.py::heartbeat`.
- **Original behavior:** When `metar.running(...)` returned `None` (for example right after midnight before the first obs cleared the 10-min lag), `metar[station]` stored `{"lst_day": day, "running_max_f": None}`, and the heartbeat log formatted `f"{k}={v.get('running_max_f')}F"`, emitting `KNYC=NoneF`.
- **Status:** FIXED in `9179007` (see `docs/FIXES.md`).

### 4. Heartbeat rain `metar_age_min` used truthiness (`if o["age_min"]`) instead of `is not None`
- **Where:** `paper/telemetry.py::heartbeat` vs `paper/evaluation.py::evaluate_rain`.
- **Original behavior:** `heartbeat` wrote `round(o["age_min"], 1) if o["age_min"] else None`, whereas `evaluate_rain` wrote `round(st["age_min"], 1) if st["age_min"] is not None else None`. In practice `age_min >= 10.0` because of the 600 s obs lag, so `0.0` cannot happen under normal lag, but the inconsistency existed.
- **Status:** FIXED in `1679976` (see `docs/FIXES.md`).

### 5. `in_day_track` added `TRACE = 0.0001` into `completed`
- **Where:** `paper/rain.py::in_day_track`.
- **Original behavior:** `parse_p()` returns `TRACE = 0.0001` for `P0000`. `in_day_track` added `p` directly into `completed`, so multiple trace reports accumulated `0.0001` per routine period (not enough to reach `0.01` in 24 hourly reports, max ~0.0024, though theoretically reachable if 100+ routine-flagged trace reports occurred).
- **Status:** FIXED in `d963c42` (see `docs/FIXES.md`).

### 6. `try_enter` budget check compared `filled * vwap <= budget` without adding net fee
- **Where:** `paper/execution.py::try_enter`.
- **Original behavior:** The contract-reduction loop checked `cents(filled * vwap) + net <= avail + 1e-9` and `filled * vwap <= budget + 1e-9`, so `cost + net` respected the 10% cash floor (`avail`) but could exceed `stake` (or `open_risk_cap_pct` room) by the amount of `net` fee (typically ~$0.01).
- **Status:** FIXED in `937e66c` (see `docs/FIXES.md`).

### 7. Fresh-start Slack message included stale "Oil/gas strategy retired (compliance)." sentence
- **Where:** `run_paper.py::cmd_run` (see `docs/DESIGN.md` D8).
- **Status:** FIXED in `9ace95b` (see `docs/FIXES.md`).

### 8. `FORBIDDEN` keyword regex did not include crypto keywords (`btc|bitcoin|crypto|eth`)
- **Where:** `paper/discovery.py::FORBIDDEN` (see `docs/DESIGN.md` section 2 and D8).
- **Original behavior:** Crypto was blocked at layer 1 (`ALLOWED_SERIES = {35, 43, 582}` in `paper/config.py`) and layer 2 (`ALLOWED_SERIES.get(sid) != s.kind` in `allowed()`), but the regex itself did not list crypto terms.
- **Status:** FIXED in `f97db6d` (see `docs/FIXES.md`).

### 9. `RestClient` host allow-list used substring matching
- **Where:** `paper/rest.py::RestClient.__init__`.
- **Original behavior:** `if not any(h in base_url for h in ALLOWED_HOSTS):` checked substring presence instead of parsing scheme/hostname with `urllib.parse.urlparse`.
- **Status:** FIXED in `ac19fda` (see `docs/FIXES.md`).

### 10. `check_reports` marked `last_daily` / `last_weekly` before `slack.post` succeeded
- **Where:** `paper/telemetry.py::check_reports`.
- **Original behavior:** `db.set("last_daily", today)` (and `last_weekly`) was persisted before calling `slack.post(...)`. If the webhook request failed transiently, the summary was not retried for that day.
- **Status:** FIXED in `0b9d15b` (see `docs/FIXES.md`).

### 11. `check_heartbeat.py` watchdog could not restart a hung-but-alive process
- **Where:** `check_heartbeat.py` + `scripts/install_task.ps1` (see `docs/DESIGN.md` D12).
- **Original behavior:** `PolymarketPaperBot` is registered with `-MultipleInstances IgnoreNew`, so `schtasks /Run /TN PolymarketPaperBot` is a no-op if the process is hung rather than exited.
- **Status:** FIXED in `9076a25` (plus startup-safety creation-time check; see `docs/FIXES.md`).

### 12. Minor formatting edge cases
- **`paper/execution.py::try_enter`:** When `s.is_rain` and `info` has no `"rule"`, formatting left a double space between `label` and `title`.
- **`paper/evaluation.py::evaluate_rain` (R1 note):** When `r1_require_prior_cli=False`, `gates.get('prior_cli', {}) and gates['prior_cli'].get('precip')` evaluated to `{}` and formatted `prior CLI {} in`.
- **`paper/rain.py::RainCli._nws`:** If an NWS CLI product had a missing/unparseable `issuanceTime`, `_iso()` returned `None` and `issued > prev["issued"]` raised `TypeError` (caught and logged by `refresh()`).
- **`config.toml`:** `[backtest].expected_weather_win_rate = 0.96` was an unused legacy placeholder (removed).
- **`paper/db.py`:** `trades` columns `official_high`, `cli_product`, `cli_issued` are legacy columns never written by current code (**intentionally kept** to preserve schema v3).
- **Status:** FIXED in `d58d05a` (items 1-4 fixed, item 5 intentionally kept; see `docs/FIXES.md`).
