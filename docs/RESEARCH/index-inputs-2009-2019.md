# Inputs for the 2010-2019 test (E33.4)

Checked 2026-12-28. This report covers inputs only. **No trade was priced and no trade result was read.**

## 1. Result

**The inputs are complete for 2010-2019.** Every session has a SPY close, VIX and VIX3M, a usable
T-bill rate and 200 closes behind it. Every year has 4 dividends, 8 scheduled Fed decisions and 12
CPI releases.

- **All four rules pass in 248 of 522 weeks.** One week cannot be read (section 4).
- **Our stored SPY closes for 2018-2022 are the weak ones, not the new ones** (section 3). The
  2020-2023 studies used them. They are not changed here.

## 2. Sources

| Input | Source | Note |
|---|---|---|
| SPY close | Yahoo chart data, `close` | **Raw.** Adjusted for splits only, and SPY never had one. Strikes are raw prices, so `adjclose` is not used |
| Dividends | Same answer, by ex-date | |
| 3-month T-bill | FRED `DTB3` | Same series and conversion as 2020-2023. Zero and slightly negative quotes are real and kept |
| VIX, VIX3M | Cboe files already on disk | VIX3M starts 2009-09-18 |
| Fed days | federalreserve.gov, one page per year | Decision day of each meeting |
| CPI days | bls.gov, archived releases | Equal to the BLS schedule page of each year |
| Implied volatility | Option history of E33.3 | Passed in by name: `IndexData(..., quotes_from=...)` |

Closes, dividends and rates go to `data/inputs_2009_2023/`, outside git. The files 2020-2023 uses
are untouched, so no published input hash changes. Event days are in
`config/backtest/macro_calendar_2009_2019.yaml`.

## 3. Overlap with what we already had

| Compared | Shared days | Differ | Largest gap |
|---|---|---|---|
| SPY close, against stored (Alpaca), 2018-06 to 2023 | 1,405 | 612 by more than $0.01 | $7.13 |
| SPY close, against the E33.3 file, 2009-2023 | 3,774 | 55 by more than $0.01, all in 2015 | $0.22 |
| Dividends, against stored | 17 | 1 (2021-12-17) | $0.0034 |
| Dividends, against the E33.3 file | 60 | 0 | |
| T-bill rate, against stored | 1,022 | 0 | |
| VIX, VIX3M, against FRED, 2009-2019 | 2,768 and 2,589 | 0 | |

**SPY against stored closes, by year:** 2018: 122 days, 2019: 197, 2020: 215, 2021: 70, 2022: 8,
2023: 0. The largest gaps, new minus stored: 2020-03-12 -$7.13, 2020-03-18 +$4.31, 2020-03-09
-$2.09, 2020-03-17 -$1.39, 2020-03-16 -$1.22, 2020-03-24 +$1.15. All others are below $1.

**Why we trust the new closes.** On 2020-03-12 the fund's own net asset value and the price implied
by our ThetaData option quotes are both within $0.50 of the new close, and about $7 from the stored
one. Against net asset value, the worst day of 2020 is 0.8% off with the new closes and 2.7% off with
the stored ones. The cause was found later: [index-closes-official.md](index-closes-official.md).

**The 55 days in 2015.** Yahoo and the E33.3 file differ by a few cents to $0.22. Net asset value
does not clearly favour either. We keep Yahoo for all years.

**What the stored closes did to the 2020-2023 entries.** With the new closes, the volatility rule
changes in 2 of 208 weeks (2020-03-16 and 2020-09-14), and "all four pass" changes in none. The
effect on settlement prices, and so on returns, was **not** measured.

## 4. Per year

Sessions without each input:

| Year | Sessions | SPY | VIX | VIX3M | T-bill quote | Usable rate | 200 closes | Dividends | Fed | Fed, unscheduled | CPI |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2009 | 252 | 0 | 0 | 179 | 2 | 0 | 199 | 4 | 8 | 3 | 12 |
| 2010 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 2 | 12 |
| 2011 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 2 | 12 |
| 2012 | 250 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 0 | 12 |
| 2013 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 1 | 12 |
| 2014 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 1 | 12 |
| 2015 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 0 | 12 |
| 2016 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 0 | 12 |
| 2017 | 251 | 0 | 0 | 0 | 1 | 0 | 0 | 4 | 8 | 0 | 12 |
| 2018 | 251 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 0 | 12 |
| 2019 | 252 | 0 | 0 | 0 | 2 | 0 | 0 | 4 | 8 | 1 | 12 |

2009 only feeds the averages; no entry is read there. On days when stocks trade and bonds do not,
the T-bill quote of the session before is used.

**Event days as known at the time**
- **October 2013 shutdown.** CPI moved from 10-16 to 10-30, and from 11-15 to 11-20. The rule sees the
  old date until the change was announced. This changes one entry week, 2013-10-14: the rule blocks
  it, as it would have then.
- **Unscheduled Fed calls.** Ten, three with a statement. They are recorded and no rule reads them,
  because nobody could know them in advance. Four fall within two sessions after an entry day.
- **Good Friday 2017.** CPI came out on 2017-04-14 with the market closed.

Entry weeks (first session of each week) in which each rule passes:

| Year | Weeks | Uptrend | VIX3M above VIX | Implied above realised | No event | All four |
|---|---|---|---|---|---|---|
| 2010 | 52 | 39 | 46 | 39 | 41 | 21 |
| 2011 | 52 | 32 | 43 | 35 | 41 | 22 |
| 2012 | 53 | 51 | 53 | 45 | 41 | 33 |
| 2013 | 52 | 52 | 49 | 36 | 38 | 26 |
| 2014 | 52 | 50 | 49 | 38 | 39 | 28 |
| 2015 | 52 | 39 | 47 | 29 | 41 | 19 |
| 2016 | 52 | 41 | 49 | 39 | 40 | 24 |
| 2017 | 52 | 52 | 52 | 43 | 41 | 36 |
| 2018 | 53 | 41 | 40 | 22 | 41 | 16 |
| 2019 | 52 | 45 | 47 | 37 | 38 | 23 |
| **All** | **522** | **442** | **475** | **363** | **401** | **248** |

- **The volatility column uses the E33.3 option file**, chosen for this test in D217. Multiplying its
  bid-ask spreads by 1.5, as D217 asks, changes no rule outcome in any of the 522 weeks.
- **One week is unknown:** 2019-09-03 has no option quotes in that file, so the rule does not pass.
- **31 weeks in 2010-2012 have expiries on one side of 30 days only.** Implied volatility then comes
  from the nearest one, 31 to 39 days out, as the live code does. 15 of them pass all four rules.

## 5. How it was checked

- The rule outcomes for 2020-2023 were recomputed with the changed code: 1,040 of 1,040 rows equal
  the published run.
- A separate calculation of the rules from the raw files agrees in every week it could read. It
  covers three rules in all 522 weeks and the volatility rule in 490. It has no answer for the 31
  one-sided weeks and the one without quotes.
- Fed dates from 2009-04 on match what the minutes of the meeting before announced. CPI dates match
  what the release before announced, except the shutdown.

## 6. Left for E33.6

- `arc research index --validation` still refuses to run: the spec must name the option history
  (`lambdaclass`, D217) and apply the 1.5 to its spreads.
- Done in E33.9 (D219): the stored 2018-2022 closes are corrected, and the published 2020-2023 verdict
  stands.

```
.venv/bin/python scripts/index_inputs_2009.py fetch
.venv/bin/python scripts/index_inputs_2009.py check --quotes-from lambdaclass
```
