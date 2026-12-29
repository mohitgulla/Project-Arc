# Arc strategy review (2026-12-26, D146)

Status: accepted by the owner 2026-12-26 (D146). Tasks live in docs/archive/2026-12/PLAN.md §4 (E30, E31) and on the board.

## 1. Recommendation
Perfect the index track first (SPY, then QQQ/IWM). Pause new stock-selection trades and keep that track as research.
Reason: lower trading cost. We have not shown an edge on either track.

## 2. Pilot on our own quotes
Entries weekly, 2020-01 to 2023-12. SPY/QQQ/IWM against 18 large stocks. ThetaData closing quotes, 48 months, about 95.7K simulated trades.

- Fills: mid +/- 0.25 x spread, plus fees.
- Managed: take profit at 50% (of credit, or of max loss on debits), else exit at 21 DTE (45-DTE entries) or 5 DTE (14-DTE entries). No stop.
- All figures are average return as % of max loss per trade.
- "Delta-adjusted" subtracts entry delta x the underlying's move.

45-DTE entries, managed:

| structure | index win | index before cost | index net | stock win | stock before cost | stock net |
|---|---|---|---|---|---|---|
| bull put 30/15 delta | 76% | +1.2 | +0.5 | 70% | +2.2 | -2.4 |
| bull put 16/7 | 82% | +0.8 | +0.4 | 74% | +2.0 | -3.3 |
| iron condor 16/7 | 64% | -0.6 | -1.4 | 59% | 0.0 | -5.3 |
| bear call 30/15 | 64% | -2.7 | -3.9 | 65% | -2.1 | -6.6 |
| call debit 50/25 | 60% | +4.0 | +2.2 | 55% | +6.5 | -3.9 |
| long call 70 delta | 57% | +4.7 | +3.9 | 53% | +5.5 | +2.3 |
| put debit 50/25 | 49% | -3.2 | -5.6 | 48% | -1.9 | -13.2 |

- Index minus stock, net, paired by month: bull put 30/15 +3.1 [90% CI 1.5, 4.5]; condor +4.1 [2.9, 5.2]. Before costs: -1.1 [-2.8, 0.5] and -0.7 [-2.1, 0.5]. The advantage is cost.
- SPY alone, bull put 30/15, 45 DTE managed: 78.5% wins, +1.5 net [-2.4, 4.9], delta-adjusted +0.1 [-1.3, 1.3]. The small profit is market direction.
- No managed index cell has a delta-adjusted return whose CI is above zero.

Limits: closing quotes only; the 18 stocks were picked today, which flatters stocks; trades overlap; many cells were viewed, so nothing here is a pass. 2024+ was not read.

## 3. Our earlier evidence
- Margin book, C500, 2020-23 (loss-anatomy): 480 trades, 71% wins, -$17.7K; -$0.5K before costs. A high win rate did not mean profit.
- Newer sim (baseline_d125, c500_dev, margin): 244 trades in SPY/QQQ/IWM/DIA made +$3.9K. The other 265 lost $18.9K, though they were +$0.8K before costs.
- The older sim put the loss on ETFs instead, so where the loss lands is not stable between sim versions. The cost finding is.
- Paper: the last 30 closed trades average -$133; the scorecard gate is already holding new opens.
- Our expected-value ranking had near-zero or negative correlation with results (loss-attribution).

## 4. Strategy review

| family | evidence | verdict |
|---|---|---|
| Index put credit spread | Best-supported defined-risk premium trade, but thin. OptionKrafter, SPY 2013-25, 30 delta, $5 wide: 70-75% wins, net negative at 7/14/30/45 DTE, +$1,569 at 60 DTE | Test first |
| Index call debit / deep call | Positive in pilot, mostly market direction | Test as benchmark and trend sleeve |
| Iron condor / butterfly | Cboe CNDR +0.8%/yr, BFLY -2.3%/yr since 2007 vs S&P 10.7% (Proflex) | Control only |
| Cash-secured put, wheel, covered call | Put-writing did better than condors, but one SPY lot is about $75K | Too large for $5K |
| Poor man's covered call | Long-dated history is not in our data (max about 60 DTE) | Parked |
| Short strangle | Undefined risk | Excluded |
| 0DTE | Vilkov (2016 to Feb 2026): premium small, hard to monetise after frictions; some conditional rules work. We have no intraday history | Later, needs data |
| Calendars, earnings trades | Event gaps; the article's TSLA example gapped against the position | Parked |
| Bear call / bear put | Negative in pilot | Only with a proven regime rule |

- Dew-Becker and Giglio (June 2026): S&P option-selling alpha disappeared around 2012. This is the main reason not to assume a premium.
- Management: The Options Bench (SPY 2010-23) finds 50% / 21-DTE exits have no proven return benefit on defined-risk spreads; the 21-DTE exit cuts the worst month.
- Entry filters: HelioQuant tested 46 on ~14-DTE put spreads; none passed.
- SPY vs XSP (TradeWize, 30 Oct 2026): XSP spread is about 2-3x SPY. XSP is cash-settled with 60/40 US tax. Start with SPY.

### Supplied sources
- Reddit 195crkc: anecdotes. Repeated advice is 30-45 DTE index debit spreads; useful as a test cell only.
- Reddit 1yubttc ("I backtested 6,960 options strategies..."): NOT READ. Every route tried was blocked. Needs a paste.
- Article: defined risk and small size are sound. "Consistent income" is not supported by the evidence above. Its size rule for ETF put spreads is 2-3% of account ($100-150 on $5K), tighter than our $500 cap.
- The six case studies are single trades: useful for mechanics, no statistical weight. The eBooks and templates were not reviewed.

## 5. $5K constraint
Median 2023 max loss, 45-DTE bull put 30/15: SPY $1,354, QQQ $1,312, IWM $686. The live cap is $500.
So live needs roughly $5-wide spreads, whose cost share is likely higher. The study must test the tradeable width, not the pilot's delta width.

## 6. Tasks
See docs/archive/2026-12/PLAN.md §4, E30 (index strategy) and E31 (trigger engine). Parked: stock-selection track (needs a cost cap and a signal that beats random picks) and intraday / 0DTE (needs paid 1-minute quotes).

## 7. Pass / stop rule (fixed before E30.3)
Pass needs all of:
- delta-adjusted net return with a 90% CI above 0, corrected for the number of cells
- positive at 0.5-spread fills
- positive in 3 of 4 years
- max drawdown at or below 20% at live sizing
- still positive in the holdout

Stop: if no cell passes, nothing goes live, and we report that SPY shares are the better use of the money.

Paper trading checks fills and operations; it cannot prove the edge. With pilot variance, detecting +3% of risk per trade takes about 324 independent trades.

## 8. Owner decisions (2026-12-26)
1. Index first; new stock opens stay paused.
2. No live opens until E30.7 passes, even after 2027-01-04.
3. Intraday data waits until after E30.5.
4. Entries and exits should fire on criteria instead of a 10-minute loop (E31).

## Sources
- Papers: dew-becker.org/documents/option_decline.pdf; SSRN 4641356 (Vilkov)
- Vendor or blog backtests: optionkrafter.com/blog/45-dte-rule; theoptionsbench.com/managing-options-trades-backtest; helioquantai.com/en/insights/put-spread-entry-filters-test; proflexfinance.com/insights/iron-butterfly-vs-iron-condor; tradewize.io/blog/spy-vs-spx-vs-xsp
- Case studies: optionstradingiq.com
