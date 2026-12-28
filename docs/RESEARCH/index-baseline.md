# Baseline index structures, no filters (E30.3, D146)

Dev data only: weekly entries 2020-01-01 to 2023-12-31. No 2024+ outcome was read.

## 1. Result

**No cell passes.** None of the 72 single-underlying cells has a delta-adjusted return whose
90% CI is above 0, even before the correction for the number of cells.

- **Market direction explains the profit.** The best net SPY result, the 30-DTE call debit
  held to expiry, made +12.2% of max loss per trade. Without its market exposure that is +1.0
  [-9.0, +13.4], and all of it came from 2020.
- **The best candidate is small and unproven.** The SPY 16-delta put spread, 30 DTE, held to
  expiry: +1.2 delta-adjusted [-1.2, +3.7], corrected [-4.5, +6.2].
- **It also fails on drawdown:** 38% of $5,000 against a limit of 20%.
- **The early exit did not add return.** On SPY it improved 4 of 12 cells. It cut drawdown in
  all 12.

The stop rule ("all delta-adjusted CI upper bounds below 0") is not met: the data are too
noisy to rule an edge out. So one cell goes forward (section 6).

## 2. What was tested

- $5-wide spreads on SPY (decides), QQQ and IWM (sign checks), at 14, 30 and 45 DTE.
- Put credit spread with a 16- or 30-delta short leg, call debit spread with a 50-delta long
  leg, and a 16-delta iron condor as control.
- **Hold:** to expiry. **Managed:** close at the first daily close with a gain of 50% of the
  credit received (or of the debit paid), else at 21 DTE (5 DTE for 14-DTE entries).
- Fills at mid +/- 0.25 x spread plus fees; the stress fill is 0.5 x spread.
- **Correction:** Bonferroni over 252 cells: 96 here (72 plus 24 pooled rows) and 156 viewed
  before. The 156 are 72 harness-check cells not repeated here and 84 pilot rows.
- CI: bootstrap over two-month blocks, because 45-DTE trades overlap.
- The cells, exits, drawdown method and pass rule were committed before the run.

**Drawdown:** one cell alone in a $5,000 account, one contract per trade, at most 4 open, marked
at every close. Entries are skipped while 4 are open. It is a share of the starting $5,000, so
values above 100% are possible and mean the account would have been wiped out.

## 3. SPY

Mean per trade, % of max loss, sorted by delta-adjusted return. Cost share is fees and slippage
as % of the credit or debit. "SPY shares" is the same dollars held in SPY over the same days.

| structure | DTE | exit | n | win % | avg win / loss | cost share % | net | delta-adj | 90% CI | corrected CI | delta-adj, 0.5 fill | SPY shares | T-bill | drawdown % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| condor 16d (control) | 30 | hold | 201 | 77 | +28 / -85 | 4.9 | +2.1 | +3.8 | [-5.6, +13.5] | [-19.5, +20.8] | +2.2 | -2.0 | +0.16 | 56 |
| put credit 16d | 30 | hold | 203 | 92 | +11 / -81 | 5.9 | +3.4 | +1.2 | [-1.2, +3.7] | [-4.5, +6.2] | +0.6 | +2.5 | +0.16 | 38 |
| call debit 50d | 30 | hold | 200 | 60 | +81 / -92 | 2.0 | +12.2 | +1.0 | [-9.0, +13.4] | [-17.3, +33.6] | -0.8 | +13.1 | +0.16 | 112 |
| put credit 30d | 45 | hold | 203 | 81 | +25 / -87 | 3.0 | +4.0 | +0.3 | [-3.9, +5.3] | [-9.5, +9.9] | -0.5 | +4.7 | +0.22 | 66 |
| put credit 16d | 45 | hold | 202 | 91 | +11 / -95 | 4.3 | +1.8 | -0.2 | [-3.4, +3.7] | [-8.9, +6.5] | -0.7 | +2.5 | +0.22 | 51 |
| put credit 16d | 14 | managed | 195 | 87 | +6 / -31 | 6.8 | +1.3 | -0.3 | [-1.5, +0.8] | [-3.1, +1.8] | -0.9 | +1.6 | +0.02 | 16 |
| condor 16d (control) | 14 | managed | 183 | 67 | +14 / -32 | 5.3 | -0.7 | -0.4 | [-4.1, +3.2] | [-9.5, +6.6] | -1.7 | -0.5 | +0.03 | 25 |
| put credit 16d | 45 | managed | 202 | 84 | +6 / -25 | 9.4 | +0.8 | -0.6 | [-2.3, +0.7] | [-5.3, +1.4] | -1.6 | +1.5 | +0.07 | 38 |
| call debit 50d | 14 | hold | 204 | 52 | +100 / -89 | 1.1 | +9.0 | -0.8 | [-8.3, +7.4] | [-15.6, +18.4] | -1.8 | +11.3 | +0.07 | 91 |
| put credit 16d | 30 | managed | 203 | 72 | +5 / -13 | 9.5 | -0.0 | -0.8 | [-1.5, -0.3] | [-2.5, +0.3] | -1.8 | +0.9 | +0.04 | 14 |
| call debit 50d | 45 | hold | 202 | 58 | +78 / -94 | 1.5 | +6.5 | -0.9 | [-13.5, +13.2] | [-23.5, +36.3] | -2.2 | +9.9 | +0.22 | 122 |
| put credit 30d | 14 | managed | 203 | 80 | +14 / -48 | 5.4 | +1.6 | -1.2 | [-2.6, +0.1] | [-4.2, +1.3] | -2.4 | +2.9 | +0.03 | 27 |
| condor 16d (control) | 45 | hold | 201 | 70 | +31 / -82 | 3.5 | -3.0 | -1.9 | [-13.1, +10.6] | [-32.4, +19.8] | -3.0 | -1.7 | +0.22 | 68 |
| put credit 16d | 14 | hold | 195 | 89 | +10 / -86 | 3.3 | -0.6 | -2.0 | [-6.1, +1.6] | [-11.2, +4.9] | -2.3 | +1.6 | +0.06 | 69 |
| condor 16d (control) | 45 | managed | 201 | 61 | +13 / -29 | 7.2 | -3.7 | -2.3 | [-8.8, +2.9] | [-20.2, +6.0] | -4.4 | -1.6 | +0.11 | 64 |
| put credit 30d | 45 | managed | 203 | 78 | +12 / -38 | 7.1 | +1.0 | -2.4 | [-4.1, -0.9] | [-6.3, +0.6] | -4.1 | +3.7 | +0.08 | 44 |
| condor 16d (control) | 30 | managed | 201 | 53 | +7 / -15 | 7.7 | -3.4 | -2.4 | [-4.6, -0.4] | [-8.1, +1.7] | -4.6 | -1.0 | +0.05 | 54 |
| put credit 30d | 30 | managed | 204 | 68 | +10 / -23 | 8.0 | -0.6 | -2.7 | [-3.7, -1.8] | [-5.1, -1.0] | -4.6 | +2.3 | +0.04 | 26 |
| put credit 30d | 30 | hold | 204 | 81 | +24 / -92 | 4.0 | +1.5 | -2.9 | [-7.5, +2.0] | [-13.2, +6.7] | -3.8 | +5.1 | +0.16 | 79 |
| condor 16d (control) | 14 | hold | 183 | 70 | +26 / -77 | 2.8 | -4.2 | -3.7 | [-14.0, +6.1] | [-27.4, +15.1] | -4.4 | -0.7 | +0.05 | 88 |
| put credit 30d | 14 | hold | 203 | 78 | +23 / -85 | 2.2 | -0.7 | -3.9 | [-7.5, -0.1] | [-12.4, +3.8] | -4.4 | +3.7 | +0.07 | 75 |
| call debit 50d | 14 | managed | 204 | 58 | +47 / -65 | 3.4 | +0.3 | -6.4 | [-9.1, -3.4] | [-11.6, +1.0] | -9.5 | +7.2 | +0.04 | 58 |
| call debit 50d | 45 | managed | 202 | 62 | +34 / -52 | 4.7 | +1.4 | -6.4 | [-10.1, -1.7] | [-12.5, +6.1] | -10.8 | +8.7 | +0.10 | 93 |
| call debit 50d | 30 | managed | 200 | 57 | +27 / -41 | 4.4 | -2.6 | -7.4 | [-8.7, -6.3] | [-9.9, -4.8] | -11.4 | +5.3 | +0.05 | 59 |

- Against SPY shares, 2 of 24 cells earned more net: the 30-DTE condor (+2.1 vs -2.0) and the
  30-DTE 16-delta put spread (+3.4 vs +2.5). Neither gap is tested for significance.
- 8 of 24 uncorrected CIs are fully below 0, and 2 stay below 0 after the correction (the managed
  30-DTE call debit and the managed 30-DTE 30-delta put spread).
- A 92% win rate is not an edge: the average loss (-81) is about 7 times the average win (+11).

## 4. By year (SPY)

| structure | DTE | exit | delta-adj 2020 / 21 / 22 / 23 | net 2020 / 21 / 22 / 23 |
|---|---|---|---|---|
| condor 16d (control) | 30 | hold | -0.7 / +13.3 / -0.0 / +2.4 | -0.4 / +5.8 / +5.5 / -2.4 |
| put credit 16d | 30 | hold | +0.2 / +2.4 / +0.0 / +2.3 | +2.3 / +6.4 / -2.8 / +7.7 |
| call debit 50d | 30 | hold | +29.5 / -6.5 / -7.5 / -13.5 | +33.3 / +22.5 / -23.0 / +17.0 |
| put credit 30d | 45 | hold | +6.8 / +3.2 / -3.7 / -5.8 | +7.1 / +13.2 / -10.8 / +6.8 |
| put credit 16d | 45 | hold | -4.0 / +4.7 / +0.5 / -2.3 | -3.1 / +9.4 / -2.9 / +4.0 |
| put credit 16d | 14 | managed | -0.1 / +2.1 / -1.7 / -1.7 | +1.5 / +3.8 / -0.3 / -0.0 |
| condor 16d (control) | 14 | managed | -1.9 / +2.1 / -1.5 / +0.2 | -2.1 / -0.2 / +1.2 / -2.8 |
| put credit 16d | 45 | managed | -2.6 / +1.2 / -1.1 / +0.2 | -1.7 / +3.9 / -1.5 / +2.7 |
| call debit 50d | 14 | hold | +12.2 / -15.9 / -0.2 / +0.4 | +16.7 / +9.8 / -20.9 / +30.8 |
| put credit 16d | 30 | managed | -1.5 / -0.2 / -1.1 / -0.5 | -0.2 / +0.8 / -1.3 / +0.6 |
| call debit 50d | 45 | hold | +27.8 / -5.6 / -14.8 / -11.2 | +18.6 / +22.7 / -33.6 / +20.0 |
| put credit 30d | 14 | managed | -0.9 / +1.5 / -2.7 / -2.8 | +1.4 / +4.6 / +0.2 / -0.1 |
| condor 16d (control) | 45 | hold | -11.1 / +9.7 / -2.5 / -4.2 | -7.3 / +1.4 / +4.8 / -11.8 |
| put credit 16d | 14 | hold | -1.5 / +3.5 / -7.5 / -2.6 | +0.3 / +7.4 / -10.7 / +1.0 |
| condor 16d (control) | 45 | managed | -12.6 / +3.6 / -1.3 / +1.4 | -11.7 / -2.0 / +1.9 / -2.9 |
| put credit 30d | 45 | managed | -3.3 / +0.8 / -4.9 / -2.1 | +0.6 / +6.9 / -5.8 / +2.5 |
| condor 16d (control) | 30 | managed | -6.1 / -0.1 / -2.6 / -0.8 | -7.3 / -2.8 / -0.8 / -2.3 |
| put credit 30d | 30 | managed | -3.5 / -1.1 / -3.2 / -3.0 | +0.0 / +1.1 / -3.5 / +0.1 |
| put credit 30d | 30 | hold | +3.5 / +3.1 / -9.5 / -9.1 | +7.3 / +12.0 / -15.1 / +1.8 |
| condor 16d (control) | 14 | hold | -3.8 / +2.5 / -11.1 / -1.3 | -3.9 / -2.4 / -6.4 / -4.0 |
| put credit 30d | 14 | hold | -5.1 / +3.1 / -5.2 / -8.8 | -2.1 / +10.7 / -11.3 / +0.1 |
| call debit 50d | 14 | managed | -0.7 / -11.4 / -4.6 / -8.8 | +11.1 / -0.2 / -14.1 / +4.3 |
| call debit 50d | 45 | managed | +2.7 / -3.7 / -12.1 / -13.0 | +11.3 / +14.7 / -20.3 / -0.1 |
| call debit 50d | 30 | managed | -5.5 / -5.4 / -10.8 / -8.0 | +2.8 / +2.2 / -14.9 / +0.0 |

Only the 30-DTE 16-delta put spread is positive in at least 3 years delta-adjusted, and two of
its four years are close to zero (+0.2 and +0.0).

## 5. Sign checks (delta-adjusted)

| structure | DTE | exit | SPY | QQQ | IWM |
|---|---|---|---|---|---|
| condor 16d (control) | 30 | hold | +3.8 | -2.3 | -3.1 |
| put credit 16d | 30 | hold | +1.2 | +0.2 | -0.6 |
| call debit 50d | 30 | hold | +1.0 | -6.1 | -0.9 |
| put credit 30d | 45 | hold | +0.3 | -2.4 | +0.7 |
| put credit 16d | 45 | hold | -0.2 | -0.1 | +0.0 |
| put credit 16d | 14 | managed | -0.3 | -0.9 | -1.2 |
| condor 16d (control) | 14 | managed | -0.4 | -1.5 | -1.9 |
| put credit 16d | 45 | managed | -0.6 | -0.7 | -1.3 |
| call debit 50d | 14 | hold | -0.8 | +0.2 | +1.4 |
| put credit 16d | 30 | managed | -0.8 | -0.9 | -0.6 |
| call debit 50d | 45 | hold | -0.9 | -8.6 | -2.4 |
| put credit 30d | 14 | managed | -1.2 | -2.1 | -2.1 |
| condor 16d (control) | 45 | hold | -1.9 | -3.8 | -1.0 |
| put credit 16d | 14 | hold | -2.0 | -2.1 | -0.0 |
| condor 16d (control) | 45 | managed | -2.3 | -3.8 | -2.9 |
| put credit 30d | 45 | managed | -2.4 | -3.2 | -2.6 |
| condor 16d (control) | 30 | managed | -2.4 | -2.6 | -1.3 |
| put credit 30d | 30 | managed | -2.7 | -2.6 | -2.1 |
| put credit 30d | 30 | hold | -2.9 | -4.6 | -1.0 |
| condor 16d (control) | 14 | hold | -3.7 | -4.5 | +3.3 |
| put credit 30d | 14 | hold | -3.9 | -5.7 | +0.5 |
| call debit 50d | 14 | managed | -6.4 | -7.9 | -5.4 |
| call debit 50d | 45 | managed | -6.4 | -9.1 | -5.8 |
| call debit 50d | 30 | managed | -7.4 | -8.3 | -6.3 |

Positive cells: SPY 4 of 24, QQQ 2, IWM 5. No cell is positive on all three.

## 6. Which cells go to E30.4 / E30.5

**One: SPY put credit spread, 16-delta short, $5 wide, 30 DTE, held to expiry.**
It meets two of the four conditions: positive at the stress fill (+0.6) and in 4 of 4 years.

The card allows two. The others near the top were left out:

| cell (SPY, 30 DTE, hold) | delta-adj | why not |
|---|---|---|
| condor 16 delta | +3.8 | It is the control. Negative on QQQ (-2.3) and IWM (-3.1), and 2021 supplies nearly all of it |
| call debit 50 delta | +1.0 | Negative at the stress fill (-0.8), positive in 1 of 4 years, drawdown 112% |

## 7. What E30.4 / E30.5 should expect

- **Return bar:** the corrected interval of the chosen cell is about +/-5 points wide. At this
  sample size and variance, a rule needs roughly +5% of max loss per trade to pass. The cell has
  +1.2. Filters that skip entries shrink the sample and raise that bar.
- **Drawdown bar:** four open contracts put about $1,815 at risk, 36% of the account. One sharp
  fall can hit all four. At the same entries, by position limit:

| max open positions | drawdown | trades taken |
|---|---|---|
| 1 | $583 (12%) | 41 |
| 2 | $1,452 (29%) | 82 |
| 3 | $1,500 (30%) | 123 |
| 4 (the rule) | $1,909 (38%) | 163 |

- The managed version keeps drawdown at 14% but its delta-adjusted return is -0.8 [-1.5, -0.3].

Neither point changes the rule. They mean that a "no pass" in E30.4 and E30.5 is likely.

## 8. Limits

- One closing quote per day. An early exit is decided and filled on the same close, so intraday
  profit-takes are not tested.
- The delta adjustment uses entry delta only. It does not remove later changes in delta or
  volatility exposure.
- Four years include one crash and one bear market. 12 of the chosen cell's 203 trades lost
  nearly the full amount, all in 2020, 2021-12, 2022 and 2023-09, so the estimate rests on a few
  episodes.
- The chosen cell is the best non-control result out of many, so its +1.2 is probably too high.
- Assignment before expiry is ignored. 1, 4 and 5 late-2023 entry weeks (14, 30, 45 DTE) are
  skipped because they settle in 2024.

## 9. Reproduce

```
arc backtest index --spec config/index_studies/baseline.yaml
python scripts/index_study_reprice.py <run-dir> --n 60
```

Run `baseline-dev-4ecacafb295c-20261226T224107`, code `94ecaeaf`. The second script reprices
trades from raw quotes with separate code: 60 trades, largest difference under $0.01, and every
exit day it checked matched. The run directory holds the full table for all underlyings and
fills; it stays out of git.
