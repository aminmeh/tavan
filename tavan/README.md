# fund_monitor — Iranian Leveraged Funds Monitor (TSETMC)

Monitors Iranian leveraged funds (صندوق‌های اهرمی) listed on TSETMC: percent-change
alerts, technical analysis, and stop-loss suggestions. Data is stored in SQLite;
user-facing messages are in Persian with Jalali dates.

> **Disclaimer:** This tool is for information only and is **not financial advice**.
> Leveraged funds are high-risk and can lose value quickly. Technical signals are
> probabilistic and can be wrong. Past backtest results do not guarantee future results.

## اجرا با Docker (پیشنهادی)

همه‌چیز در یک صفحه است: `http://127.0.0.1:8000`. تب‌ها: داشبورد روزانه، تابلوی زنده،
جزئیات و تحلیل AI، جریان پول و هشدارها، معامله آزمایشی (با شبیه‌سازی)، همهٔ مهارت‌ها در یک جا،
مدیریت صندوق‌ها، تنظیمات هوش مصنوعی و وضعیت سیستم.

```bash
copy .env.example .env          # Windows (Linux/macOS: cp .env.example .env)
docker compose up -d --build
```

- **تنظیمات:** فقط فایل `.env` (کلید AI در `AGENT_API_KEY`، توکن بله، `LOG_LEVEL` و …).
- **بدون اینترنت:** همهٔ بسته‌های پایتون در پوشهٔ `wheels/` همراه پروژه است (لینوکس x86_64،
  پایتون ۳٫۱۲) و build هیچ دانلودی نمی‌کند. فقط تصویر پایه `python:3.12-slim` باید یک بار گرفته شود.
  برای ساختن دوبارهٔ این پوشه (روی سیستمی با اینترنت): `sh scripts/make_wheelhouse.sh`.
- **Nexus / میرور (فقط اگر `wheels/` نباشد):** بسته‌های پایتون هنگام build از `PIP_INDEX_URL` نصب می‌شوند
  (پیش‌فرض در `.env.example`: `http://192.168.40.140:8081/repository/pypi/simple/` با
  `PIP_TRUSTED_HOST=192.168.40.140`). اگر Docker Hub هم در دسترس نیست، `PYTHON_IMAGE` را به
  مخزن docker همان Nexus تغییر دهید. اگر میرور ندارید، این دو خط را خالی بگذارید.
- **دیتابیس:** داخل volume داکر به نام `db-data`. اگر `data/fund_monitor.db` کنار پروژه باشد،
  در اولین اجرا خودکار وارد volume می‌شود (فقط خوانده می‌شود، تغییر نمی‌کند).
- **تست راه‌اندازی:** سرویس `smoke` بعد از سالم شدن برنامه همهٔ صفحه‌ها و APIها را بررسی می‌کند:
  `docker compose logs smoke` یا فایل `logs/smoke_report.txt` (باید `TOTAL: …passed — OK` باشد).
- **لاگ‌ها:** `docker compose logs -f app` و فایل `logs/fund_monitor.log` (چرخشی، ۱۰ مگابایت × ۵).
  برای فرستادن لاگ: `docker compose logs app > app_log.txt`.
- **زمان‌بندها** (گزارش روزانه، تابلوی زنده هر دقیقه، معامله‌گر کاغذی) داخل همین کانتینر اجرا می‌شوند
  (`ENABLE_SCHEDULERS=1`). وضعیتشان در تب «وضعیت سیستم» دیده می‌شود.
- **پشتیبان دیتابیس:** `docker compose cp app:/app/data/fund_monitor.db ./backup.db`
- **توقف:** `docker compose down` (دیتابیس در volume می‌ماند؛ `down -v` آن را پاک می‌کند).
- TSETMC معمولاً فقط از IP ایران جواب می‌دهد.

Without Docker: `pip install -e ".[web,indicators]"`, fill `.env`, then `python -m fund_monitor web`
and open http://127.0.0.1:8000 (set `ENABLE_SCHEDULERS=1` to run the schedulers in the same process).
Run the start-up check any time with `python scripts/smoke_test.py`.

## Strategy variants (Round 11) — run on a machine with an Iranian IP

```
python -m fund_monitor backfill --since-inception
python -m fund_monitor backtest-variants
```
The first downloads every fund's full history and the TSE total index; the second prints
the tables for the full history and both halves, writes `reports/variants_*.svg|md|json`,
and sets the agent's strategy by the rule: best return/DD on the full history among the
variants that are no worse than V1 on return/DD in both halves (else V1).
`--skip-v6` skips the slow replay of the old strategy; `--no-apply` only reports.

## Trading strategy and signal thresholds (Round 9)

- Composite score → label: ≥ 40 «خرید قوی», ≥ 15 «خرید», > −15 «نگه‌داری», > −40 «فروش», else «فروش قوی».
- Entry: close > EMA50 and ADX > 25 and close > EMA20, bubble ≤ +5 %, not locked (the composite confidence does not veto).
- Exit: close < EMA20 two days in a row, close < EMA50, or a CLOSE below the trailing stop max(entry, highest close) − k×ATR14 (k = `trailing_atr_mult`, default 3; only raised) → sell at the next open.
- Sizing: equal weight across eligible funds, ≤ 15 % per fund, ≤ 90 % total. Cooldown after a stop: 2 trading days.
- Simulation: `fund-monitor agent simulate --from 1405-05-27 --to 1405-08-19 --capital 100000000 --diagnose`
  (options: `--trailing-atr-mult 4`, `--stop-basis touch`, `--drop-skill-rule <rule>`).

## TSETMC endpoints and `update-all`

`fund-monitor update-all` (also the web button «به‌روزرسانی داده‌ها») refreshes every fund
within a budget of 60 requests: at most 6 per fund on the first run of a day (9 funds = 54),
2-4 per fund afterwards. Paths live only in `config.yaml` → `api.endpoints`.

| Step | Endpoint | Status |
|---|---|---|
| a) daily history (only when the last completed trading day is missing) | `ClosingPrice/GetClosingPriceDailyList/{ins_code}/0` | VERIFIED |
| b) NAV, every run (builds NAV history) | `Fund/GetETFByInsCode/{ins_code}` (`pRedTran`) | VERIFIED |
| c) flow of the last traded day | `ClientType/GetClientTypeHistory/{ins_code}/{date}` | VERIFIED |
| c) live flow | `client_type_live` (candidate `ClientType/GetClientType/{ins_code}/1/0`) | NOT VERIFIED — disabled |
| d) live snapshot + trading state (`instrumentState.cEtaval`, "A " = مجاز) | `ClosingPrice/GetClosingPriceInfo/{ins_code}` | VERIFIED |
| d) order book (pre-open to close only) | `BestLimits/{ins_code}` | VERIFIED |
| e) allowed band | `static_threshold` / `instrument_info` (`psGelStaMin/Max`) | NOT VERIFIED — fallback `priceYesterday × (1 ± 6 %)` |
| f) adjustments / share changes, once per day | `GetPriceAdjustList`, `GetInstrumentShareChange` | VERIFIED |
| g) market index | `index_history`, `index_last_all` | NOT VERIFIED — disabled |
| past day's book log | `best_limits_history` (candidate `BestLimits/{ins_code}/{date}`) | NOT VERIFIED — disabled (parser replays the change log) |

To verify the rest, run on a machine with an Iranian IP:
`python scripts/probe_tsetmc.py` (or `docker compose exec app python scripts/probe_tsetmc.py`).
It saves each response to `tests/fixtures/probe_<name>_ahrom.json` and prints the exact
`config.yaml` lines for the endpoints that returned 200 with every expected field.

Semantics: `pClosing` = official close (tomorrow's band base), `pDrCotVal` = last trade,
`priceYesterday` = base of today's change % and band, `dEven` = Gregorian yyyymmdd,
`hEven` = Tehran local HHMMSS, values in Rial, a zero-volume day is a no-trade day.

## Features

- **Data layer** — TSETMC JSON API provider (search, daily OHLCV, last price,
  adjustments, share changes, NAV via the ETF endpoint), symbol→insCode resolution
  with Persian/Arabic normalization and a SQLite cache, incremental fetch (never
  duplicates stored days).
- **Adjusted prices** — backward-adjusted OHLC series from dividends/capital
  increases, plus a data-quality report (halted/zero-volume days, coverage).
- **Percent-change alerts** — per-fund start date (Jalali or Gregorian), multiple
  thresholds, fire-once with re-arm margin, persisted alert state; console and
  **Bale (بله)** notifiers (Telegram optional); Persian/Jalali messages.
- **Technical analysis** — trend (SMA/EMA, MACD, ADX, Ichimoku, Supertrend),
  momentum (RSI, Stochastic, StochRSI, CCI, Williams %R, ROC), volatility
  (Bollinger, ATR, Keltner), volume (OBV, MFI, volume vs average), levels
  (pivots, support/resistance, Fibonacci), candlestick patterns, and a
  leveraged-fund bubble metric (price vs NAV with MA/z-score). Combined into a
  weighted score (−100..+100) and a verdict with Persian reasons.
- **Risk** — manual stop (price or percent below entry), ATR / swing-low / percent
  suggested stops, a monotonic trailing stop, trigger detection, and position sizing.
- **Scheduler & reports** — Sat–Wed trading calendar with configurable holidays,
  09:00 morning and ~12:45 post-close jobs (Asia/Tehran), startup catch-up, and
  Persian combined + per-fund reports.
- **Web UI** — local FastAPI backend + RTL Persian single page (candlesticks,
  SMA/Bollinger, RSI, MACD, stop line), dashboard, settings and alert log.
- **Backtest** — walk-forward (70/30 in-sample/out-of-sample) with transaction
  costs and slippage, next-day execution (no look-ahead), win rate, average return
  per trade, max drawdown, and buy-and-hold comparison with a clear warning.
- **NAV validation** — `check-nav` prints the last price, NAV proxy, bubble and the
  source field; the bubble signal uses the z-score relative to its own history
  (leveraged funds normally trade at a negative bubble).
- **Money flow (حقیقی/حقوقی)** — real vs legal client-type data backfilled per day,
  with net real flow (volume + value), buyer-power ratio, cumulative 5/10/20-day
  flow, flow z-score, persistence, relative flow, price-flow divergence, and
  CMF/A-D/Force Index; a flow verdict (−100..+100) with Persian reasons, a
  cross-fund ranking (`flow`), flow alerts with cooldown, and a `flow` weight in
  the combined signal.
- **Fund management** — SQLite is the source of truth for the tracked list
  (`config.yaml` is only an initial seed). Add/remove/enable/disable funds and
  auto-discover leveraged funds from the CLI (`funds ...`) and the web UI
  (management tab), with `funds export` to write the list back to YAML.
- **Practical indicators** — anchored VWAP (crowd cost), Donchian channels with
  breakout detection, market-regime filter (ADX trending vs ranging), weekly
  multi-timeframe confirmation, daily price-limit awareness, drawdown tools
  (current/max drawdown, days since high), relative strength across funds (`rs`),
  and bubble percentile vs its own history. Weights are configurable; a weight
  `<= 0` disables a category.
- **Actionable output** — per-fund decision card (stance: نگهداری/افزایش/کاهش/خروج,
  top reasons, key levels, stop distance, flow summary, bubble label, threshold
  distance, what changed since yesterday); alert hygiene with cooldowns and
  immediate vs digest; a Wednesday weekly summary (`weekly`); and a dashboard with
  flow/bubble/regime columns, sparklines, and a money-flow page (cumulative real
  flow vs price + cross-fund ranking).

## Round 3 changes (reliability, stops, correctness)

- **Alerts are never lost.** Notifiers return success; failed deliveries go to a
  SQLite `outbox` and are retried (deduped) until delivered, then the alert state
  is committed — exactly once.
- **Stop-loss semantics.** A position is stored in SQLite (`positions`). The
  initial stop is fixed at entry; the trailing (Chandelier) stop is computed only
  from the entry date and never moves down. `active_stop = max(initial/manual,
  trailing)`. Suggested stops without an entry are **informational only** and never
  trigger. Trigger uses `risk.trigger_on` (`close`/`low`).
- **`start_date` is required** per fund (validated, not in the future) and the
  anchored VWAP starts there. The web add form defaults to today's Jalali date.
- **Stale-data guard.** If the latest stored day is older than the expected last
  trading day (Sat–Wed + holidays, Asia/Tehran), one deduped "داده قدیمی است" alert
  is sent and threshold/stop alerts are skipped. Reports mark staleness.
- **Backtest** uses the live weights/scoring (flow + bubble), fills at the next
  day's **open** (close fallback + extra slippage), skips limit-locked days, and
  reports exposure and skipped categories. Out-of-sample is the headline;
  insufficient data returns `status="insufficient_data"`.
- **Web security.** Binds to `127.0.0.1` by default; optional `WEB_TOKEN` (header
  `X-Web-Token` or cookie) and a CSRF token for all state-changing requests.
  Refresh runs in the background with a status endpoint.
- **Approximations.** NAV is the `pRedTran` redemption price (proxy), labelled in
  reports. Legal-side flow includes market makers/fund managers and is discounted
  (`flow.market_maker_discount`). See `CHANGELOG.md` for the full list.

## Round 4 — AI paper-trading agent (NO real orders)

`src/fund_monitor/agent/` adds a **paper-trading** agent. It has **no broker API
and can never place a real order**; all trades are simulated against a virtual
wallet.

- **Settings** (`/agent/settings`): provider (`openai_compatible` or `anthropic`),
  `base_url`, `model`, temperature, max tokens, timeout, optional proxy, decision
  interval (1–60 min), enabled switch, funds. The API key is stored in a `0600`
  secrets file / `.env` (`AGENT_API_KEY`), never in SQLite or logs, and is masked
  in the UI. "تست اتصال" checks the connection.
- **Skills** (`/agent/skills`): Markdown + YAML front-matter in `skills/`, editable
  in the UI. Skills are **binding**: their `rules` (e.g. `max_position_pct`,
  `min_confidence`, `forbid_buy_when`, `require_stop`, `trading_window`,
  `max_trades_per_day`) are enforced by the deterministic guard and can only make
  it stricter than the global config. Each decision stores `skills_used` + a skills
  hash for traceability; a dry-run button proposes decisions without executing.
- **Market data**: per-cycle snapshot (price, NAV proxy/bubble, flow, indicators,
  and the TSETMC **BestLimits** order book). Every snapshot is persisted in
  `agent_snapshots` (5-min history). Order-book features: top-1/top-5 imbalance,
  spread, wall detection, and limit-up/down queue flags. The BestLimits endpoint
  was verified against real data (`bestLimits` / `bestLimitsHistory`).
- **Decisions**: LLM proposes strict JSON; invalid JSON is repaired once, else
  HOLD. A `rule_based` mode works with no LLM for comparison.
- **Risk guard** (plain Python): market hours/stale data, min confidence, max
  position/order value, no shorting, daily loss limit, stop cooldown, max trades/day,
  mandatory stop, TA agreement, and skill rules. It can veto or shrink orders.
- **Paper broker**: virtual wallet (default 100,000,000 Toman), market/limit fills
  walking the recorded book, partial fills, fees/tax, average cost, realized and
  unrealized P&L, open orders with TTL, stop-loss automation, equity curve. Fills
  never use prices that were not seen in a snapshot (no look-ahead).
- **Wallet** (`/agent/wallet`): set initial capital, deposit/withdraw virtual cash;
  every change is a `wallet_transactions` row. Returns are deposit-neutral:
  `profit = equity − net contributions` and a time-weighted return (TWR). Withdrawing
  more than available cash is rejected.
- **Report** ("گزارش بده" / `agent report`): computes all numbers in code (returns,
  TWR, realized/unrealized, fees, win rate, profit factor, drawdown, exposure,
  per-fund, fill quality) and asks the LLM only for Persian prose; a post-check
  flags numbers in the prose that don't match the computed values. Without an LLM it
  still produces the numeric report + rule-based summary. Reports are stored in
  `agent_reports` and can be re-opened.
- **Simulation** (`/agent/simulate`): daily-resolution replay using the same broker
  and fees, labelled "daily resolution — approximate" (intraday replay needs the
  persisted snapshots).
- **CLI**: `agent run-once [--dry-run]`, `agent run`, `agent status`,
  `agent reset-wallet`, `agent report --from --to`, `agent simulate`.

**Approximations & honesty:** paper results ignore queue position, latency and
market impact; fees are configurable defaults to verify against your broker; NAV is
the `pRedTran` proxy; order-book history is limited to what we recorded. Short
ranges (< ~20 trades) have little statistical meaning. This is **not financial
advice**.

## Round 6 — Live dashboard + details + AI analysis (no charts)

- **1-minute refresh** (`live/`): an APScheduler job refreshes live price, order
  book, client-type flow and NAV proxy for every fund during market hours
  (Sat–Wed, configured session, Asia/Tehran, holidays), stores a snapshot, and
  caches a structured analysis in `live_analysis`. It never overlaps, one failing
  fund never blocks others, and per-fund latency / last error / stale flag are
  recorded. Interval is editable (1–60 min) and reschedules the job live when the
  scheduler runs in the same process (`fund-monitor live run --with-web`).
- **Analysis groups**: trend (EMA20/50, cross, slope, ADX/DI + strength),
  momentum (RSI, MACD), volatility & stops (ATR, Bollinger/%B/squeeze, active vs
  informational stops), volume/flow (anchored VWAP, CMF, real/legal flow with
  1/5/10/20-day net, buyer power, persistence, z-score, legal divergence), and
  market-specific (bubble vs its own history with percentile/z-score/label, NAV
  source, order-book top-5, imbalance, spread, walls, limit queues), plus the
  combined verdict with per-category contributions and skipped reasons. Missing or
  stale data is shown as «نامشخص», never as 0.
- **`/live` dashboard**: a table (no charts) that auto-updates via SSE with polling
  fallback, connection status, market badge, last-update clock, sorting, interval
  control, pause/resume and "به‌روز کن". Click a fund → `/live/{fund}`.
- **`/live/{fund}` details**: all groups as tables/definition lists with data
  timestamps, the AI analysis (with model/time/status and "تحلیل مجدد"), a verdict
  history table, and Markdown (`/live/{fund}.md`) + JSON (`/api/live/{fund}`)
  exports. No charts anywhere.
- **AI analysis with its own skills**: `skills/analysis/` (scope `analysis`) is
  separate from the trading agent's `skills/agent/` (scope `agent`). Editable at
  `/live/skills`, with a dry-run. Required sections are checked; numbers quoted in
  the text are cross-checked against computed values and mismatches are flagged.
  No LLM → numeric-only fallback. A separate, switchable `prediction` skill adds a
  short-term forecast block (off by default).
- **Approximations:** NAV is the `pRedTran` proxy; legal flow includes market
  makers; order-book history is only what we recorded; the AI only writes prose
  from computed numbers. **Not financial advice.**

## Work completed (build log)

The project was built in phases; every phase was tested and run before moving on.

### Phase 1 — Skeleton + data layer
- Created the project structure: `pyproject.toml`, `config.yaml`, `.env.example`,
  `.gitignore`, `README.md`.
- `config.py` — pydantic config with validation and `.env` secret injection
  (Telegram token/chat id never in YAML).
- `logging_setup.py` — centralized logging (no bare prints).
- `data/storage.py` — SQLite schema + repository: `instruments`, `symbol_cache`,
  `prices`, `nav`, `adjustments`, `share_changes`, `alert_state`,
  `analysis_results`, `meta`. Upserts never duplicate `(ins_code, date)`.
- `data/provider.py` — `MarketDataProvider` interface + `TSETMCProvider` (search,
  daily OHLCV, last price, adjustments, share changes, NAV) with browser
  User-Agent, timeouts, retries with exponential backoff, and rate limiting.
  Pure `parse_*` functions for offline testing.
- `data/symbols.py` — Persian/Arabic-normalized ticker→insCode resolution with a
  SQLite cache, ambiguity warnings, and exact-ticker preference.
- `data/fetcher.py` — incremental fetch pipeline (only new rows are written).
- CLI `init` and `fetch`.
- **Verified live:** all 9 configured funds resolved; real history fetched
  (اهرم 1172, توان 963, شتاب 831, جهش 823, موج 728, بیدار 574, نارنج 574,
  دوایکس 375, پیشران 361 rows) with NAV; a second fetch added 0 rows for most
  funds (incremental works).

### Phase 2 — Adjusted prices + data quality
- `dates.py` — Jalali/Gregorian parsing, conversion, weekend/trading-day helpers.
- `data/quality.py` — adjustment factors from price adjustments and share changes,
  vectorized backward-adjusted OHLC series, and a data-quality report
  (zero-volume/halted days, coverage).
- Added `ShareChange` model, `parse_share_changes`, `get_share_changes`, a
  `share_changes` table, and share-change fetching.
- **Verified:** adjusted series equals raw for a fund with no events; فولاد
  adjustment event 2011-02-14 yields near-zero adjusted return (continuity).

### Phase 3 — Percent-change tracking + alerts
- `text.py` — Persian digits/number/percent formatting.
- `alerts/` — `Notifier` interface, `ConsoleNotifier`, `TelegramNotifier`
  (httpx, injectable client), `build_notifiers` factory.
- `tracking/pct_alerts.py` — percent change from start date (records
  exact / first-after / first-available base), per-threshold crossings, fire-once
  with re-arm margin, SQLite alert state, Persian/Jalali messages, `run_check`.
- CLI `check`.
- **Verified live:** 18 alerts fired with correct Persian/Jalali output; a second
  run fired 0 (state persisted).

### Phase 4 — Technical analysis
- `analysis/indicators.py` — SMA/EMA, MACD, ADX±DI, Ichimoku, Supertrend, RSI,
  Stochastic, Stochastic RSI, CCI, Williams %R, ROC, Bollinger (+%B/bandwidth),
  ATR, Keltner, OBV, MFI, VWAP, rolling volatility, max drawdown, pivot points.
- `analysis/patterns.py` — doji, hammer, shooting star, engulfing, morning/evening
  star, harami, swing points, support/resistance, Fibonacci retracements.
- `analysis/signals.py` — weighted 7-category score (−100..+100), verdict
  (strong sell / sell / hold / buy / strong buy), Persian reasons, configurable
  weights, graceful skipping of uncomputable indicators, bubble vs NAV with
  MA/z-score.
- CLI `analyze` with persistence.
- **Verified live:** verdicts produced for all 9 funds.

### Phase 5 — Stop-loss + risk
- `risk/stoploss.py` — manual stop (price or percent below entry), ATR-based,
  recent swing-low, percent-based, monotonic trailing (chandelier) stop, stop
  trigger detection with distance-to-stop percent, and position sizing from
  capital/risk-per-trade.

### Phase 6 — Scheduler + reports
- `reports.py` — per-fund and combined Persian reports (last price, NAV/bubble,
  percent change, verdict + reasons, stop levels, active alerts, disclaimer) and
  `report_to_dict` for the API.
- `service.py` — assembles report data from SQLite.
- `scheduler.py` — Sat–Wed trading calendar with configurable holidays, 09:00
  morning and 12:45 post-close APScheduler jobs (Asia/Tehran), misfire grace, and
  startup catch-up.
- CLI `run`.
- **Verified live:** morning report rendered correctly for all 9 funds.

### Phase 6b — Web UI
- `web/app.py` — FastAPI: `GET /api/funds`, `GET /api/funds/{symbol}` (chart
  history + indicators + stops), `GET /api/alerts`, `POST /api/funds/{symbol}/settings`
  (persisted to SQLite), `POST /api/refresh`.
- `web/static/` — RTL Persian single page (`index.html`, `style.css`, `app.js`)
  with a dependency-free canvas chart (`chart.js`: candlesticks, SMA/Bollinger,
  RSI and MACD panels, stop line), dashboard, settings form, alert log.
- CLI `web` and `run --with-web`.
- **Verified:** real server smoke test — index 200, `/api/funds` returns 9 funds,
  static assets served.

### Phase 7 — Backtest
- `backtest.py` — long/flat backtest of the combined signal: win rate, average
  return per trade, max drawdown, strategy vs buy-and-hold, with a clear warning.
- CLI `backtest --step N`.
- **Verified live:** sensible metrics on real history (e.g. اهرم: 9 trades, 55.6%
  win rate, +826.9% strategy vs +741.6% buy-and-hold).

### Phase 8 — Docs + final checks
- This README (English + Persian) and final verification.

### Round 2 — Phase 9 (fixes)
- Backtest: next-day execution (no look-ahead), configurable costs/slippage,
  walk-forward 70/30 in-sample/out-of-sample, shift test.
- `check-nav` + bubble z-score/percentile relative to its own history.
- Bale notifier (per docs.bale.ai) as the default, with `bale-setup` and
  `test-alert`; Telegram optional.

### Round 2 — Phase 10 (money flow)
- Client-type (real/legal) history endpoint, per-day backfill into a new
  `client_type` table (incremental), real fixtures.
- `analysis/flow.py`: net real flow (volume/value), buyer power, legal flow and
  divergence, 5/10/20-day cumulative flow, z-score, persistence, relative flow,
  price-flow divergence, and CMF/A-D/Force Index.
- Flow verdict (−100..+100) with Persian reasons, a `flow` signal category, a
  `flow` CLI command with cross-fund ranking, flow alerts with cooldown, and a
  `/api/flow` web endpoint. Verified live on all 9 funds.

### Round 2 — Phase 11 (fund management)
- SQLite `funds` table is now the source of truth; `config.yaml` is a first-run
  seed. `FundRepository` + `refresh_config` load the active list everywhere.
- CLI `funds list/add/remove/enable/disable/discover/export` and web management
  tab with search autocomplete, discover, toggle and remove; API endpoints
  `/api/funds/manage`, `POST /api/funds`, `DELETE /api/funds/{symbol}`,
  `POST /api/funds/{symbol}/toggle`, `/api/funds/discover`, `/api/symbols/search`.
- insCodes are backfilled from the symbol cache on load; `discover` normalizes
  Persian/Arabic tickers. Verified live: 9 funds listed with insCodes and data,
  discover marked them all as already tracked.

### Round 2 — Phase 12 (practical indicators)
- Added anchored VWAP, Donchian channels + breakout, market-regime filter
  (ADX-based, regime-aware momentum), weekly multi-timeframe confirmation (caps
  strong verdicts), price-limit detection, drawdown tools, relative strength
  (`rs` CLI, benchmark-aware category), and bubble percentile.
- New default weights (flow 20, trend 20, bubble 15, momentum/volume/RS 10,
  volatility/levels/price-limit/patterns 5); a weight `<= 0` disables a category.
- Verified live: `analyze` and `rs` produced sensible verdicts and rankings.

### Round 2 — Phase 13 (actionable output)
- Decision card per fund (stance, top reasons, support/resistance, anchored VWAP,
  active stop + distance, flow summary, bubble label, threshold distance, and
  "what changed since yesterday" via daily snapshots) in reports and the web UI.
- Alert hygiene: cooldowns, immediate alerts for threshold/stop/flow-regime/
  z-score/verdict-change-by-2-levels, and the morning report as the daily digest.
- Wednesday weekly summary job + `weekly` command (flow ranking, returns, verdicts).
- Dashboard: flow column with arrow, bubble label, regime badge, 30-day sparkline;
  new "Money flow" page with cumulative real flow vs price and a ranking table.
- Verified: all web endpoints return 200; `check` and `weekly` run live.

### Verification results
- `pytest` → **213 passed, 5 skipped** (live tests skipped by default; pass with
  `--run-live`).
- `ruff check src tests` → **All checks passed**.
- Fixture-based dry run of the 09:00 morning job succeeded.
- Live TSETMC checks: symbol resolution, daily history, last price, NAV,
  adjustments, and client-type flow all confirmed working from an Iranian IP.

### Test fixtures (captured from the live API)
`tests/fixtures/`: `search_all_symbols.json`, `daily_ahrom.json`,
`daily_foolad.json`, `info_ahrom.json`, `adjust_ahrom.json`,
`adjust_foolad.json`, `sharechange_ahrom.json`, `sharechange_foolad.json`,
`etf_ahrom.json`.

## Requirements

- Python 3.11+
- An Iranian IP for TSETMC access (TSETMC blocks most foreign addresses).

## Install

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate

pip install -e ".[dev]"           # core + tests + ruff
pip install -e ".[dev,web]"       # also FastAPI/uvicorn for the web UI

cp .env.example .env              # fill in Telegram secrets if desired
```

If PyPI is blocked from your network, use a mirror, e.g.:

```bash
pip install -i https://mirrors.aliyun.com/pypi/simple -e ".[dev,web]"
```

Without installing, run via `PYTHONPATH=src python -m fund_monitor ...`.

## Configure

Edit `config.yaml`:

- `app` — timezone, database path, log level/file.
- `api` — base URL, user agent, timeout, retries, rate limit, endpoint templates
  (change here if TSETMC changes paths).
- `funds` — one entry per fund:
  ```yaml
  - symbol: اهرم            # TSETMC ticker (lVal18AFC)
    display_name: اهرم      # Persian label
    ins_code: null          # optional: override symbol resolution
    start_date: "1404-06-01" # Jalali or Gregorian
    thresholds: [-10, -20, 20, 40]
    up_threshold_pct: 20
    down_threshold_pct: -20
    manual_stop: null       # price
    manual_stop_pct: null   # percent below entry_price
    entry_price: null
  ```
- `alerts` — re-arm margin and notifiers (`console`, `bale`, optional `telegram`).
  `alerts.bale` holds `enabled`, `chat_ids`, `base_url` (default
  `https://tapi.bale.ai`), `timeout_seconds` and `retries`.
- `scheduler` — morning/close/weekly times and extra holidays (Jalali `YYYY-MM-DD`).
- `analysis` — category `weights` for the combined score (a weight `<= 0`
  disables a category) and `limit_pct` (default 4.0) for price-limit detection.
- `risk` — ATR multiplier, swing lookback, percent stop, capital, risk per trade,
  `stop_alert_pct` (alert within this % of the stop), `trigger_on` (`close`/`low`),
  `stop_method` (`atr`/`swing`/`percent`), and `alert_cooldown_days`.
- `flow` — `backfill_days` (default 120), divergence `window`, `zscore_window`,
  `alert_cooldown_days`, and `market_maker_discount` (legal-side flow weight).
- `web` — host (default `127.0.0.1`) and port. Set `WEB_TOKEN` in `.env` to require
  a token (header `X-Web-Token`/cookie); CSRF is enforced for POST/DELETE.

Secrets live only in `.env`: `BALE_BOT_TOKEN`, `BALE_CHAT_IDS` (and optionally
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

## Usage

```bash
fund-monitor init        # create DB, resolve & cache every symbol -> insCode
fund-monitor fetch       # fetch/store missing daily history, NAV, adjustments
fund-monitor check       # evaluate percent-change thresholds and send alerts
fund-monitor analyze     # technical analysis -> verdict + reasons (stored)
fund-monitor backtest    # backtest the combined signal (--step N to speed up)
fund-monitor run         # start the scheduler (morning + post-close jobs)
fund-monitor run --with-web   # scheduler + web UI together
fund-monitor web         # web UI only at http://127.0.0.1:8000
fund-monitor check-nav   # print last price, NAV proxy, bubble and source field
fund-monitor flow        # money-flow verdict per fund + cross-fund ranking
fund-monitor rs          # rank funds by relative strength (20/60-day return)
fund-monitor weekly      # send the weekly summary now (also scheduled Wed)
fund-monitor position set <symbol> --entry-price P [--entry-date D] [--stop S | --stop-pct P]
fund-monitor position show <symbol>   # active/trailing/initial stops
fund-monitor position clear <symbol>
fund-monitor funds list  # tracked funds with status and last data date
fund-monitor funds add <symbol> [--start-date ...] [--up 20] [--down -20] [--stop-pct ...]
fund-monitor funds remove <symbol> [--purge]
fund-monitor funds enable|disable <symbol>
fund-monitor funds discover   # find leveraged funds not yet tracked
fund-monitor funds export     # write the current list back to config.yaml
fund-monitor bale-setup  # validate the Bale token and discover chat ids
fund-monitor test-alert  # send a test message via every enabled notifier
```

`fetch` also backfills real/legal client-type data; control it with
`--flow-days N` (default `flow.backfill_days`, 120).

A typical first run: `init` → `fetch` → `analyze` → `check` → `web`.

## Bale (بله) setup — default notifier

Bale is the default notifier because Telegram is often blocked in Iran. The API
is Telegram-like: `https://tapi.bale.ai/bot<token>/<method>` (see
[docs.bale.ai](https://docs.bale.ai)).

1. In the Bale messenger, open the official bot-father **@botfather**
   (<https://ble.ir/botfather>) and create a bot. Copy its token
   (format `123456789:abcd...`).
2. Validate the token and discover the chat id:
   ```bash
   fund-monitor bale-setup --token "123456789:abcd..." --save
   ```
   The command calls `getMe` to validate the token, then `getUpdates` to list the
   `chat.id` values it finds. If none are found, send any message to your bot in
   Bale first, then run it again. `--save` writes `BALE_BOT_TOKEN` and
   `BALE_CHAT_IDS` to `.env`.
3. Or set them manually in `.env`:
   ```
   BALE_BOT_TOKEN=123456789:abcd...
   BALE_CHAT_IDS=123456789,-1001234567890   # comma-separated; several chats allowed
   ```
4. Ensure `alerts.notifiers` includes `bale` (the default) and
   `alerts.bale.enabled: true` in `config.yaml`.
5. Send a test: `fund-monitor test-alert`.

Notes from the Bale docs: `sendMessage` accepts `text` up to 4096 characters and
has no `parse_mode` (text is rendered as Bale's own Markdown, where bold is
`*text*`). Long reports are split at line boundaries. Rate limits (HTTP 429) and
5xx errors are retried with backoff; a failed notification never crashes the
scheduler.

## Telegram (optional)

Telegram remains available but is not required. Create a bot with
[@BotFather](https://t.me/BotFather), put `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` in `.env`, and add `telegram` to `alerts.notifiers`. A proxy
(`TELEGRAM_PROXY` or `alerts.telegram.proxy`) can be set if needed.

## Web UI

`fund-monitor web` serves a local, dependency-free RTL Persian page at
`http://127.0.0.1:8000`. It binds to loopback only by default (no auth needed
locally); change `web.host` to expose it on your network. The page is a dashboard
table, a fund detail view (candlestick chart with SMA/Bollinger, RSI and MACD
panels and the active stop line), an editable settings form, and an alert log.
Settings edited in the UI are stored in SQLite and applied by the CLI and scheduler.

## Adding a fund

Add an entry to `funds` in `config.yaml` with its TSETMC ticker as `symbol`
(optionally `ins_code`), then run `fund-monitor init` and `fund-monitor fetch`.
If the ticker is ambiguous, set `ins_code` explicitly (the `init` output warns
about ambiguous matches).

## Data source

TSETMC JSON API under `https://cdn.tsetmc.com/api/`:

| Purpose | Endpoint |
|---|---|
| Symbol search | `Instrument/GetInstrumentSearch/{term}` |
| Daily OHLCV | `ClosingPrice/GetClosingPriceDailyList/{ins_code}/0` |
| Last price | `ClosingPrice/GetClosingPriceInfo/{ins_code}` |
| Adjustments | `ClosingPrice/GetPriceAdjustList/{ins_code}` |
| Share changes | `Instrument/GetInstrumentShareChange/{ins_code}` |
| Fund NAV (proxy) | `Fund/GetETFByInsCode/{ins_code}` |
| Client type (real/legal) | `ClientType/GetClientTypeHistory/{ins_code}/{date}` |

NAV uses the ETF endpoint (`pRedTran` = redemption price, the closest public proxy
for NAV). If unavailable, NAV is optional and a warning is logged.

## Testing

```bash
pytest                 # offline; uses saved fixtures in tests/fixtures/
pytest --run-live      # also hit the real TSETMC network (needs Iranian IP)
ruff check src tests
```

Fixtures were captured from the live API (search results, daily history for
اهرم and فولاد, info, adjustments, share changes, ETF/NAV).

## Project layout

```
src/fund_monitor/
  config.py            # pydantic config + .env secrets + overrides
  dates.py             # Jalali/Gregorian helpers
  text.py              # Persian number/percent formatting
  logging_setup.py     # logging (no bare prints)
  data/                # models, provider, symbols, storage, fetcher, quality
  analysis/            # indicators, patterns, signals
  risk/                # stop-loss + position sizing
  tracking/            # percent-change alerts
  alerts/              # notifier interface, console, telegram, factory
  service.py           # report-data assembly
  reports.py           # Persian report builders
  scheduler.py         # APScheduler jobs + catch-up
  backtest.py          # simple combined-signal backtest
  web/                 # FastAPI app + static UI
  cli.py               # init, fetch, check, analyze, run, web, backtest
tests/                 # pytest + fixtures/
```

## Known limitations

- **TSETMC endpoint changes / Iranian IP** — TSETMC's API is unofficial and can
  change or block non-Iranian IPs. Endpoint paths are configurable in `config.yaml`.
- **NAV availability** — NAV is a proxy from the ETF endpoint; it may be missing
  or stale for some funds. The bubble metric is skipped when NAV is unavailable.
- **History refresh** — the daily endpoint returns full history in one call, so
  the request cannot be limited to missing days; the database still only writes
  new rows and never duplicates stored days.
- **Backtest is simple** — walk-forward long/flat with costs and slippage and
  next-day execution, but no intraday fills or position sizing; illustrative only.
- **Adjusted prices** — derived from TSETMC adjustment/share-change records; if
  those are incomplete for a fund, the adjusted series may be imperfect.
- **NAV is a proxy** — `pRedTran` (redemption price) from the ETF endpoint, not a
  verified NAV; reports label it as approximate.
- **Legal flow is context** — it includes market makers/fund managers and is
  discounted, not treated as pure "smart money".
- **Stops need an entry or manual stop** — suggested stops without an entry are
  informational and never trigger alerts.
- **Pyright** is configured in `basic` mode with pandas-stub noise rules relaxed;
  `pyright src` reports 0 errors under that configuration.

## Persian (فارسی)

نصب: پایتون ۳.۱۱ به بالا، سپس `pip install -e ".[dev,web]"` (در صورت بلاک بودن
PyPI از mirror استفاده کنید). تنظیمات در `config.yaml` و اسرار در `.env`
(`BALE_BOT_TOKEN` و `BALE_CHAT_IDS` برای بله؛ تلگرام اختیاری است). اجرای اولیه:
`fund-monitor init` سپس `fund-monitor fetch` و `fund-monitor analyze` و
`fund-monitor check`. رابط وب: `fund-monitor web` (به‌صورت پیش‌فرض روی
`http://127.0.0.1:8000`). زمان‌بندی گزارش صبحگاهی و پایان روز: `fund-monitor run`.

راه‌اندازی بله (اطلاع‌رسان پیش‌فرض): در بله به بازوی پدر `@botfather`
(<https://ble.ir/botfather>) پیام دهید و یک بازو بسازید و توکن بگیرید؛ سپس
`fund-monitor bale-setup --token "..." --save` را اجرا کنید (توکن را با `getMe`
اعتبارسنجی و شناسهٔ گفتگو را با `getUpdates` پیدا می‌کند) و در پایان
`fund-monitor test-alert` را اجرا کنید. افزودن صندوق جدید: یک ورودی با `symbol`
(نماد TSETMC) به بخش `funds` اضافه کنید و دوباره `init` و `fetch` را اجرا کنید.

### کارهای انجام‌شده (خلاصه)

- **فاز ۱ — ساختار و لایه داده:** ساخت پروژه، تنظیمات با pydantic و `.env`،
  لاگ‌گیری، پایگاه‌داده SQLite (قیمت، NAV، تعدیلات، تغییر سهام، وضعیت هشدار،
  نتایج تحلیل)، اتصال به API تسه‌مکو (جستجو، تاریخچه روزانه، آخرین قیمت،
  تعدیلات، تغییر سهام، NAV) با تلاش مجدد و محدودیت نرخ، تبدیل نماد به insCode با
  نرمال‌سازی فارسی/عربی و کش، و دریافت تدریجی (بدون تکرار). دستورهای `init` و
  `fetch`. تأیید زنده: هر ۹ صندوق شناسایی و داده واقعی دریافت شد.
- **فاز ۲ — قیمت تعدیل‌شده و کیفیت داده:** ساخت سری تعدیل‌شده (سود نقدی و افزایش
  سرمایه)، گزارش کیفیت داده (روزهای بدون معامله/توقف، پوشش)، و توابع تاریخ شمسی/
  میلادی.
- **فاز ۳ — رصد درصدی و هشدار:** محاسبه تغییر درصدی از تاریخ شروع، چند آستانه،
  هشدار یک‌باره با قاعده بازمسلح‌سازی، ذخیره وضعیت در SQLite، اطلاع‌رسانی کنسول و
  تلگرام، پیام‌های فارسی با تاریخ شمسی. دستور `check`. تأیید زنده: ۱۸ هشدار و در
  اجرای دوم ۰ هشدار (وضعیت حفظ شد).
- **فاز ۴ — تحلیل تکنیکال:** اندیکاتورهای روند، مومنتوم، نوسان، حجم و سطوح؛
  الگوهای کندلی؛ حباب قیمت نسبت به NAV؛ ترکیب وزن‌دار به امتیاز −۱۰۰ تا +۱۰۰ و
  سیگنال (فروش قوی/فروش/نگهداری/خرید/خرید قوی) با دلایل فارسی. دستور `analyze`.
- **فاز ۵ — حد ضرر و ریسک:** حد ضرر دستی (قیمت یا درصد زیر ورود)، ATR، کف اخیر،
  درصدی، و حد ضرر متحرک یک‌طرفه؛ تشخیص فعال‌شدن و فاصله تا حد ضرر؛ محاسبه حجم
  پوزیشن بر اساس سرمایه و ریسک هر معامله.
- **فاز ۶ — زمان‌بند و گزارش:** تقویم شنبه تا چهارشنبه با تعطیلات قابل تنظیم،
  گزارش صبحگاهی ۰۹:۰۰ و پایان روز ۱۲:۴۵ (Asia/Tehran)، جبران اجرای ازدست‌رفته، و
  گزارش فارسی ترکیبی و تفصیلی. دستور `run`.
- **فاز ۶ب — رابط وب:** بک‌اند FastAPI و صفحهٔ فارسی راست‌به‌چپ با نمودار کندلی،
  میانگین‌ها، باند بولینگر، RSI و MACD و خط حد ضرر؛ داشبورد، فرم تنظیمات و لاگ
  هشدارها. دستورهای `web` و `run --with-web`.
- **فاز ۷ — بک‌تست:** نرخ برد، میانگین بازده هر معامله، حداکثر افت سرمایه و مقایسه
  با خرید و نگهداری، همراه با هشدار. دستور `backtest`.
- **فاز ۸ — مستندات و بررسی نهایی:** همین README و اجرای کامل تست‌ها و lint.
- **دور دوم — فاز ۹ (اصلاحات):** بک‌تست با اجرای روز بعد (بدون نگاه به آینده)،
  هزینه و لغزش قابل تنظیم، و تقسیم درون‌نمونه/خارج‌نمونه؛ دستور `check-nav` و
  حباب نسبی به تاریخ خودش (z-score)؛ اطلاع‌رسان **بله** به‌عنوان پیش‌فرض با
  `bale-setup` و `test-alert` (تلگرام اختیاری).
- **دور دوم — فاز ۱۰ (جریان پول):** دادهٔ حقیقی/حقوقی تسه‌مکو به‌صورت روزانه در
  جدول `client_type` (دریافت تدریجی)؛ محاسبهٔ جریان خالص پول حقیقی (حجم و ارزش)،
  قدرت خریدار، جریان حقوقی و واگرایی، جمع ۵/۱۰/۲۰ روزه، z-score، تداوم، جریان
  نسبی، واگرایی قیمت و جریان، و CMF/A-D/Force Index؛ سیگنال جریان پول با دلایل
  فارسی، دستور `flow` با رتبه‌بندی بین صندوق‌ها، هشدار جریان پول با فاصلهٔ زمانی،
  و اندپوینت `/api/flow`. روی هر ۹ صندوق به‌صورت زنده تأیید شد.
- **دور دوم — فاز ۱۱ (مدیریت صندوق‌ها):** جدول `funds` در SQLite منبع حقیقت شد و
  `config.yaml` فقط بذر اولیه است؛ دستورهای `funds list/add/remove/enable/disable/
  discover/export` و تب «مدیریت صندوق‌ها» در وب با جستجو، کشف، فعال/غیرفعال و حذف؛
  اندپوینت‌های مدیریت صندوق و جستجوی نماد؛ تکمیل خودکار insCode از کش نماد.
- **دور دوم — فاز ۱۲ (اندیکاتورهای کاربردی):** VWAP لنگرشده، کانال دانچیان و
  تشخیص شکست، فیلتر رژیم بازار (ADX: روند/رِنج و مومنتوم سازگار با رژیم)، تأیید
  هفتگی چندبازه‌ای (محدودکردن سیگنال قوی)، تشخیص صف خرید/فروش، ابزارهای افت
  سرمایه، قدرت نسبی بین صندوق‌ها (`rs`) و صدک حباب؛ وزن‌های پیش‌فرض جدید و امکان
  غیرفعال‌کردن هر دسته با وزن صفر.
- **دور دوم — فاز ۱۳ (خروجی قابل‌اقدام):** کارت تصمیم هر صندوق (موضع
  نگهداری/افزایش/کاهش/خروج، دلایل کلیدی، سطوح حمایت/مقاومت، VWAP لنگرشده، حد ضرر
  و فاصله، خلاصه جریان پول، برچسب حباب، فاصله تا آستانه و «تغییر نسبت به دیروز»)؛
  بهداشت هشدار با فاصلهٔ زمانی و پیام فوری برای رویدادهای مهم؛ خلاصهٔ هفتگی
  چهارشنبه (`weekly`)؛ داشبورد با ستون جریان پول/حباب/رژیم و اسپارک‌لاین و صفحهٔ
  «جریان پول» با نمودار جریان انباشته در برابر قیمت و جدول رتبه‌بندی.

### نتیجهٔ بررسی نهایی

- `pytest` → **۲۱۳ تست موفق، ۵ تست زنده رد‌شده** (با `--run-live` اجرا می‌شوند).
- `ruff check src tests` → **بدون خطا**.
- اجرای آزمایشی گزارش صبحگاهی ۰۹:۰۰ با داده‌های نمونه موفق بود.
- بررسی زندهٔ تسه‌مکو: جستجوی نماد، تاریخچهٔ روزانه، آخرین قیمت، NAV، تعدیلات و
  جریان پول حقیقی/حقوقی همه از IP ایران درست کار کردند.

> این ابزار فقط جنبه اطلاع‌رسانی دارد و توصیه مالی نیست. صندوق‌های اهرمی پرریسک
> هستند و ممکن است به‌سرعت افت کنند. سیگنال‌های تکنیکال احتمالی‌اند و می‌توانند
> اشتباه باشند. نتایج بک‌تست تضمینی برای آینده نیست.
