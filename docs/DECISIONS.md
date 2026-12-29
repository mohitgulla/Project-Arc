# Decisions

One line per decision: the rule, why, and the date. If two rows conflict, the higher number wins.

- **New decision:** take the next free number from D216, checking main and open PRs. Never renumber or reuse an id.
- **Limit:** 12 KB, checked in CI. To make room, shorten a row. Details go in the PR or `docs/RUNBOOK.md`.
- **Old text:** D1 to D147 in full: `docs/archive/2026-12/PLAN.md` §0. Code comments still cite them.

## SPY rebuild (approved by Mohit 2026-12-28)

| Id | Rule | Why |
|---|---|---|
| D200 | Rebuild Arc around SPY, driven by rules. No LLM in the trading path | The old system lost money and its exits were mostly LLM calls |
| D201 | New engine and database in this repo. Tag, archive, then delete the old code | Keeps the tested gate, order path and brokers |
| D202 | SPY spreads close the session before expiry. Test XSP held to cash settlement | An assigned SPY contract is far bigger than the account |
| D203 | Test on 2010-2019 first, then read the 2024+ holdout once | A failure there saves the holdout |
| D204 | Shadow and paper may start before the history tests pass. Live may not | They test the system, not the profit |
| D205 | Live holds 1 open spread at first, then 2 | Every SPY put spread is the same bet |
| D206 | Drop stock-only gate rules, wash sale included. Mismatch halts stop opens only. Two halt commands: stop opens, stop everything | Nothing unrelated may block an exit |
| D207 | Paper: approve the first trade by button, then standing approval per strategy version. Live: the owner approves every open; Arc may close by itself | A close must not wait for a person |
| D208 | If nothing has passed both history tests by 2027-06-30, stop building strategies | Limits time spent without an edge |
| D209 | Archive old docs and cards on the same board. Pause the Analyst | Keeps the test count and the audit trail |
| D210 | Pause every job the rebuild does not need | They cannot affect a SPY trade |
| D211 | One paper account: the experiment account, if flat. Keep the old one as a record | One clean ledger |
| D212 | Early assignment: Arc stops opens and alerts, the owner acts in the broker app | Arc has no approved way to trade shares |
| D213 | Copy the 40 GB data archive to a drive or cloud. Remove nothing until it is verified | Some of it cannot be bought again cheaply |
| D214 | After a reboot Arc may wait for a login. Accepted for paper, decided again before live | An alert covers it |
| D215 | Track ADX, MFI, EMA and volume shelf without blocking trades. Keep the four-rule baseline. Check them once on 2010-2019 | Looser rules earned less on 2020-2023 |
| D216 | Every strategy version is counted in `docs/RESEARCH/trials.jsonl`, seeded at 350. A study is registered before it runs, and refused if its spec or code is not committed or the same spec gave another result. 2010-2019: three strategies, one spec each. 2024+: one read. Both need the owner's approval named in a merged spec (E33.2, 2026-12-28) | The count sets how strong a result must be |
| D217 | The 2010-2019 test uses the free `lambdaclass` SPY option file, its bid-ask spreads times 1.5. Its "rejected" verdict and limits stand (E33.3, 2026-12-28) | Mid prices match ours in 2020-2023, but spreads are a third narrower. Unknown before 2020 |
| D218 | Amends D24. A close reads only the held legs, their quotes and the account. Its limit may reach the spread width plus one price step per leg (0 plus one step per leg for a debit spread being sold). Wide, skewed or off-curve quotes and an old account read warn. A missing or stale leg quote still blocks: alert, retry every minute, never a market order. A long leg with no bid counts as zero (E34.3, 2026-12-28) | A losing spread expired while its closes were refused over quote quality |
| D219 | The stored ETF closes of 2018-2022 are corrected in a new folder, read with `closes: official`. Old files and specs stay (E33.9, owner 2026-12-28) | They were the tape's last trade, up to $7.13 off |
| D220 | Details of D206. A mismatch halt also freezes the positions in doubt: legs not held in full at the broker, a contract shared with such a position, or an own order with an unknown result. They send no exit until the owner's `!resume`; all others do. `!stop opens`, `!stop all` (`!halt`) and `!resume` act on both databases; unclear text means stop all (E34.4, 2026-12-28) | Closing what the broker may not hold opens a new position. A halt must not half-clear |
| D221 | 2010-2019 test (gate G2): `spy-2010-2019.yaml`. A loss of 50% of the maximum is a full loss; drawdown is measured at $5 wide. Rules read at the previous close decide. Expiry: nearest 30 days, within 23 to 37, where the width can be built. Live reads the previous close of VIX and VIX3M (E33.6, owner 2026-12-29) | Fixed before any result was read |

**Older rows changed in part:**

- **D24** (D206, D218): the price limit and quote checks of a close follow D218.
- **D142** (D205, D207): the live limit is 1 spread, then 2 (was 4), and Arc may close by itself.
- **D146** (D203, D204): the 2010-2019 test comes before the holdout, and paper no longer waits for a pass.

They take effect as their cards merge (E34.8, E36.1). Until then the old rows hold.

## Carried over unchanged

| Id | Rule | Why | Date |
|---|---|---|---|
| D6 | Python 3.12 through uv | One locked toolchain | 2026-09-27 |
| D10 | Only the owner approves | Owner's money | 2026-09-27 |
| D11 | Workers push branches and open PRs; review before merge | No unreviewed code | 2026-09-27 |
| D17 | Work starts from latest main, after parent PRs merge | Avoids stale branches | 2026-09-27 |
| D20 | One Slack thread per card | Findable history | 2026-09-27 |
| D23b | Sentinel is an independent audit in its own profile | Second opinion | 2026-09-27 |
| D24 | One gate token covers a price band; every step stays inside | Price steps need no new approval | 2026-09-27 |
| D29 | Tower and dashboard bind to the Tailscale IP only | Nothing public | 2026-09-28 |
| D32 | At most 200 broker option orders a day, with a reserve for closes | Runaway guard | 2026-09-28 |
| D39 | The tick never waits on a slow job | Exits stay on time | 2026-10-01 |
| D40 | Alert on coverage for fast jobs, on each missed slot for slow ones | Less noise | 2026-10-01 |
| D42 | Reviewers use pinned helper skills only | Stay independent | 2026-10-03 |
| D43 | Day P&L starts from Arc's own prior close mark | Broker `last_equity` was wrong | 2026-10-03 |
| D48 | Tower is designed for the phone first | How it is read | 2026-10-04 |
| D66 | Every limit sits on the exchange price grid | Off-grid orders are rejected | 2026-10-09 |
| D70 | Paper and live never share a store; only live closes are live evidence | Paper fills flatter | 2026-10-09 |
| D71 | An unknown submit is looked up by client id, never assumed or resent | No double orders | 2026-10-09 |
| D72 | A dead order ladder is detected, fenced and adopted | No orphan orders | 2026-10-09 |
| D82 | Parse each config file once per version | Speed | 2026-10-10 |
| D102 | After the bell use the daily close; benchmark spread at most 0.5% | Stale quotes faked a 2% drop | 2026-10-12 |
| D106 | Compared books read the same reference data | Else they differ by input | 2026-10-13 |
| D114 | Retry only short GET failures, never a submit or cancel | No double orders | 2026-10-14 |
| D122 | The daily-loss halt stops opens only, after 2 ticks in a row | A full halt trapped exits | 2026-10-16 |
| D129 | Check broker options buying power; unknown means no trade | Fail closed | 2026-10-17 |
| D132 | Use SIP bars for history | IEX is one exchange | 2026-10-17 |
| D134 | CI runs in parallel jobs with one required `check` | Speed | 2026-10-17 |
| D137 | A daily-loss halt ends with its session, with an audit row | It blocked the next day | 2026-10-26 |
| D141 | Reviewer reports use the sectioned Slack layout | Readable | 2026-10-28 |
| D142 | Robinhood is the live venue. No orders before 2027-01-04 or without the owner's switch. $500 per trade, 2 opens a day, 1 contract, 10% daily loss halt, $2,000 equity floor | Small, bounded start | 2026-12-23 |
| D144 | Heavy tests run on relevant changes and nightly | Speed | 2026-12-24 |
| D145 | Red main is reported in Slack; a nightly run sets the clock 60 days ahead | Main was red for weeks unseen | 2026-12-24 |
| D146 | Index first. No live opens until a frozen strategy passes; stop if nothing beats the benchmarks | Lower cost, no edge shown yet | 2026-12-26 |
| D147 | Arc work runs in the `arc` profile | Keeps other work out | 2026-12-26 |

## Rewritten for the rebuild

Old ids, new wording of 2026-12-28.

| Id | Rule (rewritten) | Why |
|---|---|---|
| D1 | The broker is an adapter: Alpaca for paper, Robinhood for live | One order path |
| D2 | One Slack bot, no persona labels | Personas go |
| D3, D8 | Cloud models only for development and reviewers, never for trading | Cannot be backtested |
| D4 | Defined-risk SPY structures only, from the strategy file | Loss is capped |
| D5 | Kanban workers in worktrees with review; 1 at a time on this board | Fewer conflicts |
| D7 | Data: ThetaData history, Alpaca free feed, Robinhood live quotes | Enough for SPY |
| D9 | SPY trades. QQQ and IWM are sign checks only | The candidate did not pass on them |
| D16 | Jobs come from one short schedule file | Easy to read |
| D18 | Size is the smaller of the max-loss cap and the contract cap; if one contract does not fit, no trade | Never round up risk |
| D19 | One exit rule: the one that was tested | Others did not help |
| D22 | Every decision is logged with a reason; one plain card layout | Can be explained later |
| D25, D128 | One account profile: margin, defined risk | Matches the live account |
| D26 | Small control set: halt, resume, orders on or off, a few limits | 299 settings were too many |
| D27 | Every run records config version, git sha and inputs | Can be reproduced |
| D34 | Auto-approve is one switch per environment; live opens never use it | D207 |
| D35 | Read-only Tower with five pages | D200 |
| D36, D37 | One Slack thread a day, one line per change | Less noise |
| D52 | Schedules are set by clock time | Predictable |
| D62, D116 | One dollar-delta cap and one max-loss cap; beta is 1 for SPY | One symbol |
| D73 | Close before expiry, and the backtest does the same | D202 |
| D80 | Paper mirrors live size: $5,000 per strategy | Comparable results |
| D84 | Keep the ThetaData history. No raw rows in git. The holdout is 2024+ | Licence; honest test |
| D85 | Config defaults equal the running config | No hidden overrides |
| D86 | A strategy change needs a frozen spec and a recorded result. CI fails a strategy, exit or cost change without a study of the same hash or `Fix: <reason>`. Shadow needs only a registered study (E34.6, 2026-12-28) | No untested changes |
| D101 | Gate again when the price leaves the band; no retry of missed ideas | Entries have a fixed window |
| D125 | Keep a small live-versus-backtest fill comparison | Checks cost assumptions |
| D131 | Keep the 40% open-risk cap. The 200-day filter is a strategy rule, as in the backtest | Can be measured |
| D143 | Robinhood data may be used for paper trading, SPY needs only | Owner, 2026-12-26 |

## Retired

History only: code that E37 deletes.

- **Personas and news:** D12, D13, D14, D15, D21, D28, D30, D31, D33, D45, D46, D47, D49, D53, D54, D55, D56, D60, D61, D63, D65, D68, D91, D94, D96
- **Stock universe:** D51, D58, D64, D67, D81, D90, D123, D138
- **Stock entry and exit tuning:** D23a, D41, D57, D76, D77, D78, D79, D83, D97, D98, D118
- **A/B experiments:** D44, D69, D74, D75, D108, D111, D112, D117, D119, D120, D130, D135, D136
- **Study queue and ML:** D121, D126, D127, D133, D140
- **Old Tower and Slack look:** D38, D50, D59, D87, D88, D89, D92, D93, D95, D99, D100, D103, D104, D105, D109, D110, D113, D115, D124, D139

D107 was never used. D23 was used twice: D23a is the managed exit value, D23b Sentinel.
