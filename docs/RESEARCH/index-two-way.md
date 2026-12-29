# Both directions: bearish spreads, a pullback rule, a two-way book (E30.9, D146)

Dev data only: weekly entries 2020-01-01 to 2023-12-31. No 2024+ outcome was read.

## 1. Result

**No cell passes. Adding the bearish side does not help the account.**

- **Bear calls added almost nothing and a lot of risk.** Over four years they added $127 to the
  $5,000 account, and the largest drawdown went from 6% to 28%. At the 0.5 fill they lost money.
- **Bear puts lost money:** -$616, with a drawdown of 38%.
- **Waiting for a downtrend did not fix them.** Both structures still lost net per trade: -4.3% of
  max loss for bear calls and -15.0% for bear puts. The losses came in the rebounds.
- **The pullback rule does not pass.** The put spread made +4.5 delta-adjusted on 33 trades, but
  the corrected interval is [-6.6, +13.3] and only 2 of 4 years are positive.

The frozen bullish strategy (E30.7) is unchanged. Nothing here needs a holdout.

## 2. What was tested

- **Trades:** $5 wide, 30 DTE, entered at the close of the first session of each week, held to
  expiry. SPY decides; QQQ and IWM are sign checks.
- **Fills:** mid +/- 0.25 x spread plus fees; the stress fill is 0.5 x spread.

| rule | tested on | enter only when |
|---|---|---|
| downtrend | bear call (16-delta short), bear put (50-delta long) | SPY closed below its 200-session average |
| downtrend_stress | the same two | the same, and VIX3M is below VIX |
| pullback | put spread (16-delta short) | SPY closed above its 200-session average and at least 5% below its highest close of 252 sessions |

- **Pass rule:** D146, plus at least 30 trades. Specs, rules, pass rule and the two-way book method
  were committed before any result (`c1289b2a`), then the entry counts (`fda0a4fa`). Each spec ran
  once.
- **Correction:** Bonferroni over 328 cells: 293 viewed before plus 35 new. The 35 are 28 study
  rows, 5 previous-close cells (section 7) and the 2 two-way books.
- CI: bootstrap over two-month blocks. Drawdown: $5,000 account, 1 contract, at most 4 open.

## 3. Entry counts

SPY trades per cell, counted before any result was seen.

| book | trades | 2020 / 21 / 22 / 23 | |
|---|---|---|---|
| bear call, no rule | 202 | 52 / 51 / 51 / 48 | |
| bear call, downtrend | 61 | 12 / 0 / 44 / 5 | |
| bear call, downtrend_stress | 10 | 7 / 0 / 3 / 0 | too few trades |
| bear put, no rule | 200 | 52 / 49 / 52 / 47 | |
| bear put, downtrend | 62 | 12 / 0 / 45 / 5 | |
| bear put, downtrend_stress | 10 | 7 / 0 / 3 / 0 | too few trades |
| put spread, pullback | 33 | 14 / 1 / 2 / 16 | |

- No entry day in 2021 was below the average. A year without a trade is not a positive year, so the
  downtrend cells needed 2020, 2022 and 2023 all positive. The rule was not relaxed.
- No decision had a missing input.

## 4. Verdict per cell

Mean per trade, % of max loss. "Full" counts trades that lost nearly everything.

**SPY**

| book | n | win % | full | net | delta-adj | 90% CI | corrected CI | delta-adj, 0.5 fill | delta-adj 2020 / 21 / 22 / 23 | drawdown % | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|
| bear call, no rule | 202 | 83 | 24 | -1.4 | +2.3 | [-4.3, +9.2] | [-15.1, +15.0] | +1.6 | -0.8 / +9.9 / +0.4 / -0.5 | 47 | no pass |
| bear call, downtrend | 61 | 80 | 9 | -4.3 | +1.4 | [-7.4, +11.5] | [-18.5, +20.4] | +0.5 | +7.9 / none / +2.7 / -26.3 | 30 | no pass |
| bear call, downtrend_stress | 10 | 80 | 1 | -2.2 | +22.1 | [+14.1, +42.4] | [+10.7, +44.9] | +19.6 | +13.9 / none / +41.0 / none | 19 | no pass: too few trades |
| bear put, no rule | 200 | 30 | 133 | -17.9 | -4.2 | [-20.4, +9.6] | [-43.8, +25.5] | -6.7 | -38.8 / -5.5 / +14.7 / +14.5 | 164 | no pass |
| bear put, downtrend | 62 | 35 | 38 | -15.0 | +1.4 | [-11.0, +12.7] | [-20.2, +25.8] | -1.9 | -19.2 / none / +4.2 / +25.0 | 47 | no pass |
| bear put, downtrend_stress | 10 | 10 | 9 | -89.4 | -29.3 | [-46.2, -20.7] | [-49.6, -18.4] | -34.7 | -26.3 / none / -36.4 / none | 40 | no pass: too few trades |
| put spread, no rule | 203 | 92 | 12 | +3.4 | +1.2 | [-1.2, +3.7] | [-4.6, +6.2] | +0.6 | +0.2 / +2.4 / +0.0 / +2.3 | 38 | no pass |
| put spread, pullback | 33 | 94 | 1 | +7.3 | +4.5 | [+0.7, +9.3] | [-6.6, +13.3] | +3.8 | -2.2 / -12.4 / +19.2 / +9.5 | 10 | no pass |

**The bear call in stress is not a hidden winner.** Its corrected interval is above 0, but:

- It has 10 trades: 7 from March and April 2020 and 3 from 2022.
- It lost money: -2.2 net. The +22.1 comes from the delta adjustment, which credits the trade for
  market moves against it using the entry delta. A spread's loss is capped, so after a sharp
  rebound that credit is too large.
- It also has only 2 positive years.

**QQQ and IWM (sign checks).** Net, then delta-adjusted. No cell passes.

| book | QQQ | IWM |
|---|---|---|
| bear call, no rule | -8.0 / -2.1 | -3.7 / -2.5 |
| bear call, downtrend | -10.8 / -5.4 | -3.9 / +1.7 |
| bear call, downtrend_stress (9 trades each) | -10.3 / +16.5 | -9.2 / +9.2 |
| bear put, no rule | -9.3 / +9.6 | -4.4 / -5.0 |
| bear put, downtrend | -0.5 / +15.7 | -15.2 / +6.5 |
| bear put, downtrend_stress (10 trades each) | -100.0 / -22.0 | -75.3 / -23.2 |
| put spread, pullback | +12.6 / +4.7 | -4.3 / -5.0 |

- Every bearish cell on all three ETFs lost money net.
- The pullback rule helps on QQQ and hurts on IWM.

## 5. Do the rules add anything?

SPY, delta-adjusted. "Shifts" moves the rule's fire pattern to every other starting week and gives
the share that did at least as well. Trading less without timing gives about 50%.

| book and rule | fired | skipped | gap | 90% CI | corrected CI | shifts with the return or more | shifts with the drawdown or less |
|---|---|---|---|---|---|---|---|
| bear call, downtrend | +1.4 | +2.7 | -1.3 | [-15.3, +11.2] | [-32.4, +28.8] | 59% | 34% |
| bear call, downtrend_stress | +22.1 | +1.2 | +20.8 | [+8.2, +40.8] | [-9.5, +52.3] | 7% | 69% |
| bear put, downtrend | +1.4 | -6.7 | +8.1 | [-12.3, +32.9] | [-33.9, +68.2] | 25% | 22% |
| bear put, downtrend_stress | -29.3 | -2.9 | -26.4 | [-52.5, +0.6] | [-72.1, +32.1] | 82% | 95% |
| put spread, pullback | +4.5 | +0.6 | +3.9 | [-2.4, +8.6] | [-19.7, +14.6] | 17% | 19% |

For bear calls the downtrend rule does no better than chance. No gap is above 0 after the
correction.

## 6. Losses and rebounds

A bear call lost at most $440 and a bear put at most $258. The damage came from several in a row.

Downtrend books, trades entered between the low and the high of each SPY rebound:

| rebound | bear call: trades, full losses, net $ | bear put: trades, full losses, net $ |
|---|---|---|
| 2020-03-23 to 2020-06-08 | 10, 3, -1,111 | 10, 10, -1,943 |
| 2022-03-14 to 2022-03-29 | 2, 0, +131 | 2, 1, -290 |
| 2022-06-16 to 2022-08-16 | 9, 3, -932 | 9, 6, -384 |
| 2022-10-12 to 2022-11-30 | 6, 0, +415 | 7, 5, -580 |

- **SPY stays below its 200-session average for weeks after a low.** The rule keeps selling into the
  recovery. All 10 bear puts entered in the 2020 rebound lost everything.
- **6 of the 9 full bear call losses** were entered in the 2020 and summer 2022 rebounds. The other
  3 were entered in January and October 2023, also ahead of rallies.
- The March and October 2022 rebounds did not hurt the bear calls.
- Bear call full losses by entry: 2020-03 (1), 2020-05 (2), 2022-07 (3), 2023-01 (1), 2023-10 (2).

## 7. Rules read at the previous close

Robustness only, SPY. VIX and SPY come from the session before the entry.

| book | n | net | delta-adj | 90% CI | corrected CI | drawdown % |
|---|---|---|---|---|---|---|
| bear call, downtrend | 65 | -3.1 | +1.3 | [-5.7, +11.2] | [-15.2, +20.3] | 32 |
| bear call, downtrend_stress | 9 | -4.0 | +3.2 | too few months | too few months | 16 |
| bear put, downtrend | 66 | -11.7 | +1.9 | [-11.0, +15.6] | [-22.7, +33.2] | 50 |
| bear put, downtrend_stress | 9 | -31.0 | -16.3 | too few months | too few months | 29 |
| put spread, pullback | 33 | +6.0 | +3.7 | [-2.9, +8.2] | [-17.3, +10.9] | 18 |

The verdicts are the same. The bear call in stress drops from +22.1 to +3.2 when read one day
earlier, which shows how little its 10 trades prove.

## 8. The two-way book

One $5,000 account from 2020-01-06 to 2023-12-29, 1 contract per trade, at most 4 open. The bullish
leg is E30.4's `all_four` put spread; the bearish leg uses `downtrend`. Both books were fixed before
the run. All cash earns the T-bill rate. Drawdown is from the running peak at each close, not from
the starting $5,000 as in the pass rule.

| account | end value | annual return | max drawdown | worst month | days with a position | end value, no interest | end value, 0.5 fill |
|---|---|---|---|---|---|---|---|
| put spread alone | $8,476 | +14.2% | 5.8% | -1.8% (2021-11) | 65% | $7,908 | $8,305 |
| put spread + bear call | $8,644 | +14.8% | 27.5% | -10.2% (2020-04) | 94% | $8,034 | $8,271 |
| put spread + bear put | $7,824 | +11.9% | 38.1% | -16.2% (2020-05) | 94% | $7,292 | $7,235 |
| $5,000 in SPY, dividends reinvested | $7,823 | +11.9% | 33.8% | -12.6% (2020-03) | 100% | - | - |

Trade P&L by leg and entry year (number of trades), 0.25 fill:

| leg | 2020 | 2021 | 2022 | 2023 | total |
|---|---|---|---|---|---|
| put spread (the same in every book) | +$762 (17) | +$1,013 (26) | +$98 (2) | +$1,034 (25) | +$2,908 (70) |
| bear call | -$590 (10) | none | +$1,343 (37) | -$627 (3) | +$127 (50) |
| bear put | -$1,816 (10) | none | +$1,833 (37) | -$632 (3) | -$616 (50) |

- **The bearish side earned money in 2022 only,** the one long bear market in the data, and gave
  back nearly all of it (bear calls) or all of it (bear puts) in 2020 and 2023.
- **The extra $168 at the end is not worth the risk:** 0.6 points a year for a drawdown almost five
  times as large. With 0.5 fills the bear calls lower the end value.
- **It does not hedge.** The put spread's rules already keep it out of downtrends (2 trades in
  2022), so there were few bullish losses to offset.
- **Do not read the first row as a forecast.** The put spread's rules were picked on these same
  years, and its 71 trades hold no full loss (`index-entry-rules.md`, section 5). E30.7 tests it.

## 9. What this means

- **Keep the strategy bullish only.** In a downtrend it stays in cash.
- **No bearish cell goes to a holdout,** and neither does the pullback rule.
- **Not shown:** that bearish spreads can never work. The data hold one crash and one bear market,
  and the intervals are wide. They give no reason to trade them.
- **Any later dev study** takes its count from the trial log (E33.2): 328 after this study.

## 10. Limits

- One closing quote per day. The rules read the same close the trade fills at.
- The delta adjustment uses entry delta only. After large moves it is misleading for capped trades,
  so this report shows net returns next to it.
- The downtrend cells rest on 2022: 44 of 61 bear call entries.
- Early assignment and the risk of finishing between the strikes are ignored. A bear call can be
  assigned early before a dividend.
- 4 late-2023 entry weeks are skipped because they settle in 2024. The account sits in cash then.

## 11. Reproduce

```
arc research two-way counts
arc research index --spec config/index_studies/two-way-bear.yaml
arc research index --spec config/index_studies/two-way-pullback.yaml
python scripts/index_study_reprice.py <run-dir> --n 5000
arc research two-way detail <bear-run> <pullback-run> <entry-rules-run>
```

Runs `two-way-bear-dev-1ecf6e5dc663-20261227T153548` and
`two-way-pullback-dev-e19548ae0857-20261227T153620`, code `fda0a4fa`. All 1,803 trades were
repriced from raw quotes with separate code: no difference. All 1,872 rule decisions were
recomputed from raw closes with separate code: no difference. The run directories stay out of git.
