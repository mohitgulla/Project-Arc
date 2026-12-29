# E29.10 · Robinhood data tools vs Arc's current sources (D143)

Status: **final.** Three sessions captured after the close: 2026-12-24 (half day), 2026-12-28 and 2026-12-29.

Read-only. No source, config, prompt, gate rule or allow-list was changed.
Script: `scripts/robinhood_data_eval.py`. Raw answers stay outside the repo.
Sample: 35 names on 12-24 and 53 on the other two days, always with SPY, QQQ and IWM.

The evaluation started when Arc traded stocks. Arc now trades SPY only (D200), so the verdicts
below are for SPY. What we learned about stocks is in one short section at the end.

## Short answer

- **Robinhood retires no provider, key or job for SPY.** There is no net reduction.
- **Keep it as the backup** for SPY, QQQ and IWM daily closes. They matched to the cent.
- **Do not use the scanner's implied volatility.** For SPY and QQQ it did not move in three
  sessions, while price and volume did. The interim report suggested it as a cross-check; that
  was wrong.
- **VIX3M is not offered,** so Cboe's daily files stay.
- **No new card is needed.** What SPY can use is already built or in review.

## Verdicts

| Robinhood tool | Verdict for SPY | Evidence |
|---|---|---|
| `get_equity_historicals` | **Fallback** for daily closes | SPY, QQQ, IWM: 20 of 20 closes equal to Alpaca's full-market bars, highs and lows too |
| `get_equity_quotes` | **Fallback** for live prices | Already allowed. Not measured again here |
| `get_option_quotes` | **Keep** (in use) | Open interest, spread log and the check on our 30-day volatility: SPY within 0.2 points on 3 days |
| `get_index_quotes` | **Add, live VIX only** | VIX, SPX and NDX offered. Being built in E34.9 (#424, not merged) |
| `get_index_historicals`, `get_indexes` | **Skip** | VIX closes differ from Cboe's on 4 of 29 sessions; no VIX3M, VIX9D, VVIX, VIX1D or VXN |
| `preview_scan`, `get_scanner_filter_specs`, `get_scanner_datapoints` | **Skip** | Implied volatility is stuck for 32 of 53 names, SPY and QQQ among them |
| `get_realized_pnl`, `get_pnl_trade_history` | **Skip for now** | They answer for the pinned account, but with 0 trades there was nothing to check |
| `get_equity_price_book` | **Skip** | Stock orders only, no option depth |
| `get_equity_technical_indicators` | **Skip** | 10 names per call, for numbers Arc computes itself |
| `get_politician_trades` | **Skip** | Published a median of 42 days after the trade (max 357, n = 240) |
| `get_earnings_calendar` | **Skip** | An index fund reports no earnings. Built for stocks in E29.11, now paused |
| `get_earnings_results`, `get_equity_fundamentals`, `get_financials`, `get_equity_analyst_ratings` | **Skip** | Company data only |
| `get_sec_filing_index`, `get_sec_filing`, `get_sec_filing_facts`, `get_sec_filing_facts_catalog` | **Skip** | Company data only, and 5% to 8% of filings were missing |
| `get_popular_watchlists`, `get_watchlist_items` | **Skip** | Stock ideas only |

## Evidence for SPY

### Daily bars

- SPY, QQQ and IWM: closes, highs and lows were equal on all 20 sessions compared. Volume was
  within 0.6% for SPY, 2.1% for QQQ and 0.3% for IWM.
- All 53 names: 1,060 of 1,060 closes within 0.1%.
- **Today's bar is late.** At 16:20 ET Robinhood had no bar for the day; Alpaca did. A backup
  read has to run later or accept yesterday's bar.
- Alpaca's free live feed (IEX) carries about 3.4% of the volume. Its full-market bars are free
  once 15 minutes old, so Robinhood's bars replace nothing.

### VIX

- Of 29 sessions, 25 closes equal Cboe's. The other four (11-27 to 12-02) are 0.05 to 0.18
  points too high. I did not find out why.
- **Weekends and holidays are filled in.** 16 of 45 rows carry `interpolated: true` and repeat
  the previous close. Any reader must drop them.
- `vol_term` needs VIX3M, which Robinhood does not have. FRED is already the backup.
- Cboe's delayed-quote pages still refuse us (error 403) on all three days. The daily files work.

### Scanner volatility: why MU, NFLX and QQQ looked wrong

The interim report could not explain gaps of 9 to 34 points. The scanner's values are old:

| | Same value to the last digit |
|---|---|
| 12-24 to 12-28 | 19 of 35 names |
| 12-28 to 12-29 | 32 of 53 names, including all 19 |

Price and volume in the same rows did change. MU, NFLX, QQQ and SPY are all stuck. On 12-28 the
19 stuck names were a median of 3.6 points away from our own volatility. The 16 names that had
moved were 0.5 points away, and all were within 3 points.

On 12-29 the scanner said 15.9 for SPY and we had 12.8. Robinhood's own **option quotes** gave
12.8 on the same day. So our number is right, the option quotes are fine, and only the scanner
is stale. I do not know when it stopped updating. `summary` now lists the stuck names.

### Ex-dividend dates

The scanner's dates matched Alpaca's on 5 of 5 stocks. For SPY it showed only the last date
(2026-12-18), so an upcoming SPY date could not be compared.

## Calls, latency and errors

- A capture made 95 calls on 12-24 and about 130 on the other days, at most 4 per second.
  Median latency was 0.1 to 1.1 s by tool.
- No errors in the three saved captures. An earlier try on 12-24 had one server error (503); the
  script retries once.
- On 12-28 `get_financials` returned an empty row, which broke that part. It was fixed and read
  again 45 minutes later, still after the close.
- The verdicts add no calls beyond E34.9's live VIX. E29.2 made 2,349 calls a minute without
  hitting a limit, and order calls always come first.

## Risks

- **Everything at Robinhood fails together.** If the login expires, these stop at once: live
  quotes, live orders, live VIX (after E34.9), the spread log and the check on our volatility.
  Daily closes, VIX and VIX3M closes and our 30-day volatility come from Alpaca and Cboe and keep
  working. There is no backup for live VIX: without it the input is unknown, which blocks entries
  and never an exit.
- **A changed data tool must not stop live trading.** Data tools therefore have their own list
  and lock (`arc/broker/robinhood/data_reads.py`, E29.11). Keep new ones out of `ALLOWED_TOOLS`.
- **Paper and backtest.** Backtests do not use Robinhood. As a backup it matters only when
  Alpaca is down, and closes that disagree should stop an entry, as E34.9 does.
- **Terms** (Customer Agreement, read 2026-12-24; not legal advice). Market data is for personal
  use, must not be passed on, and must relate to "the Platform or your Account". Access may be
  cut for "excessive market data usage"; no number is given. Data from ICE has stricter terms,
  and the answers do not say which fields those are. I found no general ban on storing data, but
  I did not read all of it.
- **Account number.** The profit tools take the pinned account from code, never from an
  argument. Output shows only `••••4136`. A search of the raw files, this repo's report, scripts
  and tests found the full number 0 times.

## Source map

Data jobs that run today, after E32.2 paused the ones the rebuild does not need:

| Job | Main source | Robinhood's role | Change from this report |
|---|---|---|---|
| `vol_term` | Cboe, FRED as backup | None, no VIX3M | None |
| `iv.record` | Alpaca option chain | Checks the result, from option quotes | None |
| `iv.backfill` | Alpaca option bars | None | None |
| `index.spreads` | Robinhood and Alpaca | Main source | None |
| `ex_dividend` | Alpaca | None | None |
| `symbols` | Alpaca | None | None |
| `macro_calendar` | Fed and BLS pages | No equivalent tool | None |
| `history.topup` | ThetaData | None | None |

| | Before | After |
|---|---|---|
| Data jobs | 8 | 8 |
| Providers retired | – | **0** |
| Keys retired | – | **0** |
| Extra Robinhood calls a day from this report | – | **0** |

**Net: no reduction.** The reduction came from the rebuild itself. All five Finnhub jobs are
paused, so no scheduled job uses the Finnhub key any more.

No Robinhood tool covers insider trades, news, the macro calendar, Cboe put/call ratios or VIX
futures.

## Owner decisions

- **2026-12-26:** Robinhood data may be used for Alpaca paper trading (D143).
- **2026-12-26:** two follow-up cards were picked, and both are merged: the earnings-date
  cross-check (E29.11, #386) and pausing two unread jobs (E29.12, #387). E32.2 later paused the
  cross-check with the other stock jobs.
- **Not picked:** scanner volatility as a cross-check, analyst ratings, the popular list, and a
  live profit check. The first should stay closed, given the stuck values. The last could be
  useful once there are live trades.

## If stocks ever come back

- **Earnings dates: use both sources and block if either one falls inside the trade.**
  - On 12-29, 16 names had a date from both; 4 agreed. In 11 of the 12 others Finnhub was
    exactly one day earlier.
  - The twelfth is UNH: Finnhub says Jan 25, Robinhood Jan 15. The company says **Jan 15**
    ([release](https://www.unitedhealthgroup.com/newsroom/2026/2026-12-21-uhg-announces-q4-earnings-release-date.html)).
    Relying on Finnhub alone would have allowed a trade over the report.
  - The 11 one-day differences are open: AAPL, BA, INTC, LRCX, META, MSFT, NOW, SNDK, STX, TSLA
    and WDC. Robinhood marks its own dates unverified. I found no company announcement on
    2026-12-29; Apple's, Seagate's and Western Digital's pages could not settle it.
  - RTX was only in Robinhood. XOM was only in Finnhub, on the last day of the window.
  - In a replay of 35 past reports (770 ticker-days), Finnhub's stored date was right on 57%, too
    early on 38% and too late on 5% (STX, CRWV and SBET, one day each).
  - Robinhood's past dates matched the SEC filing on 176 of 178 reports. For IREN the company's
    release confirms Robinhood. For SBET Robinhood was wrong: Nov 6, against Nov 9.
- **Analyst ratings:** one call for all names, with price targets, and a buy share a median of
  3.4 points from Finnhub's. Only three buckets, no monthly change, and one rating almost six
  years old.
- **Fundamentals: no.** Beta agreed within 10% for 16% of names, forward P/E for 39%.
  `get_financials` had no row for 6 of 50 stocks, and the latest quarter of 6 others was over
  120 days old.
- **SEC filings: no.** 92% to 95% found, about a third of those readable. NVDA's 10-Q was still
  missing 20 days after filing.
- **Popular list:** 45 of 100 names were also on Reddit's list and 9 on Stocktwits'. Use it only
  as a registered experiment.
