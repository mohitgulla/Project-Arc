# Lessons

What the first version of Arc taught us. Keep it under 8 KB. The source is in brackets: a decision id, or a file in `docs/RESEARCH/`.

## Safety

- **Halts must not trap exits.** A full halt once froze stops and profit locks. (D122)
- **An exit must depend on as little as possible.** One losing position could not be closed, first because quotes were wide, then because an unrelated volatility input was missing. It took its full loss. (E34.3)
- **A halt that never expires blocks the next day.** (D137)
- **A false alarm is also a failure.** Reconcile once reported "+0 shares" missing and halted everything. (E34.4)
- **Lock live trading in code and with an owner switch.** Config alone can be flipped from Slack. (D142)
- **Stop when an order appears that Arc did not place.** (D142)
- **A watchdog on the same machine cannot report that the machine is off.** The Mac was down from December 4 to 23 and nobody was told. (E32.5)
- **Starting a new database clears its halts silently.** Copy the active ones in first. (E34.5)

## Broker

- **After sending an order, only a clear refusal is a refusal.** A crash, timeout or unreadable answer means unknown: look it up by client id, adopt it, or halt. (D71)
- **Write "about to send" just before sending.** Otherwise a crash leaves no trace. (D142)
- **Set HTTP timeouts yourself.** alpaca-py sets none. (D71)
- **Never leg into a spread.** Both legs go in one order.
- **Alpaca spread orders must leave out the top-level symbol.**
- **Paper hides problems.** It accepts prices off the exchange grid and fills too kindly. (D66, `live-sim-recon.md`)
- **Robinhood sends no charset.** Decode as UTF-8. Compare tool schemas without their descriptions, which change often. (`robinhood-spike.md`)
- **The Robinhood account has no leverage.** Buying power equals cash. (`robinhood-spike.md`)
- **Test orders belong in a test account.** Stray test fills halted production twice.

## Data

- **Quotes after the close lie.** A stale quote once showed QQQ down 2%. Use the daily close. (D102)
- **One exchange is not the market.** IEX carries about 5% of volume. Use SIP for history. (D132)
- **A source can vanish quietly.** Cboe's volatility feed began refusing us on 2026-11-20. Alert on missing data, not only on errors.
- **A calendar runs out.** Our CPI dates ended in December 2026 and would have blocked every entry. Alert before the last date. (E32.3)
- **Publishing times matter.** We fetched VIX at 18:30; it is published about 21:21. (E32.4)
- **Never fill a missing input with a guess.** Unknown blocks entries, and never blocks a required exit.
- **Some history cannot be bought back cheaply.** Check a copy before deleting the original. (D213)

## Testing

- **Hard-coded dates expire.** They caused 7 of 15 failed runs, and main stayed red from November 6 to December 24 unnoticed. (D145)
- **Tests inject the clock.** Live checks count only in market hours.
- **A skipped test is not a pass.**
- **Comparing floats as text fails between macOS and Linux.** Use `tests/golden_compare.py`.
- **A feature that nothing writes to never turns on.** Check that a table has a producer outside the tests.

## Statistics

- **Cost decides the result.** One backtest book made $1.7K at mid prices and lost $17.4K after costs. (`loss-attribution.md`)
- **A high win rate is not profit.** 71% wins, still a $17.7K loss. (`strategy-review-2026-12.md`)
- **Remove the market's move first.** A SPY put spread that made +1.5 net made +0.1 after that. (`strategy-review-2026-12.md`)
- **Our expected-value score did not predict results.** Its correlation with outcomes was about zero or negative. (`loss-attribution.md`)
- **Losses arrive together.** The 12 full losses of the unfiltered SPY put spread fell in 5 clusters.
- **No full loss in 71 trades does not mean none is coming.** The trades overlap, and the data cannot rule out a rate above break-even. (`index-entry-rules.md`)
- **Early exits did not help.** 54 of 69 stopped trades would have ended in profit. (`index-exit-rules.md`)
- **Look at the weeks a study could not trade.** One version passed only because its width was not listed in the week of the one full loss. (`index-live-gaps.md`)
- **Looser rules add winners and also the big losses.** One full loss costs about 10 wins.
- **Write the rule before the run, and count every version tried.** The count is in `docs/RESEARCH.md`.
- **2024+ is not untouched.** Seven earlier studies read it. A pass there is weaker evidence than it sounds.
- **Paper checks the plumbing.** It cannot prove a profit.

## Building

- **LLM calls in the trading path cannot be backtested.** So we could never tell whether they helped. (D200)
- **299 settings are too many.** Nobody knew which mattered. (D26)
- **Docs that only grow stop being read.** PLAN and DECISIONS have a size test for this reason.
- **Fix the design before adding a filter.** Most of our filters treated symptoms of trading costly stock options.
