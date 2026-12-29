# Research

One paragraph per study. Keep it under 10 KB. Full reports are in `docs/RESEARCH/`.

**Versions of the index strategy tested so far: 370.** The count comes from the trial log, `docs/RESEARCH/trials.jsonl` (D216); `arc research trials` prints it. Update this number after a study. Stock-era studies below are not in this count.

**How to read the numbers.** Unless it says otherwise, a return is the average per trade as a % of max loss, after costs, with the market's move removed. "Corrected" ranges allow for every version tested. A pass needs a corrected range above 0, a positive result at double the cost, at least 3 of 4 years positive, and drawdown within 20%.

**Holdout.** 2024 onward is reserved for one read (E30.7). Older studies marked † read that period, so do not use their numbers to choose anything.

## Where we stand

One version passed on 2020-2023: the SPY put spread with four entry rules. Closed the day before expiry, as live must do, it stays positive but no longer passes (E33.5). **On 2010-2019 it failed (E33.7).** It does not go live and the holdout stays sealed. No strategy has passed both history tests.

## Index studies (2020-2023, SPY decides)

| Study | Versions counted after it |
|---|---|
| Pilot and harness checks | 156 |
| Baseline (E30.3) | 252 |
| Entry rules (E30.4) | 272 |
| Exit rules (E30.5) | 293 |
| Both directions (E30.9) | 328 |
| Chart indicators (rebuild plan) | 350 |
| Gaps to live trading (E33.5) | 359 |
| Strategy files S3, S4 and S5 | 364 |
| 2010-2019 test (E33.7) | 370 |

**Strategy review and pilot** ([report](RESEARCH/strategy-review-2026-12.md)). Compared SPY, QQQ and IWM with 18 large stocks on the same option structures. Index spreads did better after costs and not before, so the advantage is lower trading cost. **Verdict:** work on the index first. No edge shown on either.

**Baseline, no rules** ([report](RESEARCH/index-baseline.md)). 72 combinations of structure, expiry and exit. **None passed.** Most profit came from the market rising. The best candidate, a 16-delta SPY put spread at 30 days held to expiry, made +1.2 with a corrected range of -4.5 to +6.2 and a 38% drawdown.

**Entry rules** ([report](RESEARCH/index-entry-rules.md)). Four rules set in advance: uptrend, VIX3M above VIX, implied above realised volatility, no Fed or CPI event close by. No single rule passed. **All four together passed on SPY:** +6.1, corrected +1.2 to +11.4, 9% drawdown, 71 trades and no full loss. It did not pass on QQQ or IWM, and it did not pass when the rules were read one session earlier. Break-even is a full loss in 8.7% of trades, and 71 overlapping trades cannot rule that out.

**The same result on corrected closes** ([report](RESEARCH/index-closes-official.md)). Many stored SPY closes of 2018-2022 were the last trade on the tape, not the official close. **The verdict stands:**

| All four rules, SPY | Average | Corrected for 364 versions | Trades | Full losses |
|---|---|---|---|---|
| Stored closes (published) | +6.11 | +1.14 to +11.50 | 71 | 0 |
| Official closes | +6.10 | +1.14 to +11.51 | 71 | 0 |

**Exit rules** ([report](RESEARCH/index-exit-rules.md)). Profit target, 21-day exit, both together, and a stop at twice the credit, against holding. **None passed.** Holding made +1.2, and the others between -1.0 and +0.2. The stop fired 69 times, and 54 of those trades would have ended in profit. The 21-day exit cut drawdown from 38% to 14% at the cost of return.

**Both directions** ([report](RESEARCH/index-two-way.md)). Added bearish spreads in downtrends and a buy-the-pullback rule. **None passed.** Bear calls added $127 to a $5,000 account over four years and raised drawdown from 6% to 28%. The losses came in rebounds.

**Chart indicators** (2026-12-27, no separate report). Asked whether more indicators with looser thresholds find more winning trades. Tested ADX below 25, MFI above 50, EMA 8 over 21 and a volume shelf, alone and in scores such as "any 3 of 4" and "any 6 of 8". **No version beat the four rules.** Loosening the thresholds added 46 winners and 4 full losses, which nearly cancel out. The comparison favours the four rules, because they were chosen on the same years. **Verdict:** track the indicators, block nothing, and check them once on 2010-2019 (E33.8).

**Gaps to live trading** ([report](RESEARCH/index-live-gaps.md)). The passing trade again, changed towards what we would really run. Closing the day before expiry: +6.1 becomes +4.0, corrected -1.0 to +8.1, **no longer a pass**. Two trades that recovered on expiry day cause most of it. A width of 0.7% of price (today's $5) made +2.1 and could not be built in a third of the weeks. A width of 1.2% matches the $5 trade; its one passing row skipped the week with the only full loss. Cash settlement, the stand-in for XSP, keeps +6.1 on SPY prices and costs. **Verdict:** go on to the 2010-2019 test with the early close, and count skipped weeks and partial losses.

**The 2010-2019 test: fail** ([report](RESEARCH/spy-2010-2019.md)). One read, with the rule frozen before it. The average was +0.1 at the low cost and -1.6 at the high cost, and both had to be above 0. 9 of 211 trades were full losses (4.3%, break-even 6.9%), too many to show the rate is below break-even (p = 0.186, limit 0.05). Drawdown was 35% against 20%. Today's width did worse: -0.4 / -3.0. Lower cost assumptions do not give a pass. The rules blocked most weeks in the sell-offs, but the trades already open and the few let through took seven of the nine full losses.

**Outside evidence.** Papers and Cboe's index data show no reliable extra return from selling S&P options since about 2012. Three of our four rules added nothing measurable to Cboe's put-selling indices from October 2009 to December 2026. Those trades are similar to ours, not the same. This check counts as a look at 2010-2019.

## Costs, account and data

**Loss attribution** ([report](RESEARCH/loss-attribution.md)). Why the stock backtest lost most of a $25,000 account on 2020-2023. The margin book had no edge before costs (+$1.7K), and costs turned that into -$17.4K. Two simulator faults were found and fixed, and they did not change the answer.

**Loss anatomy** ([report](RESEARCH/loss-anatomy.md)). Where the losses fell. The worst entries sold puts while SPY was far below its 200-day average. Large option volume meant smaller losses.

**Simulator alignment** ([report](RESEARCH/sim-alignment.md)). Made the backtest trade like the live system and rebuilt the baseline books. Positions in the same group added risk. Verdicts from before 2026-10-17 used the older simulator.

**Live against simulator** ([report](RESEARCH/live-sim-recon.md)). Paper fills paid about 13% to 23% of the spread, against 25% assumed. Paper is kinder than real trading, so read this as a lower bound. Only one fill was an ETF.

**$5,000 account fit** ([report](RESEARCH/d142-5k-fit.md)). Which spreads fit a small account. It led to the $500 limit per trade.

**$25,000 account fit** ([report](RESEARCH/d80-25k-fit.md)). 13 of 22 past stock trades would have fit.

**Robinhood** ([report](RESEARCH/robinhood-spike.md)). Multi-leg reviews were accepted, each option leg maps to one stable id, and buying power equals cash. The multi-day login and quote checks were still running when it was written.

**Robinhood data tools** ([report](RESEARCH/robinhood-data-eval.md)). Three sessions against our current sources. They replace no provider or job for SPY. Daily closes for SPY, QQQ and IWM match and stay the backup. The scanner's implied volatility is stale for SPY and QQQ, so do not use it; the option quotes are fine. VIX3M is not offered.

**Inputs for 2010-2019** ([report](RESEARCH/index-inputs-2009-2019.md)). SPY closes, dividends, T-bill rates, VIX, VIX3M and Fed and CPI dates are complete. All four rules pass in 248 of 522 weeks, with volatility from the option file chosen in D217. No trade was priced. Our stored SPY closes differ from three other sources on many days in 2018-2022, by up to $7.13 on 2020-03-12.

**Spec of the 2010-2019 test** ([report](RESEARCH/spy-2010-2019-spec.md)). The trade, the pass rule with its formulas, and the chance of each verdict from simulated prices. No result was read. Break-even there is a full loss in 6.9% of trades, not 8.7%. At a true rate of 2% the test passes about 60% of the time, at 4% about 20%, and at break-even 1% to 2%.

**ThetaData coverage** ([report](RESEARCH/theta-history-coverage.md)). 500 names from 2020-01 to 2026-10, complete. Closing quotes and open interest. The paid plan has ended.

**Free SPY option file, 2008-2023** ([report](RESEARCH/spy-history-2008-2019.md)). Checked for the 2010-2019 test, on quotes only. **Rejected against limits set in advance** (66 of 81 hold). Mid prices match ours within 1%, but its bid-ask spreads are about a third narrower. The other failures come from the market or the check: a trade 1.2% of price wide can be built in 66% of weeks with the nearest expiry, and in 86% with any expiry 23 to 37 days out.

## Stock era (closed)

These tested ideas the rebuild drops. They stay here so nobody runs them again without a reason.

**First baseline** † ([report](RESEARCH/backtest-baseline.md), [tables](RESEARCH/backtest-baseline-run.md)). Structures that gain when SPY rises made money and the others lost it. That is the market, not an edge.

**Ranking** † ([first](RESEARCH/ranking-backtest.md), [tables](RESEARCH/ranking-backtest-run.md), [variants](RESEARCH/ranking-backtest-experiments.md), [one measure for all](RESEARCH/ranking-unified-measure.md)). Several ways to pick the best trade from a menu. No challenger met the switch rule in any of them.

**Exit policy v2** † ([report](RESEARCH/exit-policy-v2.md)). Lost less than v1. Both lost money.

**Regime model v2** † ([report](RESEARCH/regime-v2.md)). The rule said go back to v1, on weak evidence. The re-run below was inconclusive.

**Do not chase stretched moves** † ([report](RESEARCH/anti-chase-backtest.md)). Smaller drawdown, but it removed more winners than losers. Not recommended.

**Break-even distance filter** † ([report](RESEARCH/be-atr-backtest.md)). At the planned thresholds it removed nothing.

**Re-run on real quotes, BT-2 to BT-8** † ([report](RESEARCH/backtest-real-quotes.md), [each study](RESEARCH/studies)). Repeated the studies above with real closing quotes. Almost every answer was "keep what we have", mostly because every version lost so much that differences were noise.

**Margin rules** ([report](RESEARCH/d131-margin-rules.md)). The settings and baseline for testing wing width, the trend filter and the 40% open-risk cap. A brief, not a result.

**Candidate ledger** ([report](RESEARCH/candidate-ledger.md)). The outcome of every trade the simulator could have picked, 55.6 million rows. The average margin trade lost money after costs, and almost nothing before.

**ML: price move and volatility** ([report](RESEARCH/ml-m1.md)). Volatility could be forecast better than our standard method, but the ranges were badly calibrated. Direction could not be forecast. The volatility forecast is the one idea worth returning to.

**ML: trade outcomes** ([report](RESEARCH/ml-m2.md), [in the backtest](RESEARCH/ml-backtest-arms.md)). Failed its promotion rule. Ranking, filtering or sizing with it passed nothing.

**Deep learning** ([report](RESEARCH/ml-dl-challengers.md)). Five models, two trade families, no pass.

**A/B test harness** ([report](RESEARCH/experiments/XP-1-aa.md)). Identical copies traded side by side. XP-1 was stopped, XP-2 was invalid, and XP-3 found no difference after 10 sessions, as it should. No real A/B test was ever run.
