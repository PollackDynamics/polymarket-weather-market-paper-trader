# Design Specification: Polymarket US Paper Weather Trader

> Code comments that say `HANDOFF section N` refer to the numbered sections of this document.

This document specifies the strategy, data sources, execution rules, database schema, heartbeat
contracts, and Slack/report formats of the Polymarket US paper-only weather trading bot.
Where post-baseline quirk fixes refined an edge case (for example EV rebate sunset, WS
`rest-confirm` EV check, `n/a` METAR formatting, or hung-process watchdog restarts), see
`docs/FIXES.md`.

---

## 0. Quick facts

(Omitted from the public copy: operator specific.)

---

## 1. Purpose and hard constraints

* PAPER trading only (config guard: `[general] mode="paper"`, `live_trading=false`; `config.load_config` raises otherwise; `paper/live_stub.py` raises for every method and needs both `live_trading=true` and env `LIVE_TRADING=true`, and even then raises `NotImplementedError`). No real orders or money.
* Live decisions use **Polymarket US** data only (gateway REST + authenticated read-only market websocket). Weather/climate feeds (METAR, CLI, LAMP, NBM, NWS) are inputs about the weather, not market data.
* Never echo/print/copy the API secret or the Slack webhook. The log has a `RedactFilter` that replaces any of the three secret values with `[REDACTED]` in every record.
* Do not call any order/portfolio/account endpoint (see section 17).

## 2. Compliance scope

* **Allowed: weather only.** In scope exactly: SF daily high (series 43, `KSFO`), NYC daily high (series 35, `KNYC` Central Park), and rain (series 582 "Where will it rain?", `raincli-` contracts only) for **LAX (`KLAX`), SFO (`KSFO`), PHL (`KPHL`), NYC (`KNYC`), Chicago Midway (`KMDW`)**.
* **Excluded** (commodity, financial-industry, markets/index, company-event contracts, and crypto): oil, gas, lumber, gold, GPU compute, stocks/indexes, BTC and all crypto are not traded and are refused by the allow-list and keyword guards.
* **Not traded even inside series 582:** Miami (`KMIA`) and legacy `rainc-` slugs (only `raincli-`).
* Enforcement is in code, three layers (all must be kept):
  1. `paper/config.py`: `ALLOWED_SERIES = {35: "weather_high", 43: "weather_high", 582: "rain"}`, `ALLOWED_KINDS`, `RAIN_STATIONS = {"KLAX", "KSFO", "KPHL", "KNYC", "KMDW"}`. `load_config` raises `ValueError` for any sleeve whose kind/series/station is not allowed, for rain rules not in `{r1, r2}`, for weather sleeves not No-only / `rule="w1"`, for an R2 sleeve whose `r2_p_model > p_max`, for cash buffer < 10%, for rain sleeves > 10% each, and for rain sleeves without `[strategy].open_risk_cap_pct`.
  2. `paper/discovery.py` (`Engine.allowed()`): series/kind match; market/event `category` must be `climate` or `weather` if present; keyword guard `FORBIDDEN` regex over market slug/question/title and event slug/title (after stripping `gte`/`lt` numbers and hyphens): wti, crude, oil, brent, natgas, natural gas, gasoline, gas, lumber, gold, silver, copper, platinum, commodit*, gpu, compute, h100/h200/b200/a100, ornn, s&p, spx, nasdaq, dow, index/indices, stock(s), earnings, ipo, fed, fomc, interest rate, cpi, treasury, bank(s), plus crypto terms (`btc`, `bitcoin`, `crypto`, `ethereum`, `eth`, added in Quirk #8, `docs/FIXES.md`). Rain: slug must start with `raincli-` and the event slug must contain a date. Weather: the title must parse as a temperature bin and the event slug must contain a date. Refusals are logged `refusing market <slug> for <sleeve>: <reason>`.
  3. Discovery only requests series ids of active sleeves (43, 35, 582); a rain market whose slug does not end with `-<station>` of an active rain sleeve is skipped silently (so Miami/other cities in 582 are never stored).

## 3. Book, allocations and caps (`config.toml`)

One `[[books]]` entry: id `W`, name `"SF/NYC highs + rain 10%/city"`, `start_equity=50.0`, `cash_buffer_pct=0.10`,
`alloc = {sf_high 0.20, nyc_high 0.20, rain_lax 0.10, rain_sfo 0.10, rain_phl 0.10, rain_nyc 0.10, rain_mdw 0.10}`.

* Sleeve `stake = alloc x equity` where `equity = cash + cost of OPEN positions` (open positions are marked at cost; no mark-to-market).
* **Cash floor 10%:** each entry may spend at most `avail = cents(cash - 0.10 x equity)`.
* **Open-cost cap 55%:** total cost of open positions (weather positions until their `window_end`; **rain positions until settled**) must stay <= `0.55 x equity`; the stake is reduced to the remaining room (note ` (open-risk cap 55%)`).
* Allocations sum to 90% (40% highs + 50% rain); the rain city sleeves sit on top of the 20/20 core and are bounded in practice by the shared 55% cap and 10% floor.
* One position per sleeve per event, ever (`traded_events` = DISTINCT `(sleeve, event_slug)` in `trades`). A sleeve with an open position is blocked: weather until `window_end`, rain until settled. Rain city sleeves share the event slug `rain-daily-YYYY-MM-DD`, hence the per-sleeve key.
* **Same-day halt:** after any loss (official or provisional) no new entries in any sleeve for the rest of that **ET calendar date** (date of detection); no size cut; resumes next ET day. Toggle `[strategy].halt_after_loss=true`.
* **Withdrawals:** at each ET month rollover withdraw 50% of new total-value profit above the high-water mark (section 10).
* Rain on/off switch: `[strategy].rain_enabled` (`scripts/set_rain.ps1 on|off` edits the line and restarts the bot on Windows). When off, rain markets are not discovered/streamed/traded; open rain trades still settle; heartbeat prints `rain OFF`.

## 4. Fees (`paper/pricing.py`, `[fees]`)

* Taker fee = `theta x C x p x (1-p)` summed per fill level, **banker's-rounded to $0.01 (gross)**; then if the entry's ET date <= `rebate_until` (`2026-12-31`): `net = gross x (1 - 0.70)` rounded to 4 decimals (net is NOT re-rounded to cents; e.g., 7 contracts at 0.96 with theta 0.11 gives gross `$0.03`, net `$0.009`). After `2026-12-31`, `net = gross` (no rebate; see D6).
* `theta` per market = the market's own `feeCoefficient` from the events API if `0 < x < 1` (`use_market_fee_coefficient=true`), stored in `markets.fee_coef`; else fallback `taker_theta=0.095`. Across weather highs and rain, `feeCoefficient` has been observed as `0.11`, so `0.095` is only a fallback (D5).
* EV in the entry rules uses the effective rebate (`effective_rebate(fees, et(now).date())`, respecting `rebate_until`; see `docs/FIXES.md` Quirk #1): `theta x ask x (1-ask) x (1-rebate)` (no rounding).
* P&L: `pnl = proceeds - cost - net fee`; `cost = contracts x vwap` (6 dp).

## 5. W1 rule: SF/NYC daily-high No (`paper/w1.py`, `paper/evaluation.py::evaluate_w1`)

Markets: one event per climate day (`temp-sfohigh-YYYY-MM-DD`, `temp-nychigh-YYYY-MM-DD`), several whole-degree bins (slugs like `tc-temp-nychigh-2026-11-26-gte53lt54f`; titles `"53 to 54"`, `"44 or below"`, `"53 or above"`, parsed by `weather.parse_bin`). Trade the No side only.

* **Window:** entries from 10:00 **local standard time (LST)** (SF UTC-8, NYC UTC-5, fixed offsets, no DST) of the climate day until **1 minute before close**. Close = LST midnight ending the climate day, or the market's API `endDate` if earlier (the API `endDate`, 5 AM local, is the resolution deadline, not the trading close). In winter: SF 1 PM ET to 2:59 AM ET; NYC 10 AM to 11:59 PM ET. `window_start = d0 + 10h`.
* **Input:** METAR temperature running max for the LST day. Source `https://aviationweather.gov/api/data/metar?ids=KNYC,KSFO&format=json&hours=30` (fields `icaoId`, `obsTime`, `temp` in C), converted to whole F with round-half-up like IEM's `tmpf`, kept 36 h per station; fallback IEM ASOS. Only obs with valid time `<= now - 600 s` (10-minute delay) and `>= LST day start` are used. `M = round-half-up(max)`, `T = latest usable obs`. Polled every 120 s. If the newest usable obs is older than **90 min** (`max_obs_age_min`), status is `wait_obs` (no entry).
* **Model:** `paper/w1_model.json` (counts trained 2020-01 to 2026-03-31 on IEM METAR + NWS CLI). `P(CLI high - M = e | station, int(LST hour), cooling bucket(M - T))`, buckets `d<=1 -> 0, <=4 -> 1, <=8 -> 2, else 3`; if that bucket has < 200 samples fall back to the `(station, hour)` table; `e` ranges `-4..12` with end bins absorbing the tails (`emax=12`, `emin=-4`). `p(Yes)` for a bin = sum of probabilities of outcomes `M+e` inside the bin; **floor `1/(n+1)`**; if no data `p=1`. Station key is `model_station` (`"SFO"` / `"NYC"`).
* **Entry test per bin** (all bins of the event are scored, closed/terminal ones are skipped for trading): `p(Yes) <= 1%` (`p_max=0.01`); No ask (`= 1 - best Yes bid`, from the top of book) within **[0.90, 0.97]**; `EV = (1 - p) - ask - theta x ask x (1-ask) x (1-rebate) > 0`. Among qualifying bins the **highest EV** is taken; one entry per event.
* Status values returned: `wait_obs`, `outside_window`, `no_price`, `signal`. Signals log WAIT/SKIP rows once per `(book, slug, side, action, reason-prefix)` into `signals`.
* Before entering, if the book came from the websocket it is re-fetched via REST (`rest-confirm`), the ask must still be in 90-97c, and EV is recomputed at the confirmed REST ask (`docs/FIXES.md` Quirk #2).

## 6. Rain rules R1 / R2 (`paper/rain.py`, `paper/evaluation.py::evaluate_rain`)

Contract RAINCLI (`raincli-rain-daily-YYYY-MM-DD-<station lower>`): Yes if the NWS Daily Climate Report (CLI) shows precipitation >= 0.01 in for the LST climate day; trace or missing = No. Trading closes at LST midnight (SF/LAX UTC-8, PHL/NYC UTC-5, MDW UTC-6); entries stop 1 min before; positions are held to settlement. Sides: R1 buys **Yes** (`"up"`), R2 buys **No** (`"down"`). Price band 90-97c for both.

Common gates (every evaluation): market not terminal; at least one METAR for the station since LST midnight; newest usable METAR (valid time `<= now - 600 s`) **<= 75 min old** (`max_metar_age_min`), else `wait_obs`.

**R1 Yes-lock** (all five stations; any time in the LST day; evaluated first):
1. Trigger (`r1_trigger`): in-day measurable METAR precip (P-group `Pdddd` in remarks, hundredths of an inch) lower-bound total >= `r1_min_in = 0.01` in, **counting only accumulation proven to start at/after LST midnight** (the `in_day_track` algorithm: per accumulation period between routine reports containing ` SLP`, the first ob's P is treated as pre-midnight base unless a routine report at/after midnight already started the in-day period; `P0000` = trace = `0.0001` and does not count into `in_day_track` totals per Quirk #5), **and** an RA/DZ weather code (`LIQRX`) in an ob of that accumulation period (`r1_require_liquid_wx=true`), **and** temperature at the trigger ob **>= 34F** (`r1_tmin_f`, missing temp fails).
2. Prior-day CLI gate (`r1_require_prior_cli=true`): the **prior LST day's final CLI must be published** (issued after the local midnight ending that day, and not later than now) and its precip must not be `"M"` (missing); else `skip`.
3. Yes ask (top of book) within 90-97c; `EV = (1 - 0.005) - ask - fee > 0` (`r1_p_fail = 0.5%`).
Result: `signal`, trade note `R1 <station> in-day METAR precip X in (trigger <time ET>, <F>F, RA/DZ), prior CLI Y in, EV Zc`.

**R2 dry-day No** (LAX, SFO, PHL only; `rules=["r1","r2"]`; NYC and MDW are `["r1"]` only because their calibrated `p(Yes)` 1.39% / 1.76% exceed the 1% cap). Checked only if R1 did not trigger. Cheap checks first, forecasts only when everything else passes. Each failing gate gives the status in brackets:
1. LST hour >= `r2_start_lst_hour = 12` [`outside_window`].
2. **No precip or trace in any METAR today** (`wet_any`: a P group incl. `P0000`/trace, any precip weather code `RA|DZ|SN|UP|PL|GR|GS` in the body, or a "precip began" remark like `RAB15`) [`skip`].
3. Calibrated `r2_p_model <= p_max` (LAX `0.00097`, SFO `0.00105`, PHL `0.00568`; day-level failure rates from calibration Mar 2025 - Oct 14 2026, 12:00 LST start, LAMP 0%: LAX 0/513, SFO 0/475, PHL 1/263) [`skip`].
4. **Neighbour stations dry today** (`neighbors`: LAX `KSMO,KHHR,KLGB`; SFO `KOAK,KSQL,KHWD,KSJC`; PHL `KPNE,KILG,KTTN`). At least one neighbour must have an ob today [`wait_obs`], none wet [`skip`].
5. **LAMP** (IEM MOS model `LAV`): latest run **<= 2 h old** (`lamp_max_age_h`) [`wait`]; hourly `ppo` forecasts for the rest of the day (valid after now, up to end of day + 30 min) must **cover the day** (last forecast `>= end - 30 min`, no missing) [`wait`]; **max ppo must be exactly 0%** [`skip`].
6. **NWS hourly PoP** (`api.weather.gov` `forecastHourly` for the station's lat/lon): forecast `updateTime` **<= 6 h old** (`nws_max_age_h`) [`wait`] (this gate can read "forecast 8-10 h old" in the evening and hold stations in WAIT; that is expected behavior); periods must exist [`wait`]; max PoP for the rest of the day **<= 5%** (`nws_pop_max`) [`skip`].
7. **NBM** (IEM MOS model `NBS`): run <= 12 h old and `p06` values present [`wait`]; max `p06` for 6-h periods overlapping the rest of the day **<= 5%** (`nbm_pop_max`) [`skip`].
8. No ask (`= 1 - best Yes bid`) within 90-97c; `EV = (1 - r2_p_model) - ask - fee > 0`.
Result: `signal`, note `R2 <station> dry today (METAR + N neighbours), LAMP 0% (x h old), NWS hourly max y%, NBM max z%, p(Yes)=..., EV ...`.

Rain gate status values: `closed`, `wait_obs`, `skip`, `no_price`, `wait`, `outside_window`, `signal`. A row is written to `rain_gates` whenever `(sleeve, event, rule)` status or the detail prefix changes (always on `signal`), with a JSON dump of every gate input; the same dict is stored in `trades.gates` at entry.

Backtest vs live note: the backtest's original R2 used LAMP 0% only; the live gates add METAR freshness, `wet_any`, neighbours, NBM, NWS and the 2 h LAMP age (the last two cannot be replayed historically).

## 7. Data sources and the endpoints the code actually uses

Polymarket US (live decisions):
* REST (public, GET only) base `https://gateway.polymarket.us` (host allow-list `gateway.polymarket.us`, verified via strict `urlparse` HTTPS/hostname check): `GET /v1/events?seriesId=<id>&closed=false&limit=50` (discovery; `ev.markets[]` with `slug,id,title,question,category,status,endDate,feeCoefficient`); `GET /v1/markets/<slug>/book?_=<ms>` (live book; `_` busts a ~30 s CDN cache; response `marketData{marketSlug,bids[],offers[],state}` with levels `{px:{value}|px, qty}`; state must be `MARKET_STATE_OPEN`); `GET /v1/markets/<slug>/settlement?_=<s>` (`{"settlement": 0|1}` = long/Yes payout; 404 = not yet). `RestClient` also has unused wrappers `all_series`, `search`, `market` (`/v1/series`, `/v1/search`, `/v1/market/slug/<slug>`). Rate limit `max_requests_per_sec=5`; retries 4 with exponential backoff (1 s doubling, max 60 s, jitter) on network errors, 429 and >=500; 404 raises `NotFound`.
* Websocket `wss://api.polymarket.us/v1/ws/markets` (read-only market data). Auth headers `X-PM-Access-Key` (key id), `X-PM-Timestamp` (ms), `X-PM-Signature` = base64 Ed25519 signature (PyNaCl `SigningKey`, 32-byte seed = first 32 bytes of the base64-decoded secret) of the string `<ts>GET/v1/ws/markets`. Only the websocket uses the credentials; no SDK is used.

Weather inputs (all read-only GET):
* METAR/SPECI: `https://aviationweather.gov/api/data/metar?ids=<csv>&format=json&hours=30` (primary; `icaoId`, `obsTime`, `temp`, `rawOb`); fallback `https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py` (`data=tmpf` [+`metar`], `report_type=3&4`, `tz=Etc/UTC`, `format=onlycomma`, last 30 h). Two independent pollers (W1 temps for KSFO/KNYC; rain raw METAR for the 5 rain stations + all neighbours), each every 120 s, both with a 600 s lag.
* CLI (official climate report): `https://mesonet.agron.iastate.edu/json/cli.py?station=<K...>&year=<YYYY>` (`results[].valid,high,precip,product`; product id `YYYYMMDDHHMM-...` = issuance time UTC); fallback `https://api.weather.gov/products/types/CLI/locations/<SFO|NYC|LAX|PHL|MDW>` then `/products/<id>` (parses `CLIMATE SUMMARY FOR <MONTH> <D> <YYYY>`, `MAXIMUM`, `PRECIPITATION (IN)`). A report counts as the *final* for day D only if issued at/after the local midnight ending D (tz of the sleeve) and not in the future. Cache poll 300 s (weather) / 900 s (rain). A changed high logs `CLI high CHANGED for <st> <day>: a -> b (<product>)`. Weather CLI is used only after the close, for the provisional-loss/halt check; rain CLI is used for the R1 prior-day gate and the provisional check.
* LAMP/NBM: `https://mesonet.agron.iastate.edu/api/1/mos.json?station=<K...>&model=LAV|NBS` (latest `runtime_utc`; `ppo` hourly for LAV, `p06` for NBS; `ftime_utc`), cached 600 s.
* NWS hourly: `https://api.weather.gov/points/<lat>,<lon>` -> `properties.forecastHourly` (cached per station), then GET it (`Accept: application/geo+json`): `properties.updateTime`, `periods[].probabilityOfPrecipitation.value`; cached 600 s.
* User-Agents: `pmus-paper-bot/1.0` (gateway), `pmus-paper-bot/3.0|3.1|3.2` (weather feeds).

## 8. Engine loop (`engine.step/run`)

`run_paper.py` -> `cmd_run`: setup logging; check optional `TransitionGuard.refuse_startup()`; acquire `InstanceLock` (`data/bot.lock`, `msvcrt.locking` on Windows / `fcntl.flock` on POSIX); if heartbeat file was > 600 s stale at start post the restart message; `Engine.run` loop until STOP; supervisor wrapper catches any exception -> `record_error("main")`, sleep with backoff 5 s doubling to 300 s, re-enters.

Each `step()` runs these, each in its own try/except (`record_error(name, exc)`), in order:
1. `discovery` when `need_discovery()`: every `discovery_interval_sec=300`, or every >= 60 s while any active sleeve has no unexpired market.
2. `stream.set_desired(desired_stream)`: slugs of non-terminal markets of active sleeves inside (or within `pre_window_subscribe_sec=180` before) their entry window.
3. `entries`: if `transition_guard.blocks_entries(now)` is false, `evaluate_entries(now)`.
4. `settle(now)`.
5. `check_month_end(now)` (withdrawals).
6. `check_reports(now)` (daily/weekly).
7. `heartbeat(now)` (every 60 s heartbeat file+log line; every 300 s equity snapshot).
Sleep `active_tick_sec=3` if any non-terminal market is inside its entry window, else `idle_tick_sec=15`. The loop exits cleanly (log `STOP flag found`) when `data/STOP` exists, or after `--minutes` in foreground mode.

`discover()`: for each active sleeve and series id, fetch events once per series per pass (limit 50, no pagination); for each market apply the rain-station filter and `allowed()`; compute `window_end = min(LST midnight ending the climate day, endDate)` and `window_start = LST day start + entry_start_lst_hour x 3600`; upsert `markets` (status, window, title, `fee_coef` updated on conflict); any stored market of a listed sleeve that is missing from the open listing and not terminal is marked `MARKET_STATUS_CLOSED` ("no longer listed as open"). Terminal statuses: `RESOLVED`, `SETTLED`, `CLOSED`, `EXPIRED`, `CANCELLED`, `VOIDED`. `_load_markets` keeps markets with `window_end` within the last 6 h.

Book access `get_book(slug)`: websocket book if connected+subscribed, else REST (`rest_book_poll_sec=5` cache). A book whose `state != MARKET_STATE_OPEN` marks its market closed. A WAIT/SKIP reason is logged once per key.

### Websocket (`paper/ws.py`)
Background thread with its own asyncio loop; only connects while something is desired. `connect(url, additional_headers, open_timeout=20, ping_interval=20, ping_timeout=20, max_size=8 MiB, close_timeout=5)`. On (re)subscribe: unsubscribe old request ids, then for chunks of 100 slugs send two subscribes (`SUBSCRIPTION_TYPE_MARKET_DATA` and `SUBSCRIPTION_TYPE_TRADE`) with `responsesDebounced: true`; log `websocket subscribed to N market(s): ...`. Messages: `heartbeat` ignored; `error` logged; `marketData` -> full-snapshot book (Yes book); `trade` -> `deque(500)` of `(ts, price, qty)`. Failure/idle handling: no message for 120 s -> `ConnectionError`; nothing desired for > 300 s -> close (`websocket idle; closing until a market enters its window`); no subscriptions and no message for 60 s -> close (`websocket idle (nothing in an entry window); closing`); reconnect backoff 2 s doubling to 300 s + jitter; `consecutive_failures >= 5` (reset on first data message) raises the Slack alert `"websocket keeps failing ... Falling back to REST polling"` (cooldown 60 min). Without credentials the stream is disabled and REST polling is used (`ws=off`).

## 9. Order book, sizing and fills (`pricing.py`, `paper/execution.py::try_enter`)

* `Book` is the LONG (Yes) book. Buy Yes = lift offers; buy No = hit Yes bids: No asks `= 1 - Yes bid px` (4 dp), No bids `= 1 - Yes offer px`. Levels need `qty > 0` and `0 < px < 1`.
* `try_enter`: `eq = cash + open_cost`; `avail = cents(cash - 0.10 x eq)`; `stake = alloc x eq` reduced to cap room; `budget = min(stake, avail)`; skip (`SKIP: insufficient free cash: budget $x`) if `budget < best_ask`; `contracts = floor(budget / best_ask)`; walk asks up to `max_price` (whole contracts, VWAP); reduce contracts until `cents(contracts x vwap) + net fee <= avail` and `contracts x vwap + net fee <= budget` (net fee included in budget check per `docs/FIXES.md` Quirk #6); reject `no executable depth within price limit` or `VWAP outside range`. Fills are simulated against displayed depth only (taker, no slippage model beyond walking the book).
* Insert `trades` row (status `OPEN`), set `book.W.cash -= cost + net fee`, log a signal `ENTER`, post the BUY Slack message (section 14).

## 10. Settlement, halts, withdrawals

* **Settlement (`settle`):** for each `OPEN` trade with `now >= window_end + 20 s`, every `settlement_poll_sec=120` per trade, `GET /v1/markets/<slug>/settlement` (Polymarket's official result, **not** the CLI). `payout = s` for Yes (`"up"`) else `1 - s`; `proceeds = contracts x payout`; `pnl = proceeds - cost - fee`; `won = payout >= 0.999`; update trade (status `SETTLED`, `settle_ts`, `settlement`, `payout`, `proceeds`, `pnl`), insert `settlements`, `cash += proceeds`, update peak total; post WIN/LOSS message; on a loss insert `halts` + halt message. If still unsettled 48 h after close: one alert (cooldown 60 min) `"still has no official settlement 48h after close. Still polling."` (the poll continues).
* **Provisional check (`_provisional`)** while the official settlement is missing: weather -> final CLI high inside the held No bin = `LOSS`; rain -> final CLI precip decides (Yes wins iff `>= 0.01` in). Writes `trades.provisional` = `LOSS`/`WIN` once (not re-evaluated); a `LOSS` triggers the halt immediately (`provisional, official <station> high now N F (<product>)` / `... CLI precip X in (<product>)`). Provisional status never changes cash.
* **Halt (`halt`):** inserts `halts(book, et_date, ts, trade_id, reason)` once per `(book, ET date, trade id)`; posts `:octagonal_sign: [Book W] PAPER loss on trade #N (reason). No new entries for the rest of <Dow Mon DD> ET; normal size resumes tomorrow.` `halted(book, now)` = any `halts` row for today's ET date. While halted each pending event logs a SKIP `daily_halt: <reason>`.
* **Month-end withdrawal (`check_month_end`/`withdraw`):** first step after the ET month changes vs `book.W.last_withdraw_month`. `tv = cents(equity + withdrawn)`; `new_profit = cents(max(0, tv - hwm))`; `desired = cents(new_profit x 0.50)`; `free = cash - 0.10 x equity`; `amount = cents(min(free / 0.90, cash, desired))` if `free > 0` and `desired > 0` else `0`; `capped=1` if `desired >= 0.01 and amount < desired`; if `amount >= 0.01`: inside `DB.state_txn()` update `cash -= amount`, `withdrawn += amount`, and append an `auto_withdrawal` row to `cash_flows` (`profit_part = amount`, `capital_part = 0`, `cash_after = cash_after`; zero-amount months get no `cash_flows` row); the HWM ratchets up to `max(hwm_now, tv_after)` inside `DB.state_txn()` if higher; insert `withdrawals`; post message; set `last_withdraw_month = current month`.

### External cash flows: deposits and manual withdrawals (`paper/accounting.py`, `run_paper.py`)

* **Rule:** all external cash flows (deposits and manual withdrawals) must go through `paper/accounting.py` (`deposit`, `withdraw_manual`, `withdraw_to`), never by editing `cash` in `state` by hand.
* **Ledger table (`cash_flows`) and `book.<id>.contributed` state key:**
  * `cash_flows(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, book TEXT, type TEXT CHECK(type IN ('deposit', 'manual_withdrawal', 'auto_withdrawal')), amount REAL, profit_part REAL, capital_part REAL, cash_after REAL, note TEXT)` is created via `CREATE TABLE IF NOT EXISTS` in `paper/db.py` (`schema_version` stays `3`).
  * `amount` is always positive (`>= 0.01`); direction comes from `type`, with `profit_part + capital_part = amount` and `cash_after` equal to book cash immediately after the flow inside the same transaction.
    * `deposit`: `profit_part = 0`, `capital_part = amount`.
    * `manual_withdrawal`: split profit-first then capital as defined below.
    * `auto_withdrawal`: `profit_part = amount`, `capital_part = 0` (written inside `withdraw()`'s `state_txn()` only when `amount >= 0.01`; zero-amount months stay in `withdrawals` only).
  * `book.<id>.contributed` stores current contributed capital (defaulting to `book.<id>.start_equity` when missing via `accounting.contributed(db, book, default)`). `accounting.cash_flow_summary(db, book)` returns `{deposits_total, manual_withdrawals_total, manual_profit_total, manual_capital_total, auto_withdrawals_total, net_deposits, contributed, n_flows}`, where `net_deposits = deposits_total - manual_capital_total` and `n_flows` counts `deposit` and `manual_withdrawal` rows.
* **Accounting formulas (all reads, including open cost via `tx.query()`, and writes in ONE `BEGIN IMMEDIATE` `DB.state_txn()`):**
  * `equity = cash + open_cost`; `total_value = equity + withdrawn`; unharvested profit `H = max(0, equity - contributed)` (already-withdrawn profit sits inside `withdrawn` and is not harvestable again).
  * **Deposit `D`:** `cash += D`, `contributed += D`, `hwm += D`, `peak_total += D` (rounded to 6 dp). Lifting `hwm` and `peak_total` by `D` keeps `total_value - hwm` and dollar drawdown (`peak_total - total_value`) unchanged, so deposits are never counted as profit or skimmed at month end. Stakes scale automatically with `equity`.
  * **Manual withdrawal `A` (`withdraw_manual`):** `profit_part pp = min(A, H)`, `capital_part cp = A - pp`.
    * **Profit part `pp`:** `cash -= pp`, `withdrawn += pp`. `total_value` and `peak_total` are unchanged (no P&L change, no drawdown). `hwm` consumes this period's unpaid profit first: `hwm += min(pp, max(0, total_value - hwm))`, so the next monthly 50% split does not double-skim profit already harvested by hand; retained profit already below `hwm` leaves `hwm` unchanged.
    * **Capital part `cp`:** `cash -= cp`, `contributed -= cp`, `hwm -= cp`, `peak_total -= cp` (with `hwm`, `peak_total`, and `contributed` clamped at `>= 0`). `total_value` drops by `cp`, keeping dollar drawdown (`peak_total - total_value`) unchanged.
  * **Withdraw to target balance (`withdraw_to`):** reads `equity = cash + open_cost` inside `state_txn()`, computes `A = cents(equity - BALANCE)`, refuses if `BALANCE >= equity` (`"equity is already $X, nothing to withdraw"`), and applies the same split and guards.
* **Guards and limits:**
  * Amounts and target balances are parsed with `Decimal`, must be finite and positive, are rounded with banker's rounding (`cents()` / `ROUND_HALF_EVEN`), must be `>= 0.01`, and are capped at `MAX_CASH_FLOW_USD = 1_000_000.0` (with `MAX_DEPOSIT_USD` kept as an alias).
  * Manual withdrawals require `A <= cash` and post-withdrawal `cash_after >= cash_buffer_pct * equity_after` where `equity_after = equity - A` and `cash_buffer_pct` comes from `BookCfg` (`0.10`). Maximum withdrawable is `a_max = min(cash, (cash - buf * equity) / (1 - buf))`, floored at `0` and to cents (`accounting.max_withdrawable(db, book_cfg)`). Any guard violation raises `ValueError` with a one-line message reporting `a_max` (and lowest reachable balance for `withdraw_to`) and writes nothing.
* **Allowed states and logging:** deposits and manual withdrawals are permitted while the book is halted (a halt only pauses new entries for the rest of the ET day) and while positions are open (subject to guards), and can run while the bot is active (SQLite WAL + 30 s busy timeout + `BEGIN IMMEDIATE`). Each records one INFO line on `paper.engine` and never posts to Slack.
* **Return definition and reporting:** reports (`paper/reports.py`) and `--status` compute return on contributed capital as `total_value / contributed - 1` (a simple return on contributed capital, not a time-weighted return) read from the DB, not the heartbeat. When `n_flows == 0`, report and `--status` outputs are byte-identical to baseline. When `n_flows > 0`, daily/weekly text adds `Cash flows to date: deposits $A, manual withdrawals $B (profit $P, capital $C), contributed capital $K`, weekly markdown adds a `### Cash flows` table (ET date, type, amount, profit part, capital part, cash after, note; auto withdrawals keep their existing table), and `--status` appends a `Cash flows:` summary line right after the Book line.

## 11. Database (`data/paper.db`, SQLite WAL, `schema_version = 3`)

Created by `paper/db.py` (`CREATE TABLE IF NOT EXISTS` + ALTER-added columns; always select by column name, not position). `PRAGMA journal_mode=WAL`; connection `check_same_thread=False, timeout=30`, one `threading.Lock`; state values are JSON-encoded (e.g. `"2026-11"` is stored with quotes). DB refuses to open a DB whose `schema_version` is not 3.

* `state(key PK, value)` keys: `book.W.cash`, `book.W.withdrawn`, `book.W.hwm`, `book.W.peak_total`, `book.W.start_ts`, `book.W.start_equity`, `book.W.contributed` (written on first deposit or manual withdrawal; defaults to `start_equity`), `book.W.last_withdraw_month`, `last_daily` (ET date of last daily post), `last_weekly`, `schema_version`.
* `markets(slug PK, sleeve, series_id, event_slug, market_id, question, title, category, window_start, window_end, status, first_seen, last_seen, fee_coef)`; index `ix_markets_sleeve(sleeve, window_end)`.
* `signals(id PK AI, book, ts, sleeve, slug, side, best_ask, best_bid, vwap, contracts, action [ENTER|WAIT|SKIP], reason, book_source)`.
* `trades(id PK AI, book, sleeve, slug, event_slug, question, title, side [up|down], side_label [Yes|No], entry_ts, window_end, contracts, vwap, best_ask, best_bid, mid, spread, cost, fee (net after rebate), fee_gross, levels (JSON [[px,qty],...]), stake, equity_at_entry, book_source [ws|rest|rest-confirm], official_high, cli_product, cli_issued, status [OPEN|SETTLED] default OPEN, provisional [LOSS|WIN|NULL], settle_ts, settlement, payout, proceeds, pnl, fee_coef, p_model, model_note, gates (JSON, rain only))`; index `ix_trades_book_status(book, status)`. `official_high`/`cli_product`/`cli_issued` are legacy columns intentionally preserved for schema v3 compatibility.
* `settlements(id, book, trade_id, slug, ts, settlement_long, payout_per_contract, proceeds, pnl, won)`.
* `halts(id, book, et_date, ts, trade_id, reason)`.
* `equity_snapshots(book, ts, cash, open_cost, equity, withdrawn, total_value, peak_total, drawdown, open_positions, ws_connected, requests)` every 300 s.
* `withdrawals(id, book, ts, month, total_value, hwm_before, new_profit, amount, capped, cash_after, note)`.
* `rain_gates(id, ts, sleeve, event_slug, rule, status, detail, gates JSON)`.
* `cash_flows(id PK AI, ts, book, type [deposit|manual_withdrawal|auto_withdrawal], amount, profit_part, capital_part, cash_after, note)`.

## 12. Files the bot writes (relative to the project folder)

`data/paper.db` (plus `-wal`, `-shm`), `data/heartbeat.json`, `data/bot.lock` (zero-byte lock), `data/STOP` (flag), `data/watchdog_state.json` (`last_alert`), `logs/bot.log` (RotatingFileHandler 2,000,000 bytes x 5 backups, format `%(asctime)s %(levelname)s %(name)s: %(message)s`, redaction), `reports/weekly_YYYY-MM-DD.md` + `reports/trades_YYYY-MM-DD.csv`. Folders are created at import of `paper.config`.

## 13. Heartbeat contracts

1. **Log line** (every 60 s, logger `paper.engine`), exact template from `paper/telemetry.py::heartbeat`:
   `heartbeat book W: equity=$50.27 cash=$50.27 total=$50.27 open=0 | metar KSFO=64F KNYC=57F | rain KLAX:0.00in/dry:wait KSFO:0.00in/dry:wait KPHL:0.11in/wet:no_price KNYC:0.23in/wet:no_price KMDW:0.32in/wet:no_price | ws=up subs=17 markets=51 reqs=12`
   * book part per book: `book <id>: equity=$%.2f cash=$%.2f total=$%.2f open=<n>` + ` HALTED` when halted (multiple books joined by ` | `).
   * `metar <ST>=<running max>F ...` (or `<ST>=n/a` when `running_max_f` is `None` per `docs/FIXES.md` Quirk #3; `-` if empty), `rain <ST>:<in-day in>in/<wet|dry>:<status> ...` (`OFF` when rain disabled; `-` if none), `ws=up|down|off`, `subs=<n>`, `markets=<n tracked>`, `reqs=<REST request count since start>`.
   * `<status>` is `holding #<id> <Yes|No>` if a trade is open for that sleeve, else the last rain status within 15 min for today (`idle` otherwise).
2. **`data/heartbeat.json`** (atomic write via `.tmp` + `os.replace`): `ts` (unix), `pid`, `books{W{name,equity,cash,withdrawn,total_value,open_positions,split,halted}}`, `metar{KSFO,KNYC{lst_day,running_max_f,last_f,n_obs,last_obs_utc,source}}`, `rain_enabled`, `rain{rain_lax..rain_mdw{station,rules,lst_day,lst_hr,metar_age_min,in_day_precip_in,wet_today,status,detail}}`, `ws_connected`, `ws_enabled`, `ws_subscribed[]`, `markets_tracked`, `rest_requests`. When any book has `n_flows > 0` or `auto_withdrawals_total > 0`, a top-level `cash_flows` object is also emitted (`{book_id: {contributed, net_deposits, deposits_total, manual_withdrawals_total, manual_profit_total, manual_capital_total, auto_withdrawals_total}}`, rounded to 4 decimal places); existing `books` entries are never altered.
3. Staleness: watchdog threshold 10 min (`watchdog_stale_min`); `run_paper.py --status` reports `RUNNING` if the heartbeat is `< 180 s` old.
4. Notable log lines: `websocket connected|disconnected|error (n in a row): ...|subscribed to N market(s)|idle...`, `CLI high CHANGED ...`, `refusing market ...`, `signal book W <sleeve> <event> - ask=... -> WAIT|SKIP (<reason>)`, `trade #N provisional LOSS|WIN: ...`, `error in <where>: <ExcType>` (with traceback), `ALERT ...`, `watchdog: heartbeat stale ...`.

## 14. Slack messages (bot webhook; `paper/slack.py`) - exact formats

Post = `POST $SLACK_WEBHOOK_URL {"text": ..., "username": _SLACK_USERNAME}`; failure logs a warning and returns `False`. Not configured or dry-run -> `[slack not configured; local only]` / `[slack dry-run]` info log.
* Start (fresh book only): `:rocket: Paper bot v3 started with a fresh $<start> paper book (PAPER ONLY, no real orders). Split: SF high 20%, NYC high 20%, rain 10% per city, at least 10% cash. Highs: No only, 90-97¢, model + METAR running max. Rain: R1 Yes-lock / R2 dry-day No. Same-day halt after a loss; half-HWM monthly withdrawals.` (trailing stale sentence removed in `docs/FIXES.md` Quirk #7).
* Restart after gap: `:arrows_counterclockwise: Paper bot restarted after <N> min without a heartbeat (PC asleep/off or crash).` (only when the previous heartbeat was `> 600 s` old).
* Entry: `:large_green_circle: [Book W] PAPER BUY #<id> <sleeve label> (<event slug>): <No on 53-54F | Yes (R1 Yes-lock) <title> | No (R2 dry-day No) <title>> <n> @ <vwap*100:.1f>¢ ($<cost> + $<net fee> fee, θ <theta>); <model_note>, <min> min to close <Dow Mon D H:MM AM/PM ET>[ (partial: wanted X, got Y <= 97c)][ (open-risk cap 55%)]`
* Settlement: `:white_check_mark:|:x: [Book W] PAPER WIN|LOSS #<id> <sleeve label>: <No on 53-54F|Yes|No> <n> @ <vwap*100:.1f>¢ -> paid $<payout:.2f>/contract, P&L $+0.27. Book equity $<eq>, total $<tv>`
* Halt: see section 10. Withdrawal: `:moneybag: [Book W] PAPER month-end withdrawal for <YYYY-MM>: $<amt> (new profit above HWM $<x>; <note>). Withdrawn to date $<w>, equity $<eq>`.
* Alerts: `:rotating_light: Paper bot hit <n> errors in the last 10 min (latest in <where>: <Exc>). Check logs\bot.log.` (>= 5 errors in 10 min; cooldown 60 min per alert kind); `:warning: Polymarket US websocket keeps failing (...)`; `:warning: Paper trade #<id> (<slug>) still has no official settlement 48h after close. Still polling.`; watchdog: `:warning: Paper bot heartbeat is stale (<missing|N min old>). Watchdog tried to restart it[ (hung process <pids> stopped)].` (max 1 per 2 h).
* Daily summary (first loop at/after 20:00 ET each ET date, `last_daily`): `*Polymarket US paper bot: daily summary <Dow Mon DD>* (PAPER ONLY)` then per book `*Book W: <name>* (<split>)`, `Today: N entered, N settled (xW / yL), realized $x[ · HALTED today (reason)]`, `Equity $x (cash $y) · withdrawn $z · total $t (+x.x%) · drawdown d%`, `Sleeves (today / since start, W-L): <sleeve> $a / $b (w-l); ...`, `Open: none|` + bullet lines `• #id sleeve: Yes|No <title> n @ v¢ ($cost), closes <ET>[ [provisional X]]`, then the rain line `Rain sleeves: ON (series 582 RAINCLI: LAX/SFO/PHL R1+R2, NYC/Midway R1 only; no Miami; 10% per city)`.
* Weekly summary (Thursday `weekly_weekday=3`, from 20:00 ET, `last_weekly`): `*Polymarket US paper bot: weekly summary <Dow Mon DD>*` + per book `*Book W*: week N settled xW-yL $p · since start aW-bL (nn.n% win) · equity $e · total $t (+x%) · drawdown d%` + `   sleeves W-L: name w-l, ...` + rain line + `bt.backtest_note` (config `[backtest].backtest_note`) + `_Report file: reports\weekly_YYYY-MM-DD.md_`.

## 15. Reports

`paper/reports.py::weekly_report` writes `reports/weekly_<ET date>.md` (strategy blurb, rain line, per book split, running-since, equity/withdrawn/total/drawdown/peak, per-sleeve table Alloc/Settled/W-L/Loss rate/Realized P&L, entries this week, avg slippage VWAP-vs-mid in cents, halts this week, withdrawals table or `"none yet"`, open positions, `"Backtest context"`) and `reports/trades_<date>.csv` (all columns of `trades` + `entry_time_et`, `settle_time_et`). `config.toml [backtest].backtest_note` carries the backtest headline text.

## 16. Watchdog, auto-start, STOP file

* **Optional Windows Task Scheduler tasks (`scripts/`):**
  * `PolymarketPaperBot`: logon trigger for the current Windows user, hidden `pythonw.exe` running `run_paper.py`, working dir `<project folder>`, interactive token, limited run level, no battery restrictions, unlimited execution time, `MultipleInstances IgnoreNew`, restart on failure every 1 min up to 999 times, start when available, below-normal priority (7).
  * `PolymarketPaperBotWatchdog`: repeats every 15 min indefinitely, 5 min execution limit, `IgnoreNew`, runs `pythonw.exe check_heartbeat.py`.
  * `scripts/install_task.ps1 [-ProjectDir]` registers both, deletes `data/STOP`, and starts the bot task; `uninstall_task.ps1` stops and unregisters; `start_bot.ps1` deletes STOP and starts the task; `stop_bot.ps1` creates `data/STOP`, waits up to 40 s for the heartbeat PID to exit, force-kills any lingering `python*` process, and stops the task; `status.ps1` prints task states, `run_paper.py --status`, and the last 15 log lines; `set_rain.ps1 on|off` toggles `rain_enabled` and restarts. Task names `PolymarketPaperBot` / `PolymarketPaperBotWatchdog` are configured in `check_heartbeat.py` and `scripts/*.ps1`.
* **Watchdog (`check_heartbeat.py`, Windows only):** exits if `data/STOP` exists; returns if the heartbeat age is `< watchdog_stale_min` (10 min; missing or unparseable counts as stale). Otherwise checks running processes for `<project folder>/run_paper.py` via PowerShell CIM (including creation time so freshly started processes younger than `stale_after` are not treated as hung). If a hung process older than `stale_after` is found, ends the task via `schtasks /End`, waits up to 20 s, force-terminates remaining matched PIDs via `taskkill /PID <pid> /T /F`, and restarts the task via `schtasks /Run` with a 2 h Slack alert cooldown (`data/watchdog_state.json`). See `docs/FIXES.md` Quirk #11.
* **Single instance:** `InstanceLock` on `data/bot.lock` in the project's own folder (`msvcrt` on Windows, `fcntl` on POSIX). A second process in the *same folder* exits (`"another bot instance is already running; exiting"`). Different folders have independent locks and DBs (for Windows migrations, `[transition]` in `config.toml` provides an optional cross-folder guard).

## 17. Safety guard (`FORBIDDEN_PATH_PARTS`)

`paper/rest.py`: `ALLOWED_HOSTS = ("gateway.polymarket.us",)` (constructor validates HTTPS scheme, exact hostname, and no userinfo via `urlparse`) and `FORBIDDEN_PATH_PARTS = ("/orders", "/order", "/rfqs", "/combos", "/portfolio", "/account")`; any `get()` path containing one of them raises `PermissionError("Paper bot refuses to call <path>")`. The client has no post/put/delete methods. Keep this guard, keep GET-only, and keep `paper/live_stub.py` raising.

## 18. CLI of the entry point (`run_paper.py`)

* `pythonw run_paper.py` (background on Windows) / `python run_paper.py` (foreground)
* `--minutes N`: foreground run for N minutes with console logging
* `--discover [--any-time]`: dry run with a throwaway DB, no websocket; prints per-sleeve events, entry windows (ET), METAR running max, per-bin `p(Yes)`/EV, rain gates, and verdict
* `--status`: prints heartbeat, STOP flag, books (plus DB `Cash flows:` summary line right after the Book line when `n_flows > 0`), open trades, and last 6 settled trades
* `--report daily|weekly [--post]`: prints summary and optionally posts to Slack (weekly also writes `reports/weekly_*.md` and `reports/trades_*.csv`)
* `--deposit AMOUNT [--note TEXT] [--book ID] [--yes]`: records an atomic cash deposit for a configured book (prompts for `yes` unless `--yes` is passed; mutually exclusive with `--withdraw` and `--withdraw-to`; cannot be combined with `--minutes`, `--discover`, `--status`, or `--report`)
* `--withdraw AMOUNT [--note TEXT] [--book ID] [--yes]`: records an atomic manual cash withdrawal (profit first, then capital; subject to cash floor guard; prints split and before/after balances on prompt unless `--yes`)
* `--withdraw-to BALANCE [--note TEXT] [--book ID] [--yes]`: withdraws cash to bring book equity down to `BALANCE` USD (subject to cash floor guard; prompts with split and before/after balances unless `--yes`)
* Diagnostics in `tools/`: `tools/ws_diag.py <slug>` compares a websocket book with REST (prints no secrets); `tools/inspect_paper_once.py` is a read-only state dump using paths relative to the repo root.

## 19. Current state

(Omitted from the public copy: operator specific.)

## 20. Backtest (methodology and headline)

Historical replay used Polymarket US prices from Apr 29 - Nov 25 2026 (daily high weather) and Oct 16 - Nov 25 2026 (rain), for the weather-only book with the 55% open-cost cap and live rain gates:

| Metric | Value |
|---|---|
| In-sample end total value | **$177.35** ($113.67 equity + $63.68 withdrawn) from $50 |
| Trades | 176 fills, 176 wins: SF high 74 (+$58.09), NYC high 72 (+$52.66), rain 30 (+$16.60: LAX 11, SFO 8, PHL 10, NYC 1, MDW 0) |
| Worst stress end value | **$94.84** (3 high-temp losses + 1 rain loss, spread out); late-path stress $121.38 |
| Max drawdown (main stress) | **27.9%** (in-sample 0.09%); lowest stress point $40.35 |
| Central case (0.5% / 0.11% forced loss rates), spread / late | $140.85 / $139.55 |
| Stress rates | high-temp 2.1%, rain 0.433% (central 0.111%) |
| Cap | 55%: 0 blocked, 1 reduced (SF high), max open cost $52.80 = 52.8% of equity |
| Vs LAMP-only R2 baseline | $177.78 -> $177.35 (-$0.43); the NBM gate removed one PHL R2 fill (11/9) |
| Gates not replayable | NWS hourly <= 5% (no historical archive) and LAMP run <= 2 h (archive 6-hourly); pessimistic stand-ins: $175.28 in-sample / $93.47 worst stress |
| `raincli-` only cut | $173.63 / $94.23 (5 of 30 backtest rain fills are legacy `rainc-`, which the live bot never trades) |
| Caveats | Top-of-book price history (order-book depth unknown); ~45 rain days / 30 trades with zero losses (demonstrates gate selectivity, not long-run tail safety) |

See `docs/TESTING.md` for how the optional `tools/backtest_parity.py` harness reproduces these checks when external backtest archives are provided under `data/backtest_inputs/`.

## 21. Dashboard canvas

(Omitted from the public copy: operator specific.)

## 22. Known benign alerts

* Websocket idle timeouts and 1001 (going away) rotations: `websocket disconnected` then `connected` within seconds/minutes; idle close when nothing is in an entry window.
* `CLI high CHANGED for <station> <day>: a -> b (<product>)` (IEM revises the CLI after first issuance).
* Short DNS/connection blips (`GET ... failed (ConnectionError); retry in ...`) that recover automatically; `AWC METAR fetch failed ... falling back to IEM ASOS`.
* Bot restart after host power/sleep events (the Slack message `"restarted after N min without a heartbeat"` is expected after a gap > 10 min).
* R2 `wait: NWS hourly forecast N h old` / `LAMP run ... h old` / `no neighbour METARs` (gates not yet satisfiable), R1 `no_price` (`"Yes ask None not in 90-97c"`) on wet days: these are normal WAIT states, not errors.
* Real issues to investigate: heartbeat stale > 10 min with no recovery, multiple bot processes running for the same folder, unexpected `data/STOP` flag, error-burst alert, websocket failing >= 5 times in a row, any compliance refusal or unexpected market, a LOSS/halt, or an unsettled trade > 48 h after close.

---

## 23. Code vs. notes: discrepancies (the code is the live behavior)

| # | Common assumption | What the code actually does |
|---|---|---|
| D1 | R1 = "Yes at 90-97c once METAR shows >= 0.01 in after LST midnight, with METAR <= 75 min and prior-day CLI published." | Also required: an **RA/DZ weather code** in the accumulation period (`r1_require_liquid_wx`), temperature **>= 34F** at the trigger ob (`r1_tmin_f`), and **EV > 0 with p(fail) 0.5%**. "Prior-day CLI published" means the **final** CLI issued after the local midnight ending that day (not just any CLI) and not `"M"`. "After LST midnight" uses the `in_day_track` accumulation algorithm (section 6), not a raw sum of P groups. |
| D2 | "Settlement via CLI." | Official settlement comes from Polymarket US `GET /v1/markets/<slug>/settlement`. The CLI is used only for (a) the provisional-loss/halt check before the official result posts and (b) the R1 prior-day gate. A trade is never settled from CLI data. |
| D3 | R2 gate list (no precip/trace, LAMP 0% <= 2 h, NWS <= 5% <= 6 h, NBM p06 <= 5%, neighbours dry). | Same, plus: `r2_p_model <= p_max`, at least one neighbour ob must exist, the LAMP forecast must **cover the rest of the day** (to `end - 30 min`, no missing values), NBM run <= 12 h old and non-empty, NWS periods must exist. "Wet" uses `wet_any` (P group incl. trace, precip code `RA/DZ/SN/UP/PL/GR/GS`, or `"precip began"` remark). LAMP must be exactly 0%. |
| D4 | "Deleted trade IDs are reused." | `trades.id` uses SQLite `AUTOINCREMENT`, so IDs increase monotonically and deleted IDs are never reused. As a guard against manual renumbering or a reset of `sqlite_sequence` (which caused the Dec 6 2026 NYC trade to reuse #2), `DB.insert_trade()` also keeps a persisted high-water mark in `PRAGMA user_version`, raises the counter to `max(high-water mark, sqlite_sequence, MAX(trades.id), settlements/halts trade_id)` before every insert, and the same sync runs at startup. |
| D5 | Fees: "0.095 fallback, 0.11 for rain." | `theta` is each market's own `feeCoefficient`; both weather highs and rain markets have published `0.11`. `0.095` is only the fallback when a market omits `feeCoefficient`. |
| D6 | "70% rebate." | Applies only while the ET entry date <= `rebate_until = 2026-12-31`; from `2027-01-01` onward the code charges the full unrebated fee in both `taker_fee()` and entry EV (`docs/FIXES.md` Quirk #1). |
| D7 | "15% unallocated cash reserve." | Allocations sum to 90% (`20 + 20 + 5x10`). Effective limits are the 10% cash floor (applied at entry) and the shared 55% open-cost cap, so at least 45% of equity stays uncommitted. |
| D8 | "Legacy non-weather strings / keyword guard." | The stale `"Oil/gas strategy retired (compliance)."` startup Slack sentence was removed (`docs/FIXES.md` Quirk #7), and crypto terms (`btc|bitcoin|crypto|ethereum|eth`) were added to `FORBIDDEN` (`docs/FIXES.md` Quirk #8). |
| D9 | `.env.example` variable names and requirements files. | Only 3 variables are read by the bot (`POLYMARKET_US_KEY_ID`, `POLYMARKET_US_SECRET_KEY`, `SLACK_WEBHOOK_URL`), plus `LIVE_TRADING` in `paper/live_stub.py`. `requirements-paper.txt` (5 packages) is the runtime dependency list. |
| D10 | (Omitted: operator specific.) | (Omitted: operator specific.) |
| D11 | (Omitted: operator specific.) | (Omitted: operator specific.) |
| D12 | Watchdog "restarts it if the heartbeat is stale." | In the baseline code, `IgnoreNew` prevented restarting a hung-but-alive process; this was fixed in `check_heartbeat.py` (`docs/FIXES.md` Quirk #11) to detect hung processes older than `stale_after`, stop them, and restart the task. |
| D13 | Halt "for the rest of the ET day after any loss." | Keyed by the ET date when the loss is *detected* (provisional or official), not the trade's entry date; e.g., an 8 AM official loss on yesterday's trade blocks all of today. Cash-floor 10% is enforced only when sizing an entry. |
| D14 | (Omitted: operator specific.) | (Omitted: operator specific.) |
| D15 | (Omitted: operator specific.) | (Omitted: operator specific.) |

## 24. Cutover requirements

(Omitted from the public copy: operator specific.)

## 25. Acceptance tests

Core offline and parity checks (see `docs/TESTING.md`):
* `tests/test_offline.py`, `tests/test_rain.py`, `tests/test_transition_guard.py`, `tests/test_fixes.py`, and `tests/test_parity.py` (16 golden-master scenarios) all pass offline with `SLACK_WEBHOOK_URL` unset.
* Fee math: 7 contracts at `0.96`, `theta = 0.11` -> gross `$0.03`, net `$0.009` (while within `rebate_until`).
* W1 model: NYC, `2026-11-26`, LST hour `14.08`, `M=44`, `T=42`, bin `53 to 54` -> `p(Yes) = 0.003915`, EV `3.48c` at ask `0.96`.
* Rain: `rain_gates` rows and `trades.gates` JSON shapes; R1 triggers with in-day totals `>= 0.01` in (liquid wx, `>= 34F`, prior final CLI present).
* Backtest parity (optional when `data/backtest_inputs/` is present): 176 historical fills verified against reference outputs via `tools/backtest_parity.py`.
* Config validation negative tests: banned series id, Miami station (`KMIA`), rain sleeve > 10%, cash buffer < 10%, `live_trading=true`, and forbidden paths in `RestClient` all raise.

## 26. Package map and what could not be captured

(Omitted from the public copy: operator specific.)
