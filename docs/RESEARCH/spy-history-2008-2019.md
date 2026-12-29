# Free SPY option file, 2008-2023: is it good enough for the 2010-2019 test? (E33.3)

Run 2026-12-28. Limits: `config/data_checks/spy-history.yaml`, committed at `d4aba632` before the first comparison and not changed since. Quotes only: no trade was held to its end, and no profit, loss or win rate was computed for any year.

## Answer

**Rejected against the committed limits: 66 of 81 hold, 15 fail.** Only one failure is a fault in the quotes. The others come from the market, my check or a definition, so bought data should not fix them.

| Failed limits | Count | Cause | Would another file fix it? |
|---|---:|---|---|
| Bid-ask spread too narrow | 1 | **The file.** The two legs' spreads add up to $0.078, against $0.114 in our data | Maybe |
| Weeks with a usable trade | 10 | The market: few expiries before November 2012, and coarse strikes on some new expiries | No |
| Calls and puts agree with SPY's price, 2010-2012 | 3 | My check: it counted days with no expiry 16 to 44 days out as failures. On every day that had one, they agreed | No |
| SPY close matches ours | 1 | Two definitions of the close. The file has the official exchange close, ours is the last consolidated trade | No |

The causes were worked out after the verdict was known. They explain it and do not change it. Using the file anyway is the owner's decision.

## Against our ThetaData quotes, 2020-2023

207 weekly baseline trades (SPY put spread, 16 delta, $5 wide, 30 days) and 173,020 put quotes around them.

| Check | Limit | File | |
|---|---:|---:|---|
| Sessions found | at least 99% | 99.9% | pass |
| Legs found with a usable quote | at least 98% | 100% | pass |
| Leg mid-price, median difference | at most 3% | 0.9% | pass |
| Credit, average difference | at most $0.02 | $0.001 | pass |
| Credit, median difference | at most $0.03 | $0.005 | pass |
| Spread's value the session before expiry, average difference | at most $0.03 | $0.001 | pass |
| The same, median difference | at most $0.03 | $0.000 | pass |
| Bid-ask of both legs, average difference | -$0.02 to +$0.04 | **-$0.036** | **fail** |
| Quotes with a bid and an ask | at least 98% | 99.9% | pass |
| Expiries missing / extra | at most 2% / 1% | 0% / 0.1% | pass |
| Strikes missing / extra | at most 2% / 2% | 0% / 0.01% | pass |
| SPY close within $0.01 | at least 99.5% | **70.9%** | **fail** |
| Splits recorded | 0 | 0 | pass |
| Weeks with a baseline trade | at least 97% | 100% | pass |
| Same expiry chosen | at least 98% | 100% | pass |
| Short strike within $2 | at least 90% | 95.7% | pass |

**Spread.** The file is narrower in each of the four years (62% to 73% of ours). At the cost levels the studies use, 25% and 50% of the spread, it would understate the entry cost by about $0.01 to $0.02 a share on an average credit of $0.50. The cause is unknown; a different quote time is the likely one. Multiplying the file's spreads by 1.5 brings the average back to ours.

**Close.** The file's closes equal Yahoo's within a cent in every year from 2008 to 2023 except 2015 (78% of days, largest gap $0.22). Ours equal Alpaca's consolidated daily bars, which is where they come from. In 2020 the two typically differ by about $0.06, and by more than $1 on six days in March (at most $7.13).

## The file on its own

"Nearest expiry" is the studies' rule: the listed expiry nearest 30 days, within 7. "Any expiry" tries each one in that window. A week counts when a 16-delta short put and a long put 1.2% of SPY's price lower (at least $1, and within $0.50 of that target) are both quoted, and the credit is above the cost.

| Year | Sessions | Two-sided quotes | Weeks | With an expiry 23-37 days out | With a 16-delta put | Next strike $1 or closer | **Usable, nearest expiry** | Usable, any expiry | Median target width | Median width built |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2008 | 253 of 253 | 92.3% | 52 | 29 | 25 | 100% | **24 (46%)** | 25 | $1.54 | $2.00 |
| 2009 | 251 of 252 | 100.0% | 52 | 29 | 28 | 100% | **28 (54%)** | 28 | $1.16 | $1.00 |
| 2010 | 252 of 252 | 100.0% | 52 | 32 | 32 | 100% | **32 (62%)** | 32 | $1.36 | $1.00 |
| 2011 | 252 of 252 | 99.9% | 52 | 32 | 32 | 100% | **31 (60%)** | 31 | $1.55 | $2.00 |
| 2012 | 250 of 250 | 100.0% | 53 | 32 | 32 | 100% | **32 (60%)** | 32 | $1.66 | $2.00 |
| 2013 | 252 of 252 | 100.0% | 52 | 52 | 52 | 100% | **51 (98%)** | 52 | $1.98 | $2.00 |
| 2014 | 252 of 252 | 100.0% | 52 | 52 | 50 | 94% | **45 (87%)** | 50 | $2.35 | $2.50 |
| 2015 | 252 of 252 | 99.5% | 52 | 52 | 52 | 81% | **38 (73%)** | 48 | $2.51 | $2.50 |
| 2016 | 252 of 252 | 100.0% | 52 | 52 | 51 | 96% | **44 (85%)** | 51 | $2.50 | $2.50 |
| 2017 | 251 of 251 | 100.0% | 52 | 52 | 52 | 35% | **14 (27%)** | 52 | $2.90 | $3.00 |
| 2018 | 250 of 251 | 100.0% | 53 | 53 | 52 | 31% | **13 (25%)** | 50 | $3.28 | $3.00 |
| 2019 | 251 of 252 | 100.0% | 52 | 51 | 51 | 86% | **43 (83%)** | 49 | $3.52 | $4.00 |
| **2010-2019** | | | **522** | **460** | **456** | | **343 (66%)** | **447 (86%)** | | |

- **Quote faults, 2010-2019:** almost none. Fewer than 1 in 20,000 put prices are out of order with the next strike, no session repeats the one before, and both legs had a quote the session before expiry for all 343 trades.
- **2010 to 2012 has a trade in about 60% of weeks.** Exchanges listed five weeks of weekly SPY expiries only from [November 2012](http://reuters.com/article/options-weeklies-expansion-idUSL1E8MFEZE20121115). Before that, most weeks have no expiry near 30 days.
- **2017 and 2018 fall to about 26%** because the expiry nearest 30 days often has strikes several dollars apart. Another expiry in the same window nearly always works.
- **Our own data shows the same gap.** By the same rule, ThetaData gives 15, 40, 32 and 50 usable weeks in 2020 to 2023, and the file gives 15, 39, 32 and 50. With any expiry, each gives 204 of 208.
- **2008 is weaker:** 7.7% of quotes have no bid or no ask. It is outside the test.
- **Today's width, 0.7% of price,** is below $1 for most of 2008 to 2012, so it could rarely be built.

## Source and licence

- **Source:** release `data-v1` of `lambdaclass/options_portfolio_backtester`, 632 MB, hash checked on download. It is a copy of a dataset that has since been taken offline, and nobody documented where that came from. Its fields and its January 2008 start resemble Alpha Vantage's historical options feed. That is a guess, not a finding.
- **Licence:** the repository's code is MIT, but its [data notice](https://github.com/lambdaclass/options_portfolio_backtester/blob/master/data/DATA_NOTICE.md) claims no licence over the quotes. It says "for research and educational reproducibility only", gives no warranty, and offers removal if a rights holder asks.
- **Our position:** private research only. Rows stay in `data/`, never in git, and are not passed on. Only totals are published.
- **2024 onward is not on disk.** The download is cut in memory: 4,612,996 option rows dated 2024 or later were dropped before anything was stored or computed. `tests/test_spy_history.py` proves the cut. The dividend-adjusted close is dropped too, because later dividends change it.
- **Changes on loading:** Saturday expiries (used until early 2015) are moved to the Friday they last traded. Last trade and open interest are left out, because the source does not say which day they belong to.

## Options

**Owner's choice, 2026-12-28: A** (D217). The verdict above stands.

| Option | Price | What it changes |
|---|---:|---|
| **A. Use this file, with its spreads multiplied by 1.5** (recommended) | $0 | Removes the one real fault on average. Quotes match ours in 2020-2023 |
| B. OptionsDX end-of-day files, 2010-2023 | $0, needs an account | A second source for the spread. Does not add weeks |
| C. ORATS near-end-of-day history | $599 once | Taken at varying times from October 2014 to 2018. Does not add weeks |

With A, E33.6 also has to fix the expiry rule before the test: nearest only (343 weeks), or the nearest expiry where the width can be built (447 weeks). Prices were read on 2026-12-28 from [OptionsDX](https://www.optionsdx.com/product/spy-option-chains/) ($0 to $50; end of day at $0 per a [review](https://optionsstack.com/tools/optionsdx/) of 2026-11-30) and [ORATS](https://orats.com/pricing).

## Limits of this check

- Agreement in 2020-2023 does not prove the same quality in 2010-2019. For those years there are only the file's own checks and the closes.
- The 1.5 factor is an average from 2020-2023. The true gap in 2010-2019 is unknown.

## Run it

```
.venv/bin/python scripts/spy_history.py fetch    # download, cut at 2024, load
.venv/bin/python scripts/spy_history.py check    # against the limits; exit code 1 = rejected
```

The Yahoo and per-year spread comparisons were one-off reads and are not in the script.
