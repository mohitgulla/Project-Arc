# Both directions: bearish spreads, a pullback rule, a two-way book (E30.9, D146)

Dev data only: weekly entries 2020-01-01 to 2023-12-31. No 2024+ outcome was read.

## Entry counts (committed before any result)

SPY trades per cell. The downtrend rule never fired on an entry day in 2021.

| book | trades | 2020 / 21 / 22 / 23 | |
|---|---|---|---|
| bear call, no rule | 202 | 52 / 51 / 51 / 48 | |
| bear call, downtrend | 61 | 12 / 0 / 44 / 5 | |
| bear call, downtrend_stress | 10 | 7 / 0 / 3 / 0 | too few trades |
| bear put, no rule | 200 | 52 / 49 / 52 / 47 | |
| bear put, downtrend | 62 | 12 / 0 / 45 / 5 | |
| bear put, downtrend_stress | 10 | 7 / 0 / 3 / 0 | too few trades |
| put spread, pullback | 33 | 14 / 1 / 2 / 16 | |

- The two `downtrend_stress` cells cannot pass: fewer than 30 trades.
- The two `downtrend` cells need 2020, 2022 and 2023 all positive, because 2021 has no trade.
- No decision had a missing input.
