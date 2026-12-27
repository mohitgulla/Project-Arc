# Index entry rules: four pre-set filters (E30.4, D146)

Dev data only: weekly entries 2020-01-01 to 2023-12-31. No 2024+ outcome was read.

## 1. Result

**One cell passes: the SPY put spread when all four rules agree.** No single rule passes, and the
combination does not pass on QQQ or IWM.

- **Return:** +6.1% of max loss per trade, delta-adjusted [90% CI +3.9, +8.6], corrected
  [+1.2, +11.4]. Without rules: +1.2.
- **The other conditions:** +5.6 at the 0.5 fill, positive in 4 of 4 years, drawdown 9%.
- **It is a thin pass.** It rests on 71 trades without a single full loss. The unfiltered book had
  12 in 203. That record is too short to measure how often a full loss happens (section 5).
- **It weakens under checks.** With the rules read one session earlier, which is closer to live,
  the corrected interval is [-2.2, +10.8] and includes 0.

By the pre-set rule this cell can go to E30.7. The checks do not change that, but they are a
reason to expect less than +6.1.

## 2. What was tested

- **Trade:** the one cell E30.3 forwarded: put credit spread, 16-delta short leg, $5 wide, 30 DTE,
  held to expiry, entered at the close of the first session of each week.
- SPY decides; QQQ and IWM are sign checks.
- **Fills:** mid +/- 0.25 x spread plus fees; the stress fill is 0.5 x spread.

| rule | enter only when | SPY entries kept |
|---|---|---|
| uptrend | SPY closed above its 200-session average | 142 of 203 |
| contango | VIX3M is above VIX | 188 |
| iv_over_rv | the ETF's 30-day implied vol is above its 20-session realised vol | 139 |
| no_event | no Fed decision or CPI release today or in the next 2 sessions | 146 |
| all_four | all of the above | 71 |

- Rules and thresholds were committed before any result (`14624ef7`). Each threshold is the zero
  of its input or the card's own number, so none was tuned.
- Decisions come from the E31.1 evaluator, the one live will use. No input was missing.
- **Correction:** Bonferroni over 272 cells: the 252 counted by E30.3 plus 20 new ones here.
- CI: bootstrap over two-month blocks. Drawdown: $5,000 account, 1 contract, at most 4 open.

## 3. Every cell

Mean per trade, % of max loss. "ALL" pools the three ETFs and has no single account, so no
drawdown.

| ETF | rule | n | win % | net | delta-adj | 90% CI | corrected CI | delta-adj, 0.5 fill | delta-adj 2020 / 21 / 22 / 23 | drawdown % | passes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| SPY | no rule | 203 | 92 | +3.4 | +1.2 | [-1.2, +3.7] | [-4.5, +6.2] | +0.6 | +0.2 / +2.4 / +0.0 / +2.3 | 38 | no |
| SPY | uptrend | 142 | 93 | +3.7 | +2.2 | [-0.2, +4.6] | [-3.9, +7.1] | +1.6 | +0.3 / +2.4 / +1.0 / +3.8 | 40 | no |
| SPY | contango | 188 | 93 | +3.8 | +1.8 | [-0.6, +4.3] | [-3.8, +6.9] | +1.2 | +2.6 / +2.4 / +0.0 / +2.3 | 38 | no |
| SPY | iv_over_rv | 139 | 94 | +5.2 | +2.1 | [-0.4, +4.4] | [-4.1, +6.7] | +1.4 | +2.8 / +4.3 / -3.9 / +3.0 | 37 | no |
| SPY | no_event | 146 | 91 | +2.9 | +1.2 | [-1.6, +4.2] | [-5.3, +7.1] | +0.6 | -0.8 / +1.4 / +0.8 / +4.0 | 42 | no |
| SPY | **all_four** | 71 | 97 | +9.1 | +6.1 | [+3.9, +8.6] | [+1.2, +11.4] | +5.6 | +5.8 / +4.4 / +17.2 / +7.2 | 9 | **yes** |
| QQQ | no rule | 196 | 92 | +4.2 | +0.2 | [-3.2, +3.5] | [-8.0, +7.0] | -0.5 | -0.5 / +3.3 / -2.0 / -0.1 | 47 | no |
| QQQ | uptrend | 136 | 93 | +4.8 | +0.6 | [-2.9, +4.1] | [-7.7, +7.8] | +0.1 | +0.3 / +3.3 / -33.9 / +1.9 | 37 | no |
| QQQ | contango | 183 | 92 | +4.2 | +0.5 | [-3.0, +4.0] | [-8.1, +7.5] | -0.1 | +0.9 / +3.3 / -2.3 / -0.1 | 61 | no |
| QQQ | iv_over_rv | 125 | 93 | +4.8 | +0.2 | [-3.6, +3.8] | [-8.4, +7.6] | -0.3 | -1.2 / +6.3 / -7.2 / -1.0 | 31 | no |
| QQQ | no_event | 141 | 90 | +2.7 | -1.0 | [-4.9, +2.9] | [-10.2, +6.8] | -1.6 | -1.5 / +1.8 / -2.8 / -1.0 | 56 | no |
| QQQ | all_four | 68 | 94 | +6.4 | +3.1 | [-0.5, +7.2] | [-4.5, +11.5] | +2.6 | +0.9 / +6.7 / no trade / +1.5 | 19 | no |
| IWM | no rule | 203 | 88 | +0.2 | -0.6 | [-3.7, +3.1] | [-8.0, +6.6] | -1.2 | -3.5 / +5.0 / +1.9 / -6.2 | 48 | no |
| IWM | uptrend | 141 | 85 | -2.4 | -1.8 | [-6.0, +3.0] | [-11.9, +7.2] | -2.3 | -4.8 / +5.0 / -11.9 / -5.7 | 51 | no |
| IWM | contango | 188 | 88 | +0.9 | +0.3 | [-3.0, +3.8] | [-7.5, +7.0] | -0.2 | +0.2 / +5.0 / +1.8 / -6.2 | 36 | no |
| IWM | iv_over_rv | 143 | 87 | -1.0 | -1.1 | [-5.3, +3.2] | [-10.8, +7.2] | -1.6 | -6.4 / +5.5 / +0.6 / -6.3 | 37 | no |
| IWM | no_event | 145 | 88 | +1.2 | +0.4 | [-2.9, +4.0] | [-7.1, +7.7] | -0.1 | -4.0 / +5.6 / +3.2 / -2.6 | 39 | no |
| IWM | all_four | 69 | 90 | +2.9 | +2.9 | [-2.1, +6.8] | [-8.8, +10.4] | +2.4 | -1.3 / +7.3 / +8.5 / +0.1 | 30 | no |
| ALL | no rule | 602 | 91 | +2.5 | +0.3 | [-2.1, +2.9] | [-5.4, +5.4] | -0.4 | -1.3 / +3.6 / -0.0 / -1.3 | - | - |
| ALL | uptrend | 419 | 90 | +2.0 | +0.3 | [-2.2, +3.1] | [-6.2, +5.6] | -0.2 | -1.4 / +3.6 / -13.0 / +0.0 | - | - |
| ALL | contango | 559 | 91 | +3.0 | +0.9 | [-1.5, +3.5] | [-4.8, +6.0] | +0.3 | +1.2 / +3.6 / -0.1 / -1.3 | - | - |
| ALL | iv_over_rv | 407 | 91 | +2.9 | +0.4 | [-2.4, +3.1] | [-6.2, +5.9] | -0.2 | -1.5 / +5.3 / -2.8 / -1.2 | - | - |
| ALL | no_event | 432 | 90 | +2.3 | +0.2 | [-2.6, +3.2] | [-6.1, +6.2] | -0.4 | -2.1 / +2.9 / +0.4 / +0.1 | - | - |
| ALL | all_four | 208 | 94 | +6.2 | +4.1 | [+1.5, +6.6] | [-1.7, +9.1] | +3.6 | +1.8 / +6.2 / +12.9 / +3.0 | - | - |

- **In dollars:** the passing cell made $42 net per contract and trade, about 18 trades a year.
  SPY shares with the same entry delta made +3.4% against its +9.1% net.
- **2022 says almost nothing:** the rules allowed 2 SPY trades that year. The other three years
  are each positive, so the year condition holds without it.

## 4. Do the rules add return, or only trade less?

Two checks on SPY, delta-adjusted:

- **Fired against skipped:** the mean on days the rule fired less the mean on days it did not.
- **Rotations:** the rule's own fire pattern shifted to every other starting week, so it trades as
  often and in the same clusters, at the wrong times. The columns give the share of shifts that
  did at least as well. Trading less without timing gives about 50%.

| rule | fired | skipped | gap | 90% CI | corrected CI | shifts with the return or more | shifts with the drawdown or less |
|---|---|---|---|---|---|---|---|
| uptrend | +2.2 | -1.1 | +3.2 | [-1.4, +8.5] | [-6.6, +15.1] | 18% | 71% |
| contango | +1.8 | -6.2 | +8.0 | [+0.5, +16.6] | [-6.0, +24.5] | 8% | 27% |
| iv_over_rv | +2.1 | -0.7 | +2.7 | [-2.4, +7.0] | [-7.3, +12.9] | 18% | 39% |
| no_event | +1.2 | +1.2 | +0.0 | [-3.9, +4.4] | [-8.5, +10.4] | 52% | 72% |
| all_four | +6.1 | -1.4 | +7.6 | [+3.5, +11.8] | [-0.3, +17.2] | 1% | 2% |

- **The combination does more than trade less.** Only 1% of shifts match its return and 2% its
  drawdown. After the correction the gap just includes 0.
- **The event rule alone adds nothing** on SPY, and its fired days are worse on QQQ (-4.1).
- **Contango** skips only 15 days, so its gap rests on very few trades.
- On QQQ and IWM the combination's gap is also positive (+4.4 and +5.3), but both 90% CIs reach
  just below 0. 12% and 10% of shifts match the return.

## 5. How far to trust the pass

These checks were written after the pass was seen, each before its own output. They view 9 more
cells, so their intervals are corrected for 281.

**Few losses, by a small margin.** Of the 12 full losses in the unfiltered SPY book, the rules
skipped all 12: 6 were blocked by iv_over_rv, 5 by uptrend, 3 by no_event and 2 by contango (some
by two rules).

- Two of them, 2020-02-10 and 2020-02-18, were blocked only because implied vol was 1.1 points
  below realised. On QQQ the same two days passed the rules and lost everything. With both added
  back, the SPY cell still has a corrected interval above 0: +5.5 [+0.7, +10.9].
- A bootstrap cannot draw a loss that is not in the sample, so the CI is too narrow. With 0 full
  losses in 71 trades, the true rate could be up to 4.1% (one-sided 95% bound), or 11.4% after the
  correction. The mean reaches 0 at 9.3%. So this test alone does not rule out zero edge after the
  correction.

**Other entry days.** Same trade and rules, entered on a later session of the week:

| session of the week | n | full losses | delta-adj | corrected CI | drawdown % | no rule, delta-adj | would pass |
|---|---|---|---|---|---|---|---|
| 1st (the study) | 72 | 0 | +6.2 | [+1.2, +11.5] | 9 | +1.3 | yes |
| 2nd | 67 | 1 | +3.3 | [-3.9, +9.9] | 14 | +0.4 | no |
| 3rd | 71 | 0 | +4.3 | [-1.4, +9.4] | 12 | -2.7 | no |
| 4th | 91 | 2 | +5.7 | [+1.2, +11.5] | 21 | -0.9 | no (drawdown) |
| 5th | 72 | 0 | +5.2 | [+1.3, +10.5] | 8 | +3.1 | yes |

The rules improve the mean on all five days, so this is not an accident of Mondays. The five
rows share the same weeks, so they are not five independent confirmations. (72 instead of 71:
this split also counts the partial first week of 2020.)

**Rules read one session earlier.** The study reads the same close it trades at, which live cannot
do. With SPY, VIX and implied vol from the previous close: 64 trades, 1 full loss, +4.8 [+1.8,
+7.7], corrected [-2.2, +10.8], drawdown 10%. This version would not pass.

**Correctness.** All 1,040 SPY decisions were recomputed from raw files with separate code: no
difference. 120 trades were repriced from raw quotes: no difference. The corrected lower bound
stays between +1.2 and +2.9 across seeds and block lengths of 1 to 6 months.

## 6. What this means for E30.5 and E30.7

- **E30.7 has a dev candidate:** SPY put credit spread, 16-delta short, $5 wide, 30 DTE, hold to
  expiry, all four rules. Freeze it as tested; do not tune the thresholds or pick a weekday from
  section 5.
- **Decide before freezing:** whether the rules read the current close or the previous one. Live
  needs a version it can compute before it trades.
- **The holdout will be weak evidence.** At about 18 trades a year it gives roughly 50 trades.
  One full loss costs about ten average wins.
- **E30.5** starts its `prior_cells` from 281.

## 7. Limits

- One closing quote per day, and one crash and one bear market in four years.
- All 71 trades fall in 32 calendar months, and 69 of them in 2020, 2021 and 2023.
- The delta adjustment uses entry delta only. After a crash it can overstate the market's share of
  a capped loss: the 2020-02-18 SPY trade lost 100% net but scores about +7 delta-adjusted.
- The base cell was itself the best non-control result of E30.3, so its level is probably too high.
- Unscheduled Fed meetings (March 2020) are not in the calendar, since nobody knew them ahead.
- 4 late-2023 entry weeks are skipped because they settle in 2024.

## 8. Reproduce

```
python scripts/fetch_index_rule_inputs.py
arc backtest index --spec config/index_studies/entry-rules.yaml
python scripts/index_study_reprice.py <run-dir> --n 120
python scripts/index_entry_robustness.py <run-dir>
```

Run `entry-rules-dev-d6acfd91d857-20261227T000200`, code `14624ef7`. The run directory holds the
trades and decisions; it stays out of git.
