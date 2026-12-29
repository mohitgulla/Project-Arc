# Index exit rules: hold, 50% profit, 21 DTE, both, 2x-credit stop (E30.5, D146)

Dev data only: weekly entries 2020-01-01 to 2023-12-31. No 2024+ outcome was read.

## 1. Result

**No exit passes. Hold to expiry stays the exit policy.**

- **All four early exits returned less than holding on SPY,** before and after the delta
  adjustment. Hold made +3.4% of max loss per trade net; the exits made between -0.0 and +0.9.
- **21 DTE cuts the drawdown, and the return with it.** Drawdown falls from 38% to 14% of the
  account, inside the 20% limit. The net return falls to +0.2, and the delta-adjusted return is
  negative in all four years.
- **The 50% profit target does not cut the drawdown** (38%). It shortens the winners and leaves 9
  of the 12 full losses in place.
- **The stop closes too many winners.** It fired on 69 trades; 54 of them would have ended in
  profit.
- **1-minute data is unlikely to change this** (section 5). Even with every stop filled exactly at
  its level, the stop makes less than holding.

Holding does not pass either: its corrected interval includes 0 and its drawdown is 38%. This
study found no exit that repairs that.

## 2. What was tested

- **Trade:** the one cell E30.3 forwarded: put credit spread, 16-delta short leg, $5 wide, 30 DTE,
  entered at the close of the first session of each week. SPY decides; QQQ and IWM are sign checks.
- Every exit sees the same entries: 203 on SPY, 196 on QQQ, 203 on IWM.

| exit | closes at the first daily close where |
|---|---|
| hold | never; settles at expiry |
| 50% profit | the gain is at least 50% of the credit |
| 21 DTE | 21 or fewer days are left |
| 50% + 21 DTE | either of the two |
| 2x-credit stop | buying the spread back costs at least twice the credit (loss = the credit) |

- A trade whose rule never fires is held to expiry. A roll is a close plus the next weekly entry,
  so it needs no cell of its own.
- The E31.1 evaluator, the one live will use, made every exit decision.
- Fills at mid +/- 0.25 x spread plus fees; the stress fill is 0.5 x spread.
- **Correction:** Bonferroni over 293 cells: the 281 counted so far plus 12 new ones here.
- CI: bootstrap over two-month blocks. Drawdown and worst month: $5,000 account, 1 contract, at
  most 4 open, marked at every close.

Fixed before the run (`0cd1cd09`): the rules, and testing them on every weekly entry rather than on
E30.4's filtered entries. That filtered cell has no full loss, so it could show little about exits.

## 3. SPY

Mean per trade, % of max loss.

| exit | days held | win % | avg win / loss | full losses | net | delta-adj | 90% CI | corrected CI | delta-adj, 0.5 fill | passes |
|---|---|---|---|---|---|---|---|---|---|---|
| hold | 30 | 92 | +11 / -81 | 12 | +3.4 | +1.2 | [-1.2, +3.7] | [-4.5, +6.2] | +0.6 | no |
| 50% profit | 12 | 95 | +6 / -89 | 9 | +0.9 | +0.2 | [-1.6, +1.8] | [-4.0, +3.5] | -0.6 | no |
| 21 DTE | 9 | 71 | +5 / -13 | 0 | +0.2 | -0.7 | [-1.4, -0.1] | [-2.4, +0.4] | -1.7 | no |
| 50% + 21 DTE | 7 | 72 | +5 / -13 | 0 | -0.0 | -0.8 | [-1.5, -0.3] | [-2.5, +0.3] | -1.8 | no |
| 2x-credit stop | 23 | 66 | +11 / -19 | 0 | +0.7 | -1.0 | [-2.5, +0.5] | [-4.7, +2.0] | -2.4 | no |

Risk and cost. Cost share is fees and slippage as % of the credit.

| exit | drawdown | worst month | cost, % of max loss | cost share % | delta-adj 2020 / 21 / 22 / 23 | net 2020 / 21 / 22 / 23 |
|---|---|---|---|---|---|---|
| hold | $1,909 (38%) | -$972 (2022-04) | 0.7 | 5.9 | +0.2 / +2.4 / +0.0 / +2.3 | +2.3 / +6.4 / -2.8 / +7.7 |
| 50% profit | $1,895 (38%) | -$965 (2022-04) | 0.9 | 7.9 | -0.1 / +0.7 / -1.5 / +1.8 | -0.2 / +2.6 / -2.7 / +4.0 |
| 21 DTE | $676 (14%) | -$292 (2020-02) | 1.0 | 9.3 | -1.4 / -0.1 / -0.5 / -0.8 | +0.1 / +1.1 / -1.5 / +1.0 |
| 50% + 21 DTE | $676 (14%) | -$345 (2020-02) | 1.1 | 9.5 | -1.5 / -0.2 / -1.1 / -0.5 | -0.2 / +0.8 / -1.3 / +0.6 |
| 2x-credit stop | $1,447 (29%) | -$488 (2020-02) | 1.4 | 12.2 | -2.0 / -1.4 / +0.6 / -1.2 | +1.8 / +0.1 / -1.7 / +2.5 |

**In dollars:** hold made $15 net per contract and trade. The exits made between $0 and $4.

**Costs are not the whole reason.** With no costs at all, hold makes +1.9 delta-adjusted, 50%
profit +1.1, and the other three +0.2 to +0.3.

## 4. Each exit against holding the same trades

| exit | closed early | early close beat holding | net gap | delta-adj gap | 90% CI | corrected CI |
|---|---|---|---|---|---|---|
| 50% profit | 187 | 3% | -2.5 | -1.0 | [-2.6, +0.4] | [-4.5, +2.2] |
| 21 DTE | 203 | 8% | -3.2 | -1.9 | [-4.2, +0.3] | [-6.7, +3.3] |
| 50% + 21 DTE | 203 | 8% | -3.4 | -2.0 | [-4.4, +0.2] | [-7.0, +3.3] |
| 2x-credit stop | 69 | 20% | -2.7 | -2.2 | [-4.1, -0.3] | [-5.8, +2.7] |

- Every gap is negative, but none is proven after the correction. The data do not show that early
  exits are worse, only that they give no reason to use one.
- **What an exit saves on the full losses, it gives back on the winners.** The 12 full losses cost
  about 25% of max loss when stopped and 19% when closed at 21 DTE, instead of about 100%. That
  is outweighed by the many trades that would have recovered.

**Sign checks.** Delta-adjusted, with drawdown as % of the account:

| exit | SPY | QQQ | IWM |
|---|---|---|---|
| hold | +1.2 (38%) | +0.2 (47%) | -0.6 (48%) |
| 50% profit | +0.2 (38%) | -0.6 (60%) | +0.1 (33%) |
| 21 DTE | -0.7 (14%) | -1.0 (16%) | -0.4 (21%) |
| 50% + 21 DTE | -0.8 (14%) | -0.9 (16%) | -0.6 (20%) |
| 2x-credit stop | -1.0 (29%) | -1.5 (20%) | -1.4 (22%) |

QQQ agrees with SPY on every exit. On IWM, where holding itself lost, 50% profit and 21 DTE were
slightly better than hold (+0.7 and +0.2). No cell passes on either.

## 5. What closing data cannot show

One quote per day shows where the spread closed, not whether it touched a level earlier or what an
order there would have filled at.

| exit | depends on intraday prices? | what 1-minute data would settle |
|---|---|---|
| hold | no | nothing |
| 21 DTE | no, only on the time of day it closes | the spread cost at other times of day (E30.6 logs this live) |
| 50% profit | yes | how often +50% is touched and lost again before the close, and whether a resting order fills there |
| 50% + 21 DTE | yes, the profit half | the same |
| 2x-credit stop | yes | the fill when the stop is hit, overnight gaps past it, and stops hit during a day that recovers |

These limits can be bounded with the data we have. The figures are net on SPY; hold makes +3.4.

**The stop: the most intraday data could give is +2.4.**

- On the day it fires, the loss at the close averages 149% of the credit, not 100%. The worst was
  346%.
- With every one of those 69 stops filled at exactly 100%, the net return is +2.4 instead of
  +0.7, and delta-adjusted about +0.7 against +1.2 for hold.
- Real stops would do worse. Some days open past the level. An intraday stop also fires on days
  that recover by the close, and of the 134 trades never stopped at a close, only 1 lost money.

**The profit target: it could only match hold under a generous assumption.**

- The closes that trigger it average +61% of the credit. An intraday order would take +50%, which
  lowers the net return from +0.9 to -0.2.
- Against that, it would catch some losing trades that touched +50% during a day. The 9 remaining
  full losses had best closes of +45, +43, +41, +28, +27, +21, +7, -72 and -129% of the credit.
- If the 3 above 40% had touched it, the net return is +1.3. If the 7 that ever closed in profit
  had all touched it, it is +3.4, about the same as hold.

These bounds change fills only. They leave out the exit spread a resting profit order might save,
about 0.2 points, and they are not extra cells.

## 6. What this means

- **For E30.7:** freeze hold to expiry. The E30.4 candidate (all four entry rules, hold) stays as
  it was tested. No exit was tested on those filtered entries, so none may be added to it now.
- **Intraday history (owner decision, deferred until this card):** these exits give no reason to
  buy it. The stop cannot reach hold even with perfect fills, and the profit target would need
  nearly every loser to have touched +50% first.
- **If the drawdown limit matters more than return,** 21 DTE is the exit that meets it. It had no
  edge here, so trading fewer positions is the simpler way to cut risk: E30.3 found a 12%
  drawdown at one open position.
- **Any later dev study** takes its count from the trial log (E33.2): 293 after this study.

## 7. Limits

- An early exit is decided and filled on the same closing quote, which live cannot do exactly.
- The live book has at most 4 positions. Exits free slots sooner, so it took 163 trades with hold
  and up to 203 with the exits. The means above use all 203 trades.
- The delta adjustment uses entry delta only. It does not remove later changes in delta or
  volatility exposure.
- The full losses come from a few episodes in 2020, 2021, 2022 and 2023, so the value of a stop
  rests on little data.
- Holding to expiry ignores early assignment, and the risk of finishing between the strikes. A
  broker may close a small account's spread on expiry day. E30.8 has to handle that.
- 4 late-2023 entry weeks are skipped because they settle in 2024.

## 8. Reproduce

```
arc research index --spec config/index_studies/exit-rules.yaml
python scripts/index_study_reprice.py <run-dir> --n 4000
python scripts/index_exit_detail.py <run-dir>
```

Run `exit-rules-dev-e9c2a98cc88e-20261227T002429`, code `0cd1cd09`. The second script repriced all
3,010 trades from raw quotes with separate code: no difference in price and none in exit day. The
hold and combined cells also match E30.3. The run directory stays out of git.
