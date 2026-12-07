# Changelog

## Round 13 — market-open view: queues, live V1, live bubble, sources, LTR chart

- Live board: queue state next to the price («صف فروش» / «صف خرید» / «عادی», from the
  sell/buy_queue_at_limit tokens); «سیگنال روزانه (پایانی <date>)»; new «وضعیت V1» with the
  live price against today's EMA50 (yesterday's EMA50 updated with the live price); bubble =
  live price / latest NAV − 1 with the NAV date; short peer tag (±5 points vs the median of the
  other funds) with the explanation in a tooltip; red banner «ریزش گسترده: n صندوق در صف
  فروش» with the time when 3 or more funds are in a sell queue.
- Detail page: the price chart was deliberately mirrored (newest bar on the left); it now runs
  left to right in a dir="ltr" container with Jalali dates on the x-axis (browser test checks
  the rightmost label is the latest date). While the market is open the payload has a `live`
  block (last trade, change vs the previous close, time, queue, V1 with the live price) and the
  header shows it next to the daily close. Every block carries its source; a book from another
  day than the daily close is no longer mixed into the daily block, and without a fresh live
  price there is no live book. AI prompt rule 8 + check: intraday facts only from `live`.
- RTL fixes: signed percentages and Jalali dates/times isolated as LTR.

## Round 12 — AI analysis aligned with the active strategy

- The analysis payload carries `current` (close + date, market session), `strategy` (active
  mode, exit rule, exact exit level, state «نگه‌دار» / «نزدیک خروج» / «بفروش در بازگشایی»,
  near = within 1×ATR14), `stop_levels_secondary` (2×/3×ATR and percent, each computed in
  code with its formula) and `bubble_vs_peers` (median bubble of the other funds today).
- Hard rules in the prompt + code checks of the text: close and date first in «وضعیت فعلی»,
  no «دیروز» when the market is closed, the exit level first in «سطوح کلیدی» and used in
  «جمع‌بندی»; violations are appended and the status becomes «ناقص». The model no longer
  sees the unnamed stop-card list.
- Bubble: peer-relative (±5 points vs the peer median); the only absolute rule is the
  positive side (> +5 % = no new buy). The < 20 NAV-days score no longer rates a negative
  bubble as cheap. Skills bubble-and-nav-reading, leveraged-fund-basics,
  analysis-output-format and volatility-and-stops updated.
- «مدل: —» fixed (the analyze endpoint did not return the model). Each call stores provider,
  served model, finish_reason and token usage; shown on the page; `finish_reason=length`
  marks the text incomplete. New `python -m fund_monitor ai-analyze <fund>` prints the
  diagnosis line.

## Round 11 — simple strategy variants chosen on return / max drawdown

- `skills_fixed1.zip` imported as-is (risk-management back to min_confidence 60 /
  cooldown 6 / tokens stale_data, market_closed, limit_locked; leveraged-fund-basics text).
- `python -m fund_monitor backfill --since-inception`: every fund's full daily history
  (GetClosingPriceDailyList/{insCode}/0) + adjustments, first trading day per fund, and the
  TSE total index (شاخص کل): found by name in Index/GetIndexB1LastAll/All/1, history from
  Index/GetIndexB2History/{insCode}, checked (name, insCode, freshness, last value vs list)
  and stored in `index_prices`. `start_date` stays a display setting.
- `python -m fund_monitor backtest-variants`: V0 B&H, V1 close > EMA50, V2 ±2 % band,
  V3 one signal from an equal-weight index of the funds, V4 one signal from the total index,
  V5 best of V2-V4 + 50 % exposure in high volatility, V6 the previous strategy; V2/V3 at
  1 % / 3 % for robustness only. Full history + both halves; return, CAGR, max DD,
  return/DD, worst month, avg invested, switches, trades, fees, time in market; log-scale
  SVG equity chart; mechanical default rule, applied to the agent (unless `--no-apply`).
- Live agent `strategy_mode` V0-V6 (settings + paper-tab note with window and variant). V0-V5
  trade on the backtest's own signals, rebalance once per signal day, exit on the signal
  only (no stops, no trend/composite gates). Live-only guards labelled «بدون بک‌تست»: bubble
  veto on NEW buys (> +5 %) and a bubble-vs-peers warning (>= 10 points above the median
  of the other funds).
- `agent simulate` always replays V6.

## Round 10 — close-basis stops, trend entry gate, 2-day cooldown

- **Trailing stop on the CLOSE** (`stop_basis: close`, default): a daily close below the
  stop sells at the next open (a lower open fills at the open; locked at limit-down all
  day -> no fill, retried). No intraday-touch exits in the sim; the live agent checks the
  last stored close at the start of the session. `touch` keeps the old behaviour.
- **Trend entry gate** (`entry_mode: trend`, default): BUY needs close > EMA50, ADX > 25,
  close > EMA20, bubble <= +5 %, not locked. The composite `signal_confidence` veto is not
  applied (kept for `entry_mode: composite`); `min_data_coverage` stays. The
  risk-management skill no longer carries `min_confidence: 60`.
- **Cooldown 2 trading days** after a stop (skill + setting; live agent counts trading
  days Sat-Wed minus holidays, same rule as the sim: earliest re-entry on stop day + 3).
- **Trailing multiple is a setting** (`trailing_atr_mult`, web risk form) and a sim option
  `--trailing-atr-mult`; `--stop-basis close|touch`.
- **Sim comparison table**: strategy / equal-weight B&H / trend baseline with return, max
  DD, avg invested %, trades, profit factor, fees - same costs, positions open at the end
  valued at the last close net of the sell fee, PF over round trips net of both fees.
- **Paper tab**: wallet reset is idempotent (in-process lock; a reset that would change
  nothing writes no row); old duplicate reset rows (same amount, < 60 s apart, nothing in
  between) are removed once. The decisions table shows the detail page's score
  (same function, latest close); the decision-time score is in the tooltip.
- **Fixed**: the live engine stored `executed = 4` for every non-vetoed order (it counted
  the keys of `submit()`'s result dict instead of its trades).

## Round 9 — trend strategy, skills_fixed, detail page

- **Skills** `skills_fixed.zip` imported as-is (new shared skill `common/data-quality`).
  Skill files are synced by sha256 on every agent cycle / simulation: a changed file
  updates its DB row (the enabled flag is kept). New tokens `bubble_above_5pct`,
  `no_trend` in `_KNOWN_TOKENS` and in risk-management `forbid_buy_when`.
- **Band history** ±3 % until 1404-04-16, ±4 % from 1404-04-17, ±6 % from 1405-08-16
  (`market_rules.band_schedule`, `limit_pct_on`); price_limit, the simulation and
  `verify_indicators.py` use the band in force on each date.
- **Strategy** (`agent/trend.py`, `rule_based_decision`): entry only in a trend regime
  (close > EMA50 and ADX > 25, close > EMA20); exit only on a trend break (close < EMA20
  two days in a row, or close < EMA50) or the ATR trailing stop
  max(entry, highest close) − 3×ATR14 (never lowered). No more REDUCE on a flow
  «خروج». Equal weight across eligible funds, ≤ 15 % per fund, ≤ 90 % total. Bubble
  guard: no new BUY above +5 % (`bubble_buy_max_pct`). `cooldown_cycles` from skills
  (trading days in the sim). One score source: `service.fund_signal` everywhere; each
  decision stores `score`, `score_as_of`, `ref_price`, `price_basis`.
- **Simulation** reports avg invested %, avg win / avg loss, profit factor, a trend-filter
  baseline (close > EMA50, equal weight), per-fund B&H vs baseline, stop fills
  (fill = min(stop, open); no fill while locked at limit-down), and
  `--drop-skill-rule <rule>` what-ifs.
- **Detail page** bubble with < 20 NAV days uses absolute thresholds (±5 %); price_limit
  computed; a missing order book shows «—»; |z| ≥ 5 shows «≥5»; «دامنه جلسه بعد» (latest
  close × (1 ± band %)) while the market is not in session; `update_all` stores the
  closing order book once a day (within the request budget).
- **Paper tab** decisions show the decision price and its basis (last trade / close) and
  the score with its date; wallet reset is idempotent (a repeat within 5 s is ignored).

## Round 8

- **TSETMC endpoints / update_all** `fund-monitor update-all` and the web refresh run a
  budgeted update (<= 60 requests for 9 funds): daily only when missing, NAV every run,
  last traded day's flow, live info with `instrumentState` (halted funds shown as «متوقف»),
  order book in session only, band from a verified endpoint else priceYesterday ±6 %,
  adjustments/share changes once a day. Unverified endpoints are empty (disabled) in
  config.yaml; `scripts/probe_tsetmc.py` verifies them on an Iranian IP. Fixed: the agent's
  order-book parser took the first raw rows of `bestLimitsHistory` (a change log) instead of
  replaying it.
- **Task 0** Applied `round8_fixes.patch`: real SAVEPOINT transactions in
  `AgentStore.transaction()` (was a no-op), live daily change uses yesterday's
  close (`previous_close`, band-validated), agent test fixture carries
  `signal_confidence`/`data_coverage`. Fixed 6 ruff E702 in `agent/guards.py`.
- **Task 1** Simulation rewritten (`agent/simulate.py: simulate()`): fund insCodes
  resolved like the engine; decide at the close of d with rows <= d only, fill at
  the open of d+1 inside the band (locked opens do not fill); dates outer loop,
  funds inner loop on one shared wallet; bar timestamps everywhere; final value
  at the last close; decision funnel; buy-and-hold benchmark. CLI
  `agent simulate --from/--to/--capital/--funds/--diagnose`, web
  `POST /api/agent/simulate` accepts `date_from/date_to/capital/funds/step`.
  Broker: orders carry their stop to the position; open fills report why they
  were skipped and record real partial quantities; stops fill at the open on a
  gap and do not fill on a day locked at limit-down. `compute_metrics` is limited
  to the current epoch (new `epoch` column on trades/equity), counts reset as a
  flow and measures win rate over closing trades. New
  `scripts/reconcile_paper.py` (independent replay, exit 1 on mismatch).

## Round 6 — Live dashboard, details, AI analysis (Phases 33–38)

- **Phase 33** `live/` package with a 1-minute refresh scheduler (market hours,
  no overlap, per-fund isolation, latency/last-error/stale state, editable interval).
- **Phase 34** analysis engine: trend/momentum/volatility/stops/volume-flow/
  market-specific groups with values + Persian status; bubble percentile/label;
  order-book imbalance/spread/walls/queues; combined verdict with skipped reasons.
- **Phase 35** `/live` auto-updating dashboard (SSE + polling fallback), sorting,
  interval control, pause/resume, refresh-now; no charts.
- **Phase 36** `/live/{fund}` details page (tables only), Markdown/JSON exports,
  verdict history.
- **Phase 37** AI analysis with a separate `analysis` skill scope, required-section
  check, numeric mismatch detector, numeric-only fallback, and an independent
  switchable `prediction` skill; cached in `live_ai_analysis`.
- **Phase 38** docs + final checks.

## Round 4 — AI paper-trading agent (Phases 22–32)

- New `src/fund_monitor/agent/` package: settings, LLM clients (OpenAI-compatible +
  Anthropic), skills, market snapshots + BestLimits order book, decision engine,
  deterministic risk guard, paper broker, reports, scheduler, CLI, and web UI.
- **Paper trading only** — no broker API; all fills are simulated.
- **Phase 22** settings + connection test; API key in `.env`/0600 secrets, masked,
  never logged.
- **Phase 23** skills (Markdown + YAML rules) seeded from `skills/`, editable.
- **Phase 24** per-cycle snapshots persisted in `agent_snapshots`; order-book
  features (imbalance, spread, walls, queue flags). BestLimits verified live.
- **Phase 25** strict JSON decisions with one repair; rule-based fallback.
- **Phase 26** paper broker: wallet, market/limit book-walking fills, partial
  fills, fees, P&L, stops, equity.
- **Phase 27** interval scheduler (market hours, no overlap) + CLI.
- **Phase 28** `/agent` dashboard, settings, skills, wallet, report, simulate.
- **Phase 29** docs + safety.
- **Phase 30** editable wallet (set/deposit/withdraw/reset), `wallet_transactions`,
  deposit-neutral returns (profit vs net contributions + TWR), rejection rules.
- **Phase 31** "گزارش بده": code-computed metrics + LLM Persian analysis with a
  numeric mismatch check and a no-LLM fallback; reports stored and re-openable.
- **Phase 32** skills are binding: rules enforced by the guard (stricter-only),
  `skills_used`/hash recorded per decision, compliance data exposed in the UI,
  dry-run button.

## Round 3 — correctness, reliability, operations

### Phase 14 — Repo integrity
- Root-anchored `.gitignore` entries (`/data/`, `/*.db`, `/.env`) so
  `src/fund_monitor/data/` is tracked; added `tests/test_package_imports.py`.

### Phase 15 — Never lose an alert
- `Notifier.send()` returns bool; notifiers never raise into the scheduler.
- Added `dispatch()` and an SQLite `outbox` table with `deliver_or_enqueue` and
  `flush_outbox`; alert state is committed only after successful delivery.
- Threshold/flow/verdict/stop alerts are queued on failure and retried exactly
  once on recovery (no duplicates).

### Phase 16 — Stop-loss redesign
- Persisted `positions` table: fixed initial stop at entry, entry-anchored
  monotonic trailing (Chandelier) stop, `active_stop = max(initial/manual, trailing)`.
- Suggested stops without an entry are informational and never trigger.
- `risk.trigger_on` (`close`/`low`), separate `risk.alert_cooldown_days`.
- CLI `position set/clear/show`, web position endpoints.

### Phase 17 — Start date & base price
- `start_date` is required per fund, validated (not in the future); web default is
  today's Jalali date. Base price persisted in `base_prices` and updated/logged on
  adjustment changes. Anchored VWAP now starts at `start_date`.

### Phase 18 — Operations
- 09:00 job fetches fresh data; close job reports fetch failures and skips stale
  funds. ONE deduped "داده قدیمی است" alert; stale reports are marked.
- All "today" logic uses Asia/Tehran; weekly resampling uses `W-FRI` (Sat-start weeks).

### Phase 19 — Analysis correctness
- Bubble uses raw close vs same-date NAV via `merge_asof` (no interpolation),
  labelled as the `pRedTran` proxy.
- `analyze()` logs category failures, records `skipped_reasons`, and returns a
  `confidence` score.
- Flow z-score excludes today; accumulation requires a small price band; legal flow
  is discounted (`flow.market_maker_discount`); missing price days are logged.

### Phase 20 — Backtest consistency
- Uses live weights/scoring (flow + bubble), fills at next-day **open** (close
  fallback + extra slippage), skips limit-locked days, reports exposure and skipped
  categories; `walk_forward` returns `status="insufficient_data"` instead of a fake
  out-of-sample; OOS is the headline number.

### Phase 21 — Web & code quality
- Web binds to 127.0.0.1; optional `WEB_TOKEN` (header/cookie) and CSRF token for
  all state-changing requests; refresh runs in the background with a status endpoint.
- Narrowed broad exception handlers; added Pyright config (`basic`, pandas-stub
  noise relaxed) with **0 errors**; added ClientType malformed-payload and web
  security tests.

## Round 2 — money flow, fund management, practical indicators
- Bale notifier (default), `check-nav`, walk-forward backtest with costs.
- Client-type money flow (real/legal), flow verdict/ranking/alerts/web.
- SQLite-backed fund management (add/remove/enable/disable/discover).
- Anchored VWAP, Donchian, regime filter, weekly confirmation, price limits,
  drawdowns, relative strength; decision cards and weekly summary.

## Round 1 — initial build
- Phases 1–8: data layer, adjusted prices, percent alerts, technical analysis,
  stop-loss, scheduler/reports, web UI, backtest.
