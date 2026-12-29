# The 2020-2023 result on corrected closes (E33.9, D219)

Entries 2020-01-01 to 2023-12-31. No 2010-2019 or 2024+ trade result was read.

## 1. Result

**The verdict does not change.** With the official closes, the trade with all four rules makes
**+6.10** per trade (% of max loss, after the market's move) instead of +6.11, and it still passes.

- **No trade's profit or loss changed.** Both runs hold the same 71 trades with the same strikes, and
  no full loss. Only the adjustment for the market's move changed, in 27 trades, by at most 0.66.
- **Cause found:** the stored close is the last trade reported to the tape. The official close is the
  closing auction of the exchange the fund is listed on.
- **SPY and IWM are affected, QQQ hardly.** From 2023 on, all three match the official close exactly.
- **Live and paper don't read the stored files.**

This is not new evidence for the strategy. It is the same trade on the same years.

## 2. Why the stored closes differ

Alpaca's daily bar ends with the last trade that may set the tape's "last price". Several exchanges
hold a closing auction, and the results arrive within a second or so of each other. If Nasdaq's small
auction in SPY is reported after the large one on Arca, where SPY is listed, Nasdaq's price stays. In
IWM it is mostly an ordinary trade just after the bell.

| Check | Days | Stored close is the tape's last price |
|---|---|---|
| SPY, wrong days (sample) | 209 | 206 |
| SPY, right days (sample) | 169 | 167 |
| IWM, all wrong days | 289 | 289 |
| QQQ, all wrong days | 3 | 3 |

- **Example, 2020-03-12.** Arca's auction: 2.6 million shares at $248.11. The stored $255.24 is a later
  print on Nasdaq.
- **Why it stopped.** From April 2021 the listing exchange also sends a corrected close to the tape. All
  131 sampled SPY days with that message are right, and none of the 209 wrong days has it.
- **Fetching the bars again does not help.** Alpaca still returned $235.69 for 2020-03-18, where the
  auction was $240.00.
- **The new closes are the official ones.** Yahoo's raw closes equal the listing exchange's auction on
  1,404 of 1,405 days for SPY, all 1,405 for QQQ and all 1,404 for IWM (2019-08-12 has no auction
  record). The exception is SPY on 2019-07-16: $299.78 against $299.71. It only enters 200-day averages.

## 3. Size of the difference

Days on which stored and official differ by more than $0.01, and the largest gap:

| Year | SPY | IWM | QQQ |
|---|---|---|---|
| 2018 (from June) | 122, $0.45 | not stored | not stored |
| 2019 (IWM, QQQ from September) | 197, $0.23 | 48, $0.08 | 0 |
| 2020 | 215, $7.13 | 173, $1.89 | 2, $0.11 |
| 2021 | 70, $0.35 | 61, $0.62 | 1, $0.08 |
| 2022 | 8, $0.31 | 7, $0.16 | 0 |
| 2023 | 0 | 0 | 0 |
| **All** | **612 of 1,405** | **289 of 1,090** | **3 of 1,090** |

2024 to 2026-12-24 was checked for prices only: no difference in any of the three. (QQQ has no auction
record on one day of 2026.)

## 4. Old against new

SPY put spread, 16-delta short put, $5 wide, 30 days, held to expiry. Average per trade in % of max
loss, at 25% / 50% of the bid-ask spread. "Corrected" allows for 364 versions, today's count, in both
rows. The published range, [+1.2, +11.4], allowed for 272; at 272 the new range is the same.

| Book | Closes | Trades | Full losses | Net | After market move | 90% range | Corrected range | Drawdown | Passes |
|---|---|---|---|---|---|---|---|---|---|
| All four rules | stored | 71 | 0 | +9.14 / +8.60 | +6.11 / +5.59 | [+3.95, +8.61] | [+1.14, +11.50] | 8.6% | yes |
| All four rules | official | 71 | 0 | +9.14 / +8.60 | +6.10 / +5.58 | [+3.94, +8.61] | [+1.14, +11.51] | 8.6% | yes |
| No rule | stored | 203 | 12 | +3.37 / +2.70 | +1.20 / +0.56 | [-1.24, +3.70] | [-4.69, +6.33] | 38.2% | no |
| No rule | official | 203 | 12 | +3.37 / +2.70 | +1.16 / +0.52 | [-1.29, +3.68] | [-4.77, +6.32] | 38.2% | no |

**Why net did not move:** in every trade the spread was worth the same at expiry with either close. The
rules also gave the same answer in all 208 weeks.

**The trades that changed most** (after the market's move; net is the same in all of them):

| Book | Entry | Expiry | SPY at entry, stored / official | SPY at expiry, stored / official | Stored | Official |
|---|---|---|---|---|---|---|
| All four rules | 2020-08-31 | 2020-09-30 | 349.82 / 349.31 | 334.32 / 334.89 | +18.1 | +17.4 |
| All four rules | 2020-02-03 | 2020-03-04 | 324.12 / 324.12 | 313.05 / 312.86 | +21.7 | +21.9 |
| All four rules | 2020-12-07 | 2021-01-06 | 369.16 / 369.09 | 373.41 / 373.55 | +6.2 | +6.0 |
| No rule | 2020-02-18 | 2020-03-18 | 336.73 / 336.73 | 235.69 / 240.00 | +6.7 | +2.1 |
| No rule | 2020-03-09 | 2020-04-08 | 276.32 / 274.23 | 274.00 / 274.03 | +11.2 | +10.0 |

## 5. Live and paper

**They do not read the stored closes.** The rule inputs (`arc/watcher/inputs.py`) ask Alpaca for daily
bars each time, and so does the new engine's input code in open PR #424. These are the same kind of bar,
but they have matched the official close on every day since 2023. So nothing changes there and no card
was filed.

The nightly history job adds new days to the stored files. Those days are clean too.

## 6. Other published numbers on the old closes

Every 2020-2023 index study used them. **I recommend no rerun.** None was rerun here; the counts below
compare prices only.

| Study | What the wrong closes touch | Rerun needed? |
|---|---|---|
| Gaps to live, held to expiry (E33.5) | This is the trade of section 4 | No, answered here |
| Gaps to live, closed the day before (E33.5), S1 and S2 | Not net: they exit at option quotes. The market-move figure can shift, not measured | No. S1's version does not pass today |
| Entry rules (E30.4), QQQ and IWM | No settlement value changes | No. Neither passed |
| Exit rules (E30.5) | No settlement value changes | No. None passed |
| Baseline (E30.3) | Settlement value changes in 100 of 7,110 held trades, by at most $62 each | No. None passed; the average moves by less than $0.50 a trade in every cell |
| Both directions (E30.9) | Settlement value changes in 20 trades of the bearish run, by at most $35 | No. None passed; at most $0.15 a trade |

**One row to keep in mind:** in E33.5, the 1.2% width with the previous close passes narrowly, corrected
[+0.3, +10.0]. That report already says not to trust it.

**Not checked:** the older studies of single stocks and the old system's machine-learning data. They
read closes from the same source.

**The 2010-2019 test (E33.6) is not affected.** It reads `data/inputs_2009_2023/`, which has the
official closes.

## 7. How the correction is stored

- New folder `data/closes_official/`: closes and closing auctions of SPY, QQQ and IWM, 2018-06 to 2023.
  Nothing under `data/` was changed or deleted.
- A study reads it with `closes: official` in its spec. Without that line it reads the old closes.
- **The old result still reproduces.** Run again from the old closes, all 1,204 published rows of E30.4
  match. The recorded input hash does not, because it covers whole files and the nightly job has added
  new days since.
- The recheck is logged in the trial log. It is the same trade, so the count stays at 364.

## 8. Reproduce

```
python scripts/index_closes_official.py check
python scripts/index_closes_official.py tape SPY 2020-03-09 2020-03-18
arc research index --spec config/index_studies/entry-rules-closes.yaml
python scripts/index_closes_recheck.py <entry-rules-run> <entry-rules-closes-run>
python scripts/index_study_reprice.py <entry-rules-closes-run> --n 1000
```

Runs `entry-rules-dev-d6acfd91d857-20261227T000200` (old) and
`entry-rules-closes-dev-19b0529a895c-20261229T013358` (new, code `eb2f82af`). Code, spec and comparison
script were committed before the run. The last script repriced all 203 trades with separate code and
found no difference. The run directories stay out of git.
