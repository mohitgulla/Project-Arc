# Project Arc plan

The plan of record. Limit: 12 KB, checked in CI. Live card status is on the Kanban board `project-arc`, not here.

| For | Read |
|---|---|
| Why a rule exists | `docs/DECISIONS.md` |
| Running, halting, fixing | `docs/RUNBOOK.md` |
| Mistakes not to repeat | `docs/LESSONS.md` |
| What was tested, and the count | `docs/RESEARCH.md` |
| Anything before 2026-12-28 | `docs/archive/2026-12/` (history, not rules) |

## 0. Decisions

All decisions are in `docs/DECISIONS.md`. If a card needs one that is not there or in section 5, block the card and ask. The ones that shape everything:

- **SPY only, driven by rules, no LLM in the trading path** (D200).
- **Proof order:** 2010-2019 test, one 2024+ holdout read, shadow, paper, live. Shadow and paper may start early. Live may not (D203, D204).
- **SPY spreads close the session before expiry** (D202).
- **Stop date:** 2027-06-30 if nothing has passed both history tests (D208).

## 1. Goal

A small system that tests option rules on SPY honestly, then trades the ones that pass.

We do not have a proven strategy. One candidate passed our 2020-2023 test, on 71 overlapping trades. **It failed the 2010-2019 test (E33.7, 2026-12-29), so it cannot go live and the holdout stays sealed.** SPY and T-bills are the benchmark on every results page.

**The candidate (S1):** sell a SPY put spread, short leg at 16 delta, $5 wide, 30 days to expiry, entered weekly. Enter only when all four rules pass:

- SPY is above its 200-day average
- VIX3M is above VIX
- implied volatility is above recent realised volatility
- no Fed decision or CPI release today or in the next 2 sessions

| # | Runs in shadow | Purpose |
|---|---|---|
| S0 | Hold SPY; hold T-bills | Benchmarks |
| S1 | The candidate, closed the session before expiry | Main candidate |
| S2 | Same trade every week, no rules | Control. First on paper, because it trades every week |
| S3 | S1 on XSP, held to cash settlement | No assignment risk, higher cost |
| S4 | S1 with two rules (uptrend, implied above realised) | Do fewer rules do as well? |
| S5 | S1 with entries spread across days, same total risk | Does the weekday matter? |

## 2. Architecture

```
market data --> inputs --> rules --> signal (fired or blocked)
                (value,    (every        |
                 source,    minute)      v
                 age)                pick legs --> gate --+--> shadow trade (always)
                                                          |
                                                          +--> approval --> order
                                                               (paper or live, all checks passed)
                                                                              |
                          results <-- ledger per strategy <-- fill <----------+
```

| Part | Job | State |
|---|---|---|
| `strategies` | Versioned YAML files; the hash is stamped on every row and order | New |
| `feed`, `rules` | Read inputs, evaluate conditions | `arc/watcher`, `arc/rules` exist |
| `engine` | The only process that trades: evaluate, log, order, watch, reconcile | New, from the watcher |
| `select` | Turn "16 delta, $5 wide, 30 days" into legs | Cut from the scanner |
| `gate` | Refuse unsafe orders | Keep, simplify |
| `approve`, `execution`, `broker` | One order path; Alpaca paper, Robinhood live | Keep, trim |
| `shadow` | Record would-be trades; cannot reach a broker | New |
| `book`, `reconcile` | Ledger per strategy; compare with the broker | Keep, simplify |
| `research` | Backtests, trial log, parity checks | `arc/research` exists |
| `report` | Rule impact and strategy results | New |

**Boundaries that do not change**

1. The gate is pure code: no network, no LLM, and a missing input means reject.
2. Only `arc.execution.submit()` sends orders. It needs a gate token and an approval for the same hash.
3. Paper is the default. No live order before 2027-01-04 or without the owner's switch.
4. Only the owner clears a halt.
5. The same rule code runs in backtest, shadow, paper and live.
6. An unknown input blocks entries and never blocks exits.
7. Changing a strategy's structure, rules, exits or costs makes a new version, which starts again in shadow.

**Timing:** rules are checked and logged every minute. Entries are decided once, at 15:45 ET on the first session of the week. Open positions are checked every minute.

Data contracts are pydantic models in `arc/models.py`.

**Today the old code is still in the repo.** The old trading loop is off and must stay off. E37 deletes it once nothing new imports it.

## 3. Phases and gates

| Phase | Epic | Done when |
|---|---|---|
| 0 Safe and clean (**now**) | E32 | Unneeded jobs paused, inputs fixed, alerts reach the phone, short docs |
| 1 Evidence | E33 | 2010-2019 read once: pass, fail or inconclusive |
| 2 Engine in shadow | E34 | S1 to S5 run on the same quotes and match the backtest |
| 3 Tower and Slack | E35 | Rule states readable on a phone; 5 to 10 posts on a quiet day |
| 4 Paper orders | E36 | 20 sessions, one full trade cycle, all failure drills pass |
| 5 Delete old code | E37 | Nothing old is imported |
| 6 Live | E38 | Only after G2 to G5 pass |

| Gate | What must be true | Who decides |
|---|---|---|
| G1 Registered | Spec, pass rule and costs committed before any result | Automatic |
| G2 History | Passes one read of 2010-2019 (S1 failed, E33.7) | Rule set in advance |
| G3 Holdout | Passes one read of 2024+ (E30.7) | Owner approves the read |
| G4 Shadow | 20 sessions with no unexplained difference from the backtest (E34.14) | Automatic report |
| G5 Paper | 20 sessions, one full cycle, drills and Sentinel audit done (E36.6) | Owner |
| G6 Live | G2 to G5 passed, date lock passed, owner's switch on (E29.9) | Owner |

At most three strategies get a 2010-2019 read. The first is tested at 5%, the second and third at 2.5%. "Inconclusive" does not unlock live.

## 4. Work

An arrow names the cards that must finish first.

**Kept from before the rebuild**
- E30.6 Spread cost log by time of day (quotes only)
- E30.7 One holdout read of the frozen strategy (2024+) ← E33.7, E30.6
- E29.8 Readiness audit before paper orders ← E36.3, E34.4, E34.14, E34.15
- E29.9 OPS · Owner: live go-live ladder ← E38.2
- E29.10 Evaluate Robinhood data tools

E32.8 archives the older open cards: E24.3, E24.4, E29.6, E30.8, E31.3, E31.4.

**E32 Make it safe and clean**
- E32.0 OPS · Owner: off-machine alert account, pause the Analyst
- E32.1 Freeze the old system: tag, backups, tested restore
- E32.2 Pause every job the rebuild does not need ← E32.1
- E32.3 Fix CPI and Fed dates ← E32.2
- E32.4 Fix VIX timing and backup, IWM volatility, open-interest gap ← E32.2
- E32.5 Off-machine alert, faster health check, nightly backup ← E32.0, E32.1, E32.2
- E32.6 New short docs and decision list ← E32.2
- E32.7 Cut the Arc project skill to about 90 KB ← E32.6
- E32.8 Board and cron cleanup ← E32.1, E29.10
- E32.9 OPS · Owner: choose where the data archive goes
- E32.10 Copy the data archive, then remove what the owner approves ← E32.9, E32.1, E32.2

**E33 Evidence**
- E33.1 Research package from the old backtester ← E32.1
- E33.2 Trial log: register every study, count every version ← E33.1
- E33.3 SPY option history 2008-2019, checked against our data ← E33.2
- E33.4 Matching 2009-2019 inputs ← E33.2
- E33.5 Recheck 2020-2023: close before expiry, narrower width, cash settlement ← E33.2
- E33.6 Freeze the 2010-2019 test, confirmed by the owner ← E33.3, E33.4, E33.5
- E33.7 Read 2010-2019 once (G2) ← E33.6
- E33.8 Check the tracked indicators once on 2010-2019 ← E33.7

**E34 New engine in shadow**
- E34.1 Shared helpers, part 1: time, rule syntax, HTTP, job types ← E33.1
- E34.2 Shared helpers, part 2: account and quote readers ← E34.1
- E34.3 Exits need only the held legs, a quote and the account ← E34.2
- E34.4 Reconcile false alarm, opens-only mismatch halts, two halt commands ← E34.3
- E34.5 New database, active halts copied in ← E34.2
- E34.6 Strategy files, version hash, stage file, CI rule ← E34.5, E33.2
- E34.7 Order contract: intents, and a hash that names the strategy ← E34.4, E34.6
- E34.8 New gate rules ← E34.7
- E34.9 Daily and live inputs with source, time and age ← E34.5, E32.3, E32.4
- E34.10 Engine service: evaluate and log every minute ← E34.6, E34.9
- E34.11 Signals, leg selection, gate for every shadow trade ← E34.8, E34.10
- E34.12 Shadow book: three fill prices, marks, exits, benchmarks ← E34.11
- E34.13 Rule impact and daily scores ← E34.12
- E34.14 Parity checks (G4) ← E34.12, E33.2
- E34.15 The 12-job schedule ← E34.10, E32.5

**E35 Tower and Slack**
- E35.1 Rules page ← E34.10
- E35.2 Home page ← E35.1, E34.12
- E35.3 Trades, Results and System pages ← E35.2, E34.13
- E35.4 Slack: one thread a day ← E34.13, E34.15

**E36 Paper orders**
- E36.1 Opens: standing approval, order steps, fills, ledger ← E34.12
- E36.2 Exits: close before expiry, assignment check, retries ← E36.1
- E36.3 Order recovery and reconcile inside the engine ← E36.2
- E36.4 OPS · Owner: clear the halts, start paper with S2 ← E29.8
- E36.5 Failure drills ← E36.4
- E36.6 20 sessions and one full trade cycle (G5) ← E36.5, E34.14, E35.4

**E37 Delete old code**
- E37.1 Broker lookup out of the experiments package ← E36.3
- E37.2 ML ← E34.2, E35.3
- E37.3 A/B experiments, keep the statistics ← E37.1, E37.2
- E37.4 Stock backtester and its CI jobs ← E37.3, E33.7
- E37.5 Personas, LLM pipeline, old loop ← E37.4, E36.6
- E37.6 News, company data, stock universe ← E37.5
- E37.7 Old Tower pages and Slack code ← E37.6
- E37.8 Control panel, and shrink the rest ← E37.7

**E38 Live preparation**
- E38.1 XSP: accepted in review, and at what cost? ← E32.2
- E38.2 New engine in live shadow, 5 sessions ← E36.6, E30.7, E38.1, E37.1

## 5. Risk limits

The gate for the new engine enforces the trade limits: `arc/gate/intent_rules.py`, with ceilings in `arc/strategies/stages.py` (D222 to D239). `config/live.yaml` may only be stricter. The old gate reads `arc/config.py` until E37.5.

| | Shadow | Paper | Live |
|---|---|---|---|
| Account basis | $5,000 per strategy | $5,000 per strategy | $5,000 |
| Max loss per trade | $500 | $500 | $500 |
| Open spreads | 4 | 2 | 1 at first, then 2 |
| Contracts per trade | 1 | 1 | 1 |
| Daily loss halt (stops opens only) | 10% | 10% | 10% |
| Approval to open | None | First by button, then standing | Every trade by button |
| Approval to close | None | Standing | Standing in Arc; Robinhood may still ask in its app |

- **Always on:** halts, gate token and price band, price grid, defined risk, buying power, 40% open-risk cap, one entry per window.
- **Live only:** $2,000 equity floor and 2 opens a day.
- **A close is stopped only by:** the owner's full stop, holdings in doubt, no usable quote, or Robinhood waiting for approval. No quote means retry every minute, never a market order.
- **Expiry:** closing starts the afternoon of the session before expiry. If still open, Arc alerts, stops opens and keeps trying until 15:15 ET on expiry day (12:15 on early closes).
