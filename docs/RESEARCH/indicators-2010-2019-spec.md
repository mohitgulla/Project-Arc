# Tracked chart indicators on 2010-2019: fixed before the run (E33.8)

**Status: not run yet.** Merging `config/indicator_studies/indicators-2010-2019.yaml` freezes this study. It describes 2010-2019. It cannot pass, takes none of the three strategy reads and does not change the failed G2 result (`spy-2010-2019.md`).

**Question (D215).** Does any looser version with ADX, MFI, EMA 8/21 or a volume shelf beat the four-rule SPY put spread in years where no rule was chosen?

## What is compared

- **Trade:** the one frozen in E33.6 (D221). SPY put spread, 16 delta, 1.2% wide, about 30 days, closed the session before expiry, rules read at the previous close, 1.5x spreads.
- **Versions:** the same 11 as in the 2020-2023 study, with the same settings. None was tuned.
- **Two views:** the first session of each week, which decides, and every session as a consistency check. Trades of the second view overlap heavily.

| Signal | Fires when |
|---|---|
| Four rules | SPY above its 200-day average; VIX3M above VIX; implied above realised volatility; more than 2 sessions to the next Fed decision and CPI release |
| ADX | ADX(14) below 25 |
| MFI | Money Flow Index(14) above 50 |
| EMA | 8-session average above the 21-session one |
| Volume shelf | A price zone with much volume in the last 60 sessions lies between the short strike and SPY |

| Version | Trades when | Weekly trades 2010-2019 | All sessions |
|---|---|---|---|
| no_rules | always | 448 | 2,212 |
| **all_four (baseline)** | all four rules | 211 | 1,055 |
| adx | ADX | 321 | 1,571 |
| shelf | volume shelf | 333 | 1,633 |
| mfi | MFI | 243 | 1,192 |
| ema | EMA | 307 | 1,532 |
| four_and_adx | four rules and ADX | 148 | 747 |
| score_3of4 | any 3 of the four rules | 358 | 1,806 |
| score_4of5 | any 4 of the rules and ADX | 330 | 1,646 |
| score_5of8 | any 5 of all eight | 363 | 1,813 |
| score_6of8 | any 6 of all eight | 307 | 1,517 |
| relaxed_four | four rules, limits at -2 and events more than 1 session away | 310 | 1,414 |
| relaxed_four_adx30 | the relaxed four and ADX below 30 | 271 | 1,248 |

The counts come from entry-day quotes. No trade was priced. The two weekly baselines match E33.7 (448 and 211).

## What "beats the baseline" means

All three, in the weekly view, at both the low and the high cost:

1. A higher average return per trade after the market's move.
2. More dollars a year with one contract and at most 2 trades open.
3. The trades it adds average above 0 after the market's move.

A version that adds no trade cannot beat the baseline. The baseline itself failed, so beating it proves no edge. A version that beats it may only be proposed to the owner as a new strategy version. It would then need one of the two reads left and start in shadow.

**Counting (D216).** 26 rows. The two weekly baselines are in the trial log already, so 24 new versions are added: 370 becomes 394.

## Check 1: the 2020-2023 table comes out the same

`arc research indicators reproduce` repeats the published study with the new code. All 382 figures of its 26 rows agree (largest difference below 1e-14). It logs nothing, because the trial log already counts these versions.

| 2020-2023, all sessions | Trades | Full losses | Average | Corrected range |
|---|---|---|---|---|
| No rules | 983 | 69 | +0.1 | -6.0 to +4.9 |
| **Four rules** | 373 | 3 | +5.0 | +1.2 to +9.8 |
| Four rules and ADX | 244 | 2 | +5.1 | +0.6 to +11.3 |
| Any 3 of 4 | 732 | 50 | -0.2 | -7.8 to +4.9 |
| Any 6 of 8 | 628 | 40 | +1.0 | -5.8 to +5.8 |
| Relaxed four | 537 | 25 | +2.2 | -6.0 to +7.0 |

Average: % of max loss per trade, after low costs and the market's move. That study called a loss of 90% of the maximum a full loss. The 2010-2019 part uses 50% at the high cost, like G2 (D221), because trades close before expiry.

## Check 2: daily high, low and volume

`scripts/index_bars_2009.py` stores SPY's daily bars for 2009-2023 from Yahoo, the source of the closes. All 3,774 sessions are there, and every close equals the stored one.

| Compared with | Result |
|---|---|
| High and low in the option file | 5 highs and 2 lows of 3,774 differ by more than $0.02 |
| Volume in the option file | Yearly median ratio 1.000 to 1.002, with a few bad days (worst: 2010-03-18, where the option file is clearly wrong) |
| Alpaca's volume of all exchanges, from September 2019 | Yearly median ratio 0.975 to 1.000 |

- **Volume is full-market** where we can test it, from September 2019 on. Before that, only the option file confirms it. Its origin is unknown, and the near-equal volumes suggest a common source.
- **Effect of the source:** with the option file's bars, MFI would differ on 13 of 2,516 days, ADX below 30 on 2, and ADX below 25 and EMA on none.
- No indicator is missing on any entry day. The volatility rule has no value on 2 days, which count as "does not fire".

## Known limits

- The four rules were chosen on 2020-2023, so that comparison favoured them. This one doesn't, which is why it is worth running.
- 2010-2019 is no longer fully unseen: the baseline's result is known.
- With 24 new versions, one can look better by luck.
