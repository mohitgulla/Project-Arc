# Historical options data (E7.1)

Backtest data for E7.2. Code: `arc/data/history/`. Cache: `data/` (gitignored).

## Providers (`HistoricalDataProvider` protocol, `arc/data/history/base.py`)

| name        | source                                   | history window        | fields                                   |
|-------------|------------------------------------------|-----------------------|------------------------------------------|
| `alpaca`    | Alpaca options bars (daily) + contracts API (paper) | 2024-02-01 → | OHLC, volume, trade_count, VWAP — **no bid/ask** |
| `thetadata` | ThetaData v3 `option/history/eod` (+ `option/history/open_interest` on Value+) via local Theta Terminal | per `--theta-tier`: free = last 365 days (≥ 2023-06-01), value 2020-01-01, standard 2016-01-01, pro 2012-06-01 | OHLC, volume, count, closing NBBO bid/ask + sizes, `last_trade`, `created`, `open_interest` (Value+) |

Both return `OptionEodRow` records: one row per contract per session, with
`symbol` as an unpadded OCC symbol (`SPY240301C00500000`) so rows from both
providers can be joined.

Notes:
- Alpaca serves no *historical* option quotes (only latest), so spreads for the
  cost model have to come from ThetaData EOD NBBO.
- Alpaca daily bars have gaps even when trades exist (e.g. 2024-02-02 is
  missing for every contract). Those days are cached as zero-row files and
  show up as `empty` in the coverage report.
- ThetaData requires the v3 Theta Terminal running locally (default
  `http://127.0.0.1:25503`, `--theta-url` to override). Its credentials stay in
  the terminal's own config, never in this repo. If it isn't running, the provider raises
  `ThetaTerminalError` and the ticker gets an error in the download result.

## Storage

```
data/options_eod/provider=<p>/underlying=<SYM>/<YYYY-MM-DD>.parquet   # one file per session
data/coverage/<p>_by_date.csv                                          # per ticker/date coverage
```

Writes are atomic (tmp + rename). Downloads are incremental, so already-cached
sessions are skipped unless `--refresh` is passed.

E7.6 (D84) added three optional columns: `last_trade`, `created` (tz
America/New_York) and `open_interest`. Files written before them read back with
those columns null, so Alpaca and ThetaData partitions load into one frame.
`open_interest` keyed to session D is OPRA's ~06:30 ET report on D, i.e. the
prior session's closing OI (what a trader saw during D, no look-ahead). A file
whose OI was fetched carries the parquet metadata key `arc.open_interest=1`;
with OI on, a session counts as complete only with that marker, and a resumed
run fills OI into quote-only sessions without re-pulling the quotes. The last session
with OI is 2026-10-09, when the paid ThetaData subscription ended (OPS §E32.4).

Each download appends a JSONL ledger to `data/history_runs/<run_id>.jsonl`:
`run_start`, one `request` line per HTTP call (ticker, kind eod|oi, range,
chunk_days, status, rows, bytes, seconds, retries, error), `range_cached` /
`oi_filled` / `range_failed`, and `ticker_done`.

## CLI

```
arc history download [--provider alpaca|thetadata ...] [--tickers SPY,QQQ] \
    [--tickers-file universe.csv] [--max-tickers 500] \
    [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--max-dte 60] [--chunk 10] [--refresh] \
    [--theta-tier free|value|standard|pro] [--with-oi|--no-oi] [--concurrency N] \
    [--theta-chunk-days 7] [--theta-interval S] [--progress-every 25] \
    [--plan [--plan-rows-per-day 2000] [--plan-sec-per-request 3.5]]
arc history coverage [--provider ...] [--tickers ...] [--start ...] [--end ...]
```

ThetaData pull (D84, E7.6):
- `--theta-tier` sets the earliest date and the concurrency cap (free 1, value 2,
  standard 4, pro 8). `--concurrency` defaults to the cap and is clamped to it;
  workers run tickers in parallel, in list order. `--with-oi` defaults on for
  tier ≥ value.
- `--tickers-file`: one ticker per line (`#` comments ok) or a `.csv`/`.parquet`
  with a `ticker`/`symbol`/`underlying` column; processed in file order after any
  `--tickers`, de-duplicated, then cut at `--max-tickers`.
- Requests retry with exponential backoff on 429/474/5xx and connection errors;
  472 (no data) is an empty result. The per-ticker chunk starts at
  `--theta-chunk-days`, halves on a timeout, HTTP 570 or a body > 50 MB, and
  doubles up to 28 days when the chain is small (< 500 rows per calendar day).
- A progress line prints every `--progress-every` requests (done/planned
  requests, rows, GB, req/s, ETA). The run ends with a per-ticker table and the
  failed ranges; re-running the same command resumes (cached sessions skipped).
- `--plan` prints requests, rows, disk/wire GB and ETA without any network:
  rows per session from the ticker's cached files (this provider first, else
  another provider's cache), else `--plan-rows-per-day`.

Defaults: tickers = configured universe (D9); start = provider's earliest date;
end = the last completed session. Coverage prints a per-ticker table
(sessions / ok / empty / missing / rows / cached%) and writes the per-date CSV.

## Point-in-time backtest universe (E7.7, D84)

```
arc history universe build [--stage1-only] [--from 2020-01-01] [--as-of YYYY-MM-DD] \
    [--data-dir data] [--db data/arc.db | --no-db] [--symbol-master PATH] \
    [--theta-tier free|value] [--theta-url URL] [--offline] [--top 40]
arc history universe show [--version <stem>] [--checkpoint c125|c250|c500] [--top 40]
```

Builds exactly `backtest.universe.target_size` (500) names, stocks and ETFs in one
list, chosen per quarter start Q from data available before Q
(`arc/backtest/universe.py`; knobs in `config/ranking.yaml` → `backtest.universe`):

1. Candidates: ThetaData `/v3/option/list/symbols` when the Terminal is up, else the
   symbol master's optionable rows; plus Alpaca's *inactive* listed assets
   (`add_inactive_listed`, the delisted names a current list can't hold); plus
   `always` and the names ever proposed/held. Index roots (SPX, VIX, …) dropped.
2. Stage 1: median close × volume over the 60 sessions strictly before Q (raw SIP
   daily bars, cached with a `volume` column in `underlying_daily/`), ≥ 40 bars, a
   bar within 5 sessions of Q, last close ≥ $10; top 1500 kept.
3. Stage 2 (skipped by `--stage1-only` or without a Terminal): near-ATM OI on the
   last session before Q + 20 sessions of option volume (`strike_range` 5, ≤ 60 DTE).
   Quarters older than the tier serves are skipped and rank by stage 1 (the Value
   month, E7.8, re-runs them). Probes are cached in
   `backtest_universe/cache/stage2_<tier>.parquet`, so a re-run resumes.
4. Pull list = bucket 1 `always`, 2 ever proposed/held (`data/arc.db`, read-only),
   3 in the top 500 in ≥ 75 % of quarters, 4 the rest; median rank inside a bucket;
   cut at 500. Buckets 1–2 must fit in C125 (else exit 2). `checkpoint` = c125 /
   c250 / c500 (nested).

Files under `data/backtest_universe/`: `<version>.parquet` (pull list, priority
order; `arc history download --tickers-file` reads its `symbol` column in order),
`<version>.membership.parquet` (`quarter, symbol, rank, stage1_dv, stage2_score,
in_top, bypass, in_pull_list`; a name is eligible in a quarter when `(in_top or
bypass) and in_pull_list`) and `<version>.json` (manifest: config + hash, git sha,
candidate sources, per-quarter counts incl. `top_outside_list` = the coverage gap
of a fixed 500, `missing_underlying` = the survivorship gap, ETF/stock split per
checkpoint). Version = `u500-<as_of>-s1|s2-<config hash>`.

## Backtest data layer (E7.10, D84)

```
arc backtest data check --universe c125|c250|c500 --from D --to D [--data-dir data] \
    [--tickers A,B] [--provider thetadata|alpaca] [--db data/arc.db] [--json out.json]
arc backtest cache stats|clear [--ticker T] [--data-dir data]
arc backtest rank ... [--no-cache]
```

`arc/backtest/data.py` `HistoryView` is the one point-in-time loader every backtest
uses (knobs: `config/ranking.yaml` → `backtest.data`; offline infra, not runtime
tunable). Per `(ticker, session d)` it serves only what was known at d's close:

- **Marks** (`arc/backtest/marks.py`). `quoted` (default, `thetadata` partition):
  `mid = (bid+ask)/2`, `spread = ask − bid` from the closing NBBO, IV/greeks inverted
  from the mid. A contract is dropped for the first rule it fails, counted per rule:
  `no_quote`, `ask_le_zero`, `crossed_locked` (bid ≥ ask), `zero_bid` (bid 0 and the
  spread rule fails), `wide_spread` (spread/mid > `max_quoted_spread_pct`, 0.35 per
  leg). A zero-bid contract the spread rule keeps carries `sellable=False` and is
  never a short leg. `quoted_fallback: smile` re-prices dropped contracts off a smile
  fitted on the surviving quotes (default `drop`). Names with no `thetadata`
  sessions fall back to the `alpaca` partition in `alpaca_marks` (`smile`, E7.5;
  Alpaca rows carry no bid/ask). `smile`/`close` were moved from `ranking.py`
  unchanged (golden `tests/fixtures/marks_golden.json`).
- **Rate**: `rate_source: flat` (`risk_free_rate`) or `treasury`
  (`data/rates/treasury_3m.parquet`, latest value on/before d).
- **IV30 / IV rank / percentile** (`arc/backtest/ivhist.py`): ATM term points and
  the 30-day constant-maturity IV through the live `arc.features.vol` functions on
  7–75 DTE (the `iv.record` window); rank/percentile over IV30 on days ≤ d,
  lookback 252, ≥ `iv_min_obs_rank` (120) obs (D55). On the real Alpaca history it
  matches live `iv_daily alpaca_cm30` within ~0.5 vol pts.
- **Earnings** (`arc/backtest/earnings_hist.py`, no paid source, an
  approximation): an event on d when the front expiry spanning prev→d trades
  ≥ `earn_iv_jump` (10 %) over the next expiry on prev **and** its IV is crushed
  ≥ `earn_crush` (15 %) on d, both in excess of SPY's move at the same expiries
  (`earn_market_ref`; market-wide crushes are not earnings); one per
  `earn_min_gap_sessions`. `next_earnings(d)` = last event detected by d +
  `earn_projection_days` (91, stepped past d); `unknown` before the first detection;
  ETFs never. `data check --db` prints precision/recall vs the Finnhub
  `raw_docs` calendar on the sessions both cover.
- **Eligibility**: in the checkpoint **and** E7.7 membership for d's quarter (`pit`)
  **and** a close on d. The live D9 liquidity screen (`screen_liquidity`, price /
  20-day ADV ending d / near-ATM OI / ATM spread in `screen_dte_window`) is exposed
  as `screen_pass` + reasons only; E7.11 decides whether to apply it.
- **Menu cache** (`arc/backtest/menucache.py`): `<data-dir>/backtest_cache/menus/
  <T>/<day>/<key hash>.parquet`. Key = ticker, day, specs + costs + rate + stance/tilt
  + content of the day's chain and trailing closes, marks mode, exit + MC config,
  paths, seed, provider. Ranking/portfolio-only changes reuse every menu.
  E7.20 (D125): the cached menu is stance- and slippage-independent. The stance filter
  (and the robustness grid's stance proxies) is applied after the cache, at build/walk
  time, and the grid's fill slippage x only reprices outcomes, so neither changes a key:
  a grid build reads exactly the files an E7.18/E7.19 build wrote (golden test on the key
  path). The one stance input left in the key is `backtest.direction_tilt > 0` (tilted
  ranker keys), which a robustness grid refuses.

No look-ahead is enforced by a test that multiplies every row after d by 3 and
asserts the day-d view is unchanged. `data check` prints aggregates only (ThetaData
retail terms: no raw rows leave the machine).

### Index study harness (E30.2, D146)

```
python scripts/fetch_index_inputs.py [--data-dir data]     # T-bill rates + ETF dividends
arc research index --spec config/index_studies/<name>.yaml [--data-dir data] \
    [--out data/backtest/index] [--validation | --holdout]   # or: python -m arc.research.cli
arc research trials                                        # versions counted, per study
python scripts/index_study_reprice.py <run-dir> [--n 30]   # independent repricing check
```

Fixed-dollar-width SPY/QQQ/IWM spreads, one entry per week at the closing NBBO, held to
expiry unless the spec lists other `exits` (profit target, days to expiry); each exit policy
is its own cell. `arc/research/simulate.py` documents the rules and the per-trade figures;
`report.py` the CI (month-block bootstrap), the Bonferroni correction, the drawdown at
live sizing and the D146 pass rule. First results: `docs/RESEARCH/index-baseline.md`. Each run
writes `report.md`, `summary.json`, `trades.parquet` and
`skips.csv`, and adds lines to the trial log. `trades.parquet` holds derived prices: keep
it out of git.

- `entry_rules` in a spec (same syntax as `config/rules.yaml`) tests each rule as a filter on
  every cell (E30.4): one more cell per rule, plus fired against skipped entries and
  `decisions.csv`. It needs VIX, VIX3M and early SPY closes in `market_index/`: run
  `scripts/fetch_index_rule_inputs.py` once for SPY; `vol_term` keeps VIX and VIX3M current
  (`scripts/fetch_vix_history.py` fetches VIX by hand).
- `exit_rules` in a spec (same syntax) adds each rule as one more exit, decided at every close by
  the live evaluator (E30.5). Credit structures only; the inputs are `structure_pnl_pct_credit`
  and `dte`. The report then compares each exit with holding the same trades, and adds the
  worst month. `scripts/index_exit_detail.py <run-dir>` prints the SPY detail.
- Set `min_trades` in a spec to stop a cell with fewer trades from passing.
- `arc/research/account.py` turns a run's trades into one $5,000 account and compares it with
  $5,000 held in SPY (dividends reinvested, T-bill interest on cash). `arc research two-way`
  uses it for the both-directions study (E30.9, `docs/RESEARCH/index-two-way.md`).
- **Trial log** (E33.2, D216): `docs/RESEARCH/trials.jsonl` holds one line per version a study
  looks at, written before it runs, and one line that locks its result. Commit it with the
  report. The correction uses its count; leave `prior_cells` out of new specs.
  - A run is refused when the spec, `arc/` or `config/` is not committed, when the log lacks
    a line of `HEAD` or `origin/main`, or when the same spec gave another result before.
  - A rerun adds nothing and keeps the correction of its first run.
  - Two branches do not see each other's versions. Merge `origin/main` before a study.
  - A script that shows a new version's outcome must log it too (`TrialLog.register`).
- **Sealed years** (D200): `--validation` reads 2010-2019 and `--holdout` 2024+. Both need
  `sealed_read` in the spec (years, strategy, the owner's approval), and the spec must be on
  `origin/main`. At most three strategies read 2010-2019, one spec each; `descriptive: true`
  is counted, cannot pass and takes none of the three. The holdout is read once (E30.7).
- An entry whose exact width is not listed is skipped and counted. $2 and $3 condors lose
  many days this way (SPY $3 at 30 DTE: 74 of 208), so compare widths on matching days.

```python
from arc.data.history import ParquetHistoryStore

df = ParquetHistoryStore("data").read("alpaca", "SPY", start=date(2025, 1, 2))
```
