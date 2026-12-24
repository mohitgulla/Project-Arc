# E29.10 · Robinhood data tools vs Arc's current sources (D143)

Status: **interim, 1 of 3 sessions captured (2026-12-24, a half day, after the close).**
Captures on 2026-12-28 and 2026-12-29 are still owed. Verdicts marked † could change with them.

Read-only. No source, config, prompt, gate rule or allow-list was changed.
Script: `scripts/robinhood_data_eval.py`. Raw answers stay outside the repo.
Sample: 35 names (32 stocks from the active list and core tier, plus SPY, QQQ, IWM).

## Short answer

- **Robinhood does not remove a provider or a key.** It can retire one job, `finnhub.recs`.
- **Best use: a second earnings-date source.** Its past dates matched the SEC filing 126 of
  126 times where a filing was found. Finnhub's stored dates were wrong on 41% of the
  days replayed, almost always too early, which blocks trades rather than leaking risk.
- **Two jobs can be paused without Robinhood.** `market_movers` feeds no prompt and
  `retail_sentiment` feeds only the Tower, because their flags are off.
- **Do not replace** fundamentals, EDGAR or the VIX term structure.

## Verdicts

| Robinhood tool | Verdict | Evidence |
|---|---|---|
| `get_earnings_calendar` | **Add, as a cross-check** † | 5 names in 30 days vs Finnhub's 4; 3 of 4 shared dates agree |
| `get_earnings_results` | **Skip** as a replacement for `finnhub.earnings_history` | EPS agrees on 85.9% of quarters; also one call per ticker, so no saving |
| `get_equity_analyst_ratings` | **Replace `finnhub.recs`** † | 100% coverage, 1 call vs 32, adds price targets; loses detail (below) |
| `get_equity_fundamentals`, `get_financials` | **Skip** | Lacks several fields; latest quarter over 120 days old for 5 of 32 |
| `get_sec_filing_index`, `get_sec_filing`, `get_sec_filing_facts`, `get_sec_filing_facts_catalog` | **Skip** | 91 of 96 filings found; only 31 of those 91 have readable content |
| `get_index_quotes`, `get_index_historicals`, `get_indexes` | **Fallback, VIX close only** | VIX, SPX, NDX offered; VIX9D, VIX3M, VVIX, VIX1D, VXN are not |
| `get_equity_historicals`, `get_equity_quotes` | **Fallback** for daily bars | Closes match SIP on 735 of 735 ticker-days; quotes not re-measured here |
| `get_option_quotes` | **Already in use** for open interest | Shipped in E2.5c (#377); not re-measured here |
| `preview_scan`, `get_scanner_filter_specs`, `get_scanner_datapoints` | **Add, as an IV cross-check** † | IV30, option volume and dates for 35 names in 1 call |
| `get_popular_watchlists` (+ `get_watchlist_items`) | **Add only through an experiment** † | "100 most popular": 43 names also on Reddit's list, 7 on Stocktwits' |
| `get_equity_price_book` | **Skip** | Stock depth only; no option depth, little use at 30–45 DTE |
| `get_equity_technical_indicators` | **Skip** | 10 names per call for numbers Arc computes locally |
| `get_politician_trades` | **Skip** | Median disclosure lag 42 days (max 357, n = 240), as long as our holding period |
| `get_realized_pnl`, `get_pnl_trade_history` | **Add later, for live reconcile** | Both answer for the pinned account; 0 trades so far, so accuracy is untested |

## Evidence

### Earnings dates (feeds the gate)

Every disagreement in the next 30 days:

| Ticker | Robinhood | Finnhub | Company |
|---|---|---|---|
| UNH | 2027-01-15, before open, verified | no date | **Jan 15, before open** ([release, Dec 21](https://www.unitedhealthgroup.com/newsroom/2026/2026-12-21-uhg-announces-q4-earnings-release-date.html)). Robinhood is right |
| INTC | 2027-01-21, after close, **unverified** | 2027-01-20, after close | No announcement found. Neither can be confirmed |

Past dates, checked against the company's 8-K Item 2.02 filing date:

- Robinhood, last year: 126 match, 0 differ. Two XOM dates had no matching 8-K to check.
- These are dates as Robinhood reports them **now**. They do not show what it said beforehand.
  Only the forward captures can test that, and three sessions is a small sample.

What Arc's gate would have read from the stored Finnhub rows, for 22 reports since
2026-10-25, on each day from 21 days before the report to the day itself (484 ticker-days):

| Stored date was | Days | Effect on short premium |
|---|---|---|
| Right | 284 (59%) | Correct |
| Too early | 192 (40%) | Blocks some trades it need not |
| Too late | 8 (2%) | Could allow a trade that expires on the report day |

All 8 late days are STX, off by one day (stored Oct 28, reported Oct 27). A missing date
fails closed, so UNH is blocked today, not exposed.

**Rule for any change:** keep Finnhub, and block if **either** source puts a report inside
the trade. That can only tighten the gate. Letting Robinhood override an early Finnhub
date would loosen it and needs a separate owner decision.

### Analyst ratings

- Buy share differs from Finnhub by a median of 2.4 points (max 13.9).
- Robinhood gives three buckets, not five, and no month-over-month change. `net_change`
  would have to come from our own stored history, so it is empty at first.
- It adds mean, high and low price targets for all 32 stocks.
- Ratings were last updated a median of 34 days ago (max 58).

### Fundamentals

| Field | Within tolerance | Median difference |
|---|---|---|
| 52-week high / low | 93.8% / 93.8% (1%) | 0.0% |
| Market cap | 93.8% (5%) | 1.5% |
| Revenue growth, derived | 71.9% (5%) | 0.02% |
| Forward P/E, from the scanner | 38.7% (10%) | 16.9% |
| Beta, from the scanner | 18.8% (10%) | 32.3% |

- `get_financials` is behind for NVDA (Jul 26), XOM and NFLX (Jun 30), JPM (Mar 31) and
  MS (Dec 31, 2025).
- There is no return relative to the S&P 500, which the current payload carries.
- The job costs 32 Finnhub calls a week, so there is little to save.

### SEC filings

Since 2026-10-25, for the 8-K, 10-Q and 10-K forms Arc reads: 91 of 96 found (94.8%).
Missing:

| Ticker | Form | Filed |
|---|---|---|
| NVDA | 10-Q | 2026-12-09 |
| MS | 10-Q | 2026-11-05 |
| JPM | 10-Q | 2026-11-03 |
| XOM | 10-Q | 2026-11-02 |
| XOM | 8-K | 2026-10-30 |

The index gives a filing date but no time, so intraday lag could not be measured. NVDA's
10-Q was still missing 15 days after filing. The facts tools work (256 concepts in one
sample 10-Q), but nothing in Arc uses them. EDGAR ran 1,683 of 1,683 times without failure.

### Index levels

- Robinhood's VIX closes are within 0.5% of Cboe's on 90.6% of 32 days (max 0.94%).
- `vol_term` needs VIX3M for its contango reading, so Cboe's daily files stay.
- Cboe's **delayed-quote JSON still returns 403**. E2.5c retired `index_vols` for this
  reason. The daily history files still work.

### Bars and volume

- Volume vs Alpaca SIP over 21 sessions: 99.5% of ticker-days within 5%, median 0.12%.
  The four outliers all fall on 2026-12-17 (JNJ, JPM, KO, LRCX; Robinhood higher).
- Alpaca's IEX feed carries about 3.3% of SIP volume.
- Alpaca already serves SIP free for windows that ended 15+ minutes ago, so Robinhood
  bars retire nothing. They are a fallback for `betas` and `levels`. Check dividend
  adjustment before using them for `betas`.

### Scanner

- IV30 vs our `iv_daily` for 2026-12-23: median 1.6 points apart, 70.6% within 3 points.
  The two were not taken at the same time.
- Largest gaps: MU 87.8 vs 53.4, NFLX 34.4 vs 47.8, QQQ 28.0 vs 18.5. **I did not find
  out which side is wrong.** This rules out replacing `iv.record`, but it is a useful
  alarm now that Cboe's IV30 is gone.
- Ex-dividend dates match Alpaca on 4 of 4 names. This could back up `ex_dividend`.
- A liquidity scan (market cap over $2B, option volume over 20,000) returned 27 names and
  only 13 of the 20 core names, so it is not a universe source.

### No Robinhood equivalent, so these stay

Insider trades, macro calendar, Cboe put/call ratios, VX futures, and news (the server
does not offer `get_equity_news`). Ex-dividend dates do have one, as noted above.

## Calls, latency and errors

- One capture makes about 95 Robinhood calls, capped at 4 per second. Median latency
  was 0.1–1.0 s by tool.
- Three captures on 2026-12-24 saw one server error (a 503). The script now retries once.
- The proposed cards add **fewer than 10 calls a day**. E29.2 measured 2,349 calls a
  minute with no limit hit. New reads should still run outside 09:40–15:50 ET, so
  order calls always come first.

## Risks

- **Concentration.** Robinhood already supplies live quotes, live orders and, since E2.5c,
  open interest on paper. If its login expires or its schema changes, those go together.
  With the cards below, analyst ratings would go stale too, and the earnings check would
  fall back to Finnhub alone, which is today's behaviour.
- **Drift lock.** Moving a tool into production means adding it to `ALLOWED_TOOLS` and
  re-pinning `schema_lock.json`. After that, a change to a *data* tool could trip the live
  kill switch. Give data tools their own lock first.
- **Paper and experiments.** Paper can read Robinhood technically, and already does. Fetch
  once into the shared store so control and arms see the same rows, and never switch a
  source during a running experiment. Backtests keep their own history; Robinhood gives
  no past record of what its calendar said on a given day.
- **Terms** (Customer Agreement, read 2026-12-24; excerpts, not legal advice):
  - Market data is for personal, non-business use and must not be redistributed.
  - It must not be used "for any purpose not directly related to the Platform or your
    Account". **Whether Alpaca paper trading qualifies is unclear, and E2.5c already
    relies on it.** Owner decision.
  - Robinhood may cut API/MCP access for "excessive market data usage"; no number is given.
  - Data from ICE Data Services has stricter terms: use only within the "Approved
    Product(s)", and not to build "a security master or cross-reference database" or "data,
    products or services". Robinhood's answers do not say which fields come from ICE, so I
    cannot tell whether this reaches our stored contract-id map or context rows.
  - My keyword search found no general ban on storing data. I did not read all of it.
- **Account pin.** The script's P&L arguments have no account field. The code inserts the
  pinned number, and output shows only `••••4136`.

## Source map

### Today's jobs

Counts are ok / failed / skipped since 2026-10-25. No job ran between 2026-12-04 and
2026-12-23, so **that gap is the scheduler being down, not provider failures.** "Ok" can
hide a partial failure, as `options_fast` shows. Calls are given where a run reports them.

| Job | Provider (key) | Cadence | Calls per run | Read by | 60 days |
|---|---|---|---|---|---|
| `earnings` | Finnhub (key) | 2/day | about 6 | **Gate**, Research, exits, ML | 58/1/1 |
| `finnhub.insider` | Finnhub (key) | daily | 32 | Research, Scalp | 30/0/1 |
| `finnhub.earnings_history` | Finnhub (key) | daily, full on Mon | 32 full, 0–1 otherwise | Research, Scalp | 30/0/1 |
| `finnhub.recs` | Finnhub (key) | Mon | 32 | Research, Scalp | 6/0/1 |
| `finnhub.fundamentals` | Finnhub (key) | Mon | 32 | Research, Scalp | 6/0/1 |
| `edgar` | SEC (none) | 15 min | not reported | Scalp | 1683/0/0 |
| `ticker_news` | Alpaca (key), Finnhub backup | 15 min | not reported | Scalp | 1682/1/0 |
| `rss` | News feeds (none) | 15 min | one per feed | Scalp | 1683/0/0 |
| `youtube.briefs` | YouTube (none) | daily | 7 channels | Scout, Research | 30/0/1 |
| `options_fast` | Alpaca + Robinhood + Cboe CSV | 30 min | per ticker | Scalp, ML | 445/0/0; chain part failed in 160 runs from 11-20, fixed by E2.5c |
| `market_movers` | Alpaca (key) | 30 min | not reported | **Nothing** (flag off) | 415/0/0 |
| `levels` | Alpaca (key) | daily | 140 | Research, Quant | 30/0/1 |
| `betas` | Alpaca (key) | daily | not reported | **Gate** | 29/1/1 |
| `iv.record`, `iv.backfill` | Alpaca (key) | daily | per ticker | Scanner (IV rank) | 29/0/1, 30/0/1 |
| `ex_dividend` | Alpaca (key) | daily | not reported | Research, exits | 31/0/0 |
| `symbols` | Alpaca (key) | daily | not reported | Whole universe | 31/0/0 |
| `vol_term` | Cboe files (none) | daily | 4 index files | **Market guard**, Research, Scout | 30/0/30 |
| `options_daily` | Cboe (none) | daily | not reported | Scout, market health | 29/0/31 |
| `vix_futures` | CFE (none) | daily | not reported | Scout | 29/0/31 |
| `market_health` | Derived | daily | 0 new | Research | 29/0/31 |
| `macro_calendar` | Fed, BLS, BEA (none) | daily | not reported | Research | 32/0/0 |
| `retail_buzz` | ApeWisdom, Stocktwits (none) | daily | 2 lists | Trending tier, Scout | 30/0/1 |
| `retail_sentiment` | Stocktwits (none) | 2/day | 32 | **Tower only** (flag off) | 60/0/1 |
| `universe.trending` | Derived from `retail_buzz` | daily | 0 new | Active list | 29/1/1 |
| `universe.momentum` | Fund holdings (none) | monthly | not reported | Active list | 2/0/0 |
| `history.topup` | ThetaData (local terminal) | nightly | not reported | Backtests | 25/0/5 |

About 30 skips on the four Cboe-based daily jobs are normal: the second daily slot skips
when the first already wrote.

### Before and after, if every card below is accepted

| | Before | After |
|---|---|---|
| Finnhub jobs | 5 | 4 (`finnhub.recs` retired) |
| Finnhub calls per trading day | about 64 | about 58 |
| Jobs nothing in the trading path reads | 2 | 0 (paused) |
| Stocktwits sentiment calls per day | 64 | 0 |
| Providers retired | – | **0** |
| Keys retired | – | **0** |
| New Robinhood reads | – | 3 small ones, under 10 calls a day |

**Net:** three existing jobs stop and three small reads start, so the job count barely
moves. The gain is a safer earnings check and fewer calls, not fewer sources.

## Proposed cards (not created), by value

| # | Card | Retires | Shadow period | Rollback |
|---|---|---|---|---|
| 1 | **Earnings-date cross-check.** Store Robinhood's calendar next to Finnhub's, alert on disagreement, then block if either date falls inside the trade | Nothing | 20 sessions of logging before the gate reads it | Switch off; Finnhub alone |
| 2 | **Pause unread jobs**: `market_movers`, `retail_sentiment` (the Tower loses its bull/bear ratio) | 2 jobs | None | Re-enable the schedule |
| 3 | **IV30 cross-check** from one `preview_scan` a day; explain MU, NFLX and QQQ first | Nothing (fills the Cboe IV30 gap) | 10 sessions, alert only | Switch off |
| 4 | **Analyst ratings from Robinhood**, with price targets | `finnhub.recs` | 4 weekly runs side by side | Return to Finnhub |
| 5 | **Popular list as a third retail input** to the trending tier (strategy change) | Nothing | A registered experiment | End the experiment |
| 6 | **Live P&L cross-check** in the evening reconcile, after the first live trades | Nothing | 10 closed trades, alert only | Switch off |

Cards 1, 3, 4, 5 and 6 need the separate data-tool lock described under Risks.

## Owner questions

1. Are you comfortable using Robinhood data for Alpaca paper trading under the terms above?
2. Which cards should be created? I suggest 1 and 2 first.
