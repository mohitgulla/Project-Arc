# The gaps between the tested trade and the real one (E33.5, D200)

Entries 2020-01-01 to 2023-12-31, SPY only. No 2010-2019 or 2024+ outcome was read.

**These years are heavily used.** 359 versions have now been tested on them, and the four rules were
chosen on them. A good number here is not new evidence. This study can only show what a gap costs.

## 1. Result

**Closing the day before expiry keeps the average above zero, but the trade no longer passes.**

- **Close before expiry** (the real SPY rule): the average falls from +6.1 to **+4.0**. The corrected
  range goes from [+1.1, +11.5] to **[-1.0, +8.1]**, so it now includes zero. With the rules read at
  the previous close it goes from +4.8 to +4.3, and neither passes.
- **Two trades cause most of the drop.** They were deep in loss the day before expiry and recovered
  on the last day (section 4). Without them the cost is about $4 a trade.
- **Width 0.7% of price** (what $5 is today) is the weakest version: **+2.1**, and +1.1 at the higher
  cost. Even the uncorrected range includes zero. With the previous close it is +4.2. It could be
  built in only 46 of the 71 weeks (42 of 64).
- **Width 1.2% of price** (for 2010-2019) behaves like the $5 trade on the same weeks: a difference of
  0.0 to 0.1.
- **One new row passes, and it should not be trusted.** 1.2% with the previous close shows +5.5,
  corrected [+0.3, +10.0]. The width could not be built in the week of 2020-02-24, which holds the
  only full loss. On the same 52 weeks the $5 trade makes +5.4.
- **Cash settlement** (stand-in for XSP) is the old result: +6.1. It stays above zero with 3 times the
  entry spread (+5.1). **It uses SPY prices and SPY costs, not XSP quotes.**

The card's stop rule (average at zero or below after closing early) is **not** met.

## 2. What was tested

The trade of E30.4: weekly SPY put spread, 16-delta short put, 30 days, only when all four rules hold.
One thing changes at a time. Nothing was tuned.

| version | width | exit |
|---|---|---|
| Cash settlement | $5 | held, settled at SPY's close on expiry day, no assignment |
| Close before expiry | $5 | at the close of the session before expiry, paying spread and fees again |
| Today's width | 0.7% of SPY's price | same early close |
| 2010-2019 width | 1.2% of SPY's price | same early close |

- **Percent widths:** the long strike is the listed one nearest the target, at least $1 away. If it is
  more than $0.50 off, the next short strike within 5 delta points is tried, and then the week is
  skipped. The 1.2% version has no $500 loss limit, because the limit would drop the weeks when SPY was
  dearest. 4 of its trades risk more than $500.
- **Rules read twice:** at the entry day's close, and at the previous close. Live can only do the
  second. Prices and volatility are then a day older; Fed and CPI days still count from the entry day.
- **Counting:** 12 cells, 9 of them new. The three held cells were already in the log. The two specs,
  the code and the table script were committed before the first run.

## 3. Numbers

Average per trade in % of max loss. Pairs are at 25% / 50% of the bid-ask spread per leg; single
figures use 25%. Ranges are after the market's move. "Corrected" allows for 359 versions.

| trade | rules read at | trades | full losses | lost half or more | net | after market move | 90% range | corrected range |
|---|---|---|---|---|---|---|---|---|
| $5, cash settlement | close | 71 | 0 | 0 | +9.1 / +8.6 | +6.1 / +5.6 | [+3.9, +8.6] | [+1.1, +11.5] |
| $5, cash settlement | previous close | 64 | 1 | 1 | +7.9 / +7.3 | +4.8 / +4.2 | [+1.8, +7.7] | [-2.2, +10.9] |
| $5, closed the day before | close | 71 | 0 | 2 | +6.3 / +5.7 | +4.0 / +3.3 | [+1.8, +5.9] | [-1.0, +8.1] |
| $5, closed the day before | previous close | 64 | 1 | 1 | +6.8 / +6.0 | +4.3 / +3.5 | [+1.7, +6.7] | [-2.3, +9.0] |
| 0.7%, closed the day before | close | 46 | 0 | 2 | +4.8 / +3.7 | +2.1 / +1.1 | [-1.5, +5.2] | [-6.8, +8.4] |
| 0.7%, closed the day before | previous close | 42 | 0 | 0 | +9.0 / +7.9 | +4.2 / +3.2 | [+1.5, +6.7] | [-2.1, +8.9] |
| 1.2%, closed the day before | close | 60 | 0 | 2 | +5.8 / +5.2 | +3.8 / +3.2 | [+1.2, +6.2] | [-2.3, +8.7] |
| 1.2%, closed the day before | previous close | 52 | 0 | 0 | +8.6 / +8.0 | +5.5 / +4.9 | [+3.3, +7.7] | [+0.3, +10.0] |

A full loss is a net loss of at least 90% of the most the trade could lose.

One contract in a $5,000 account. The break-even rate is the share of full losses that brings the
average to zero: first from each trade's own credit and width, then from what the winners really kept.

| trade | rules read at | net a trade | median max loss | drawdown, 1 open | drawdown, 2 open | taken with 2 open | $ a year, 2 open | break-even, own credit | break-even, after closing |
|---|---|---|---|---|---|---|---|---|---|
| $5, cash settlement | close | $42 | $457 | $358 (7%) | $407 (8%) | 44 of 71 | $473 / $448 | 8.8% | 8.7% |
| $5, cash settlement | previous close | $36 | $457 | $489 (10%) | $489 (10%) | 40 of 64 | $313 / $288 | 8.7% | 8.7% |
| $5, closed the day before | close | $29 | $457 | $483 (10%) | $491 (10%) | 44 of 71 | $361 / $329 | 8.8% | 8.4% |
| $5, closed the day before | previous close | $31 | $457 | $528 (11%) | $528 (11%) | 40 of 64 | $275 / $236 | 8.7% | 8.4% |
| 0.7%, closed the day before | close | $13 | $270 | $318 (6%) | $431 (9%) | 32 of 46 | $142 / $123 | 9.4% | 8.9% |
| 0.7%, closed the day before | previous close | $22 | $270 | $141 (3%) | $213 (4%) | 30 of 42 | $188 / $169 | 9.4% | 9.0% |
| 1.2%, closed the day before | close | $27 | $456 | $483 (10%) | $491 (10%) | 38 of 60 | $289 / $266 | 8.8% | 8.4% |
| 1.2%, closed the day before | previous close | $38 | $456 | $216 (4%) | $279 (6%) | 34 of 52 | $342 / $321 | 8.8% | 8.5% |

**Cash settlement with a wider spread at entry.** Settlement itself has no spread. This changes the
cost only, on the same trades, so it adds no version.

| rules read at | entry spread | net | after market move | corrected range | $ a year, 2 open | break-even |
|---|---|---|---|---|---|---|
| close | 1x | +9.1 / +8.6 | +6.1 / +5.6 | [+1.1, +11.5] | $473 / $448 | 8.8% / 8.3% |
| close | 2x | +8.6 / +7.6 | +5.6 / +4.6 | [+0.6, +11.1] | $448 / $397 | 8.3% / 7.4% |
| close | 3x | +8.1 / +6.5 | +5.1 / +3.6 | [+0.1, +10.6] | $422 / $346 | 7.9% / 6.5% |
| previous close | 1x | +7.9 / +7.3 | +4.8 / +4.2 | [-2.2, +10.9] | $313 / $288 | 8.7% / 8.2% |
| previous close | 2x | +7.3 / +6.2 | +4.2 / +3.1 | [-2.7, +10.6] | $288 / $239 | 8.2% / 7.3% |
| previous close | 3x | +6.8 / +5.1 | +3.7 / +2.1 | [-3.2, +10.1] | $264 / $190 | 7.8% / 6.3% |

## 4. The same weeks, one change at a time

| change | rules read at | shared trades | difference after market move | 90% range | $ a trade |
|---|---|---|---|---|---|
| Close the day before, instead of holding | close | 71 | -2.1 | [-4.7, -0.3] | -12.8 |
| Close the day before, instead of holding | previous close | 64 | -0.4 | [-1.4, +0.2] | -4.9 |
| 0.7% wide, instead of $5 | close | 46 | -0.8 | [-1.3, -0.4] | -11.6 |
| 0.7% wide, instead of $5 | previous close | 42 | -0.4 | [-0.9, -0.0] | -18.8 |
| 1.2% wide, instead of $5 | close | 60 | +0.0 | [-0.1, +0.1] | +0.4 |
| 1.2% wide, instead of $5 | previous close | 52 | +0.1 | [-0.0, +0.2] | -0.4 |

**The two trades behind the early-close result** (rules read at the close):

| entry | held to expiry | closed the day before |
|---|---|---|
| 2020-02-03 | +$48 | -$265 |
| 2023-09-05 | -$4 | -$325 |

SPY jumped on expiry day both times. They make up $634 of the $906 difference. The other 69 trades
lose about $4 each: under $1 is spread and fees, the rest is value still left in the spread.
The previous-close rules did not enter either week, which is why their gap is small.

**All 203 weeks, without the rules,** say the same with more trades. This is the best evidence here
that closing early has a real cost: +1.2 becomes -0.5, a gap of -1.7 with a 90% range of
[-2.9, -0.8]. Full losses fall from 12 to 9, but 13 trades instead of 12 lose half or more. Closing
early does not remove the big losses. It moves them a day.

## 5. Skipped weeks

| trade | rules read at | rule-pass weeks | settle in 2024 | width not available | trades |
|---|---|---|---|---|---|
| $5, both exits | close | 74 | 3 | 0 | 71 |
| $5, both exits | previous close | 67 | 3 | 0 | 64 |
| 0.7% | close | 74 | 3 | 25 | 46 |
| 0.7% | previous close | 67 | 3 | 22 | 42 |
| 1.2% | close | 74 | 3 | 11 | 60 |
| 1.2% | previous close | 67 | 3 | 12 | 52 |

Strikes near the trade were often $5 apart in 2020 and 2021, so most skipped weeks are early ones. In
the previous-close weeks **both percent widths skip the only full loss**. Their "0 full losses" there
comes from the strike list, not from the rule.

## 6. What this means for E33.6

1. **The early close is the version to freeze** for SPY (decision 2). It costs money but does not
   turn the average negative, so E33.6 can go ahead.
2. **Skipped weeks can hide losses.** 2010-2019 has coarser strikes, so it will skip more. The frozen
   rule should say what happens in a week whose width is not listed, and the report should show what
   the nearest listed width would have done.
3. **Counting full losses is not enough when closing early.** Two trades lost 59% and 71% of the
   maximum and count as no full loss. Together they cost as much as 1.3 full losses. The pass rule
   should also use the size of losses, for example total losses divided by max loss.
4. **Today's width is the weak point.** A pass at 1.2% says little about 0.7%, where costs take
   about 1.7 times the share of max loss.
5. **Cash settlement is worth pursuing, if XSP's spread is close to SPY's.** It avoids the early-close
   cost. With the rules read at the close it still beats closing SPY early at 3 times the entry spread
   (+5.1 against +4.0). At the previous close the advantage is gone at 2 times (+4.2 against +4.3).
   Real XSP quotes have to settle this (E38).

## 7. Limits

- One closing quote per day. The early close is priced at the 16:00 quote; live starts closing that
  afternoon.
- 71 trades overlap and fall in few separate periods. No row can rule out a full-loss rate above
  break-even.
- Holding to expiry ignores early assignment and finishing between the strikes. Cash settlement would
  remove both; SPY would not.
- The market's move is removed with the entry delta only. For the early close it uses the move up to
  that day.
- 4 late-2023 weeks are skipped because they settle in 2024. The rules passed in 3 of them.
- **Some stored SPY closes of 2018-2022 are wrong** (found in E33.4). E33.9 reran the held $5 trade
  with correct ones: +6.10 instead of +6.11 ([report](index-closes-official.md)). They set the held
  trade's settlement and the market-move adjustment, not the option prices of the early close. On the
  entry and exit days of the rule-filtered $5 trades, about a third are off by more than $0.01. The
  largest gap is $1.15, and at most $0.19 on the days of the two trades in section 4. The effect on
  the averages was not computed.

## 8. Reproduce

```
arc research index --spec config/index_studies/live-gaps-expiry.yaml
arc research index --spec config/index_studies/live-gaps-width.yaml
python scripts/index_live_gaps.py <expiry-run> <width-run>
python scripts/index_study_reprice.py <run-dir> --n 1000
```

Runs `live-gaps-expiry-dev-6c1aa39d4ec3-20261228T224207` (code `2ac320b3`) and
`live-gaps-width-dev-3426bd0c5174-20261228T224222` (code `af35b27f`). The last script repriced all 714
trades from raw quotes with separate code: no difference in price and none in exit day. The held cells
match E30.4. The run directories stay out of git.
