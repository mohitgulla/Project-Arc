# Runbook

How to run, stop and fix Arc. Keep it under 25 KB. Run commands from the repo root of the main checkout.

Old detail is in `docs/archive/2026-12/OPS.md`. Code comments that say "OPS §5.12" mean that file.

**Contents:** 1 Stop trading · 2 Setup · 3 Jobs · 4 Monitoring · 5 Reconcile and orders · 6 Expiry and assignment · 7 Data · 8 Rules and watcher · 9 Studies · 10 Remote access · 11 Robinhood live · 12 Tests and CI · 13 Backup and restore

## 1. Stop trading

| Want | Slack | Shell |
|---|---|---|
| Stop everything, exits included | `!stop all <reason>` (or `!halt`) | `.venv/bin/arc halt --actor <owner id> --reason "<why>"` |
| Stop new trades, let exits run | `!stop opens` or `!stop opens: <reason>` | the same with `--scope opens` |
| See active halts | - | `.venv/bin/arc halt-status` (exit 0 = not halted) |
| Clear halts (**owner only**) | `!resume` | `.venv/bin/arc resume --actor <owner id>` |

- **A full stop also stops exits.** With a position open, prefer `!stop opens` unless you want nothing to trade. The reply says whether exits still run.
- **Each command covers the audit store and the engine's database** (section 13) and reports on each. If one fails, the reply says which one was not stopped or not cleared.
- Text that starts like a stop, halt or resume command but is unclear counts as `!stop all`, never as a resume. A bare `!stop` also interrupts the Hermes agent.
- Once `data/arc-live.db` exists, the Slack commands act on paper and live. In live, `!stop all` also cancels Arc's Robinhood orders; `!stop opens` leaves its closing orders working.
- A worker never clears a halt, not even one that looks wrong.

**Halts Arc raises by itself**

| Halt | Stops | Ends |
|---|---|---|
| Daily loss, after 2 checks in a row | Opens | At the next session's first tick |
| Position open too close to expiry, or an assignment | Opens | Owner |
| Reconcile mismatch | Opens, and the exits of the positions in doubt (`arc halt-status` lists them) | Owner |
| Live kill switch | Opens | Owner |
| Live store has stale paper data | Opens | By itself on the next healthy tick. Fix the paper job it names |

**Two halts are active today:** an expiry guard (2026-11-20, opens) and a reconcile mismatch (2026-11-23, everything). They stay until the owner clears them (E36.4).

## 2. Setup

```
uv sync --locked              # Python 3.12, from uv.lock (add --extra ml only for ML work)
make check                    # lock, lint, format, audit, tests
make web                      # Tower web app (Node 22.12 or newer)
```

**Secrets** are in `~/.hermes/.env` (mode 0600), never in git, Slack or a log. Names only:

| Variable | For |
|---|---|
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL` | Production paper account |
| `ALPACA_TEST_API_KEY`, `ALPACA_TEST_SECRET_KEY` | Integration tests only |
| `ALPACA_EXP_*` | Experiment paper account; the rebuild's one paper account if it is flat (D211) |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | Slack |
| `ARC_GATE_SECRET` | Signs gate tokens |
| `ARC_APPROVER_SLACK_USER_IDS` | Who may approve and change settings |
| `CLAUDE_CODE_OAUTH_TOKEN` | Development and reviewers |

Live settings are separate, in `~/.arc/` (section 11).

**Environments.** `ARC_ENV` defaults to `paper`. Paper uses `data/arc.db`, live uses `data/arc-live.db`. The first write stamps a store with its environment, and the other environment then refuses it. Check with `.venv/bin/arc store identity --db <path>`.

**Reading the live store.** Open it read-only (`file:data/arc.db?mode=ro`). For anything else, copy it with SQLite's `.backup` and pass `--db <copy>`.

**Runtime settings.** `!arc config`, `!arc set <key> <value>`, `!arc diff`, `!arc history` and `!arc revert <id>`, or `arc config …` in a shell. Owner only. A riskier change needs `!arc confirm <code>` within 10 minutes. A Slack override beats the YAML default, so check the effective value after changing a default.

## 3. Jobs

The Hermes cron `arc-routines-tick` runs `arc routines tick` every 10 minutes. Jobs are listed in `config/routines.yaml`. Slow jobs run in the background, so the tick never waits for them.

The old trading loop is off and must stay off. 28 jobs have been paused since E32.2. These 16 run:

| Job | When (ET) | Does |
|---|---|---|
| `symbols` | 05:30 | Symbol list |
| `macro_calendar` | 05:45 weekdays | Fed and CPI dates |
| `ex_dividend` | 06:15 | Dividends |
| `iv.backfill` | 07:15 | Fills missing implied volatility |
| `vol_term` | 21:45, again 08:00 | VIX and VIX3M closes |
| `monitor` | Every 10 min, 09:30-16:00 | Marks, daily loss |
| `positions.evaluate` | Every 30 min, 09:50-15:50 | Position review |
| `index.spreads` | Every 10 min, 09:30-15:50 | Logs SPY, QQQ, IWM and XSP spread quotes |
| `broker.reattach` | Every 10 min, 09:30-16:10 | Adopts orders left by a dead process |
| `broker`, `reconcile.intraday` | On events | Orders; unconfirmed orders |
| `iv.record` | 15:50, retries 16:00 and 16:10 | Records implied volatility |
| `broker.reconcile` | 16:30 | Compares Arc with the broker |
| `store.backup` | 16:40 | Copies the databases (section 13) |
| `scorecard` | Fri 16:45 | Weekly report |
| `history.topup` | 20:30 | Option history |

```
.venv/bin/arc routines list                                  # jobs and next due time
.venv/bin/arc routines validate                              # check the config
.venv/bin/arc routines history                               # recent runs
.venv/bin/arc routines run <job> --db <scratch> --no-slack   # rehearse one job
```

- **Resume one paused job:** `!arc config set routines.<job>.enabled on`.
- **Reports** go to `data/reports/`, outside git: `scorecards/<monday>.md`, `live-sim-recon.md` and `reconciliation.json`.
- **After changing the tick script:** run `hermes/routines/install.sh`, because cron runs the installed copy.
- **After an Alpaca key change:** confirm the tick uses the new key. An old installed script can keep the old one, and every call then fails with 401.

E34.15 replaces this list with 12 jobs.

## 4. Monitoring

`arc health check` runs from the LaunchAgent `com.projectarc.health-check`, outside Hermes, so it can report Hermes being down. It runs every 5 minutes. If `launchctl print gui/$(id -u)/com.projectarc.health-check` shows an interval of 1800 seconds, the old agent is still installed: run the installer below. Alerts go to `#project-arc` once when a problem opens and once when it clears.

```
.venv/bin/arc health status            # last heartbeats, open alerts
.venv/bin/arc health check --no-slack  # run the checks now
.venv/bin/arc health trace <id>        # tick, run, chain or alert id, or a Slack ts
hermes/monitoring/install.sh           # install or refresh the agent
```

| Alert | Means | First step |
|---|---|---|
| `tick_stale` | No tick for 15 minutes | `hermes gateway status`, then `hermes cron status` |
| `tick_slow` | Ticks take over 8 minutes | The alert names the slow job |
| `missed:<job>:<slot>` | A daily job never ran | `arc routines run <job>` |
| `coverage:<job>` | A frequent job ran under 80% of its slots | Look for slow ticks |
| `stuck:<run id>` | A run has not finished | Check that its process is alive |
| `gateway` | Hermes gateway or cron is down | `hermes gateway status` |
| `watcher_stale` | No watcher heartbeat for 5 minutes in market hours | `data/logs/watcher.launchd.log` |
| `feed:macro_dates:none:*` | No upcoming Fed or CPI date | Run `macro_calendar`, read its summary |
| `feed:macro_dates:dispute:*` | Sources disagree on a date | Open the official page |
| `feed:macro_dates:file:*` | Committed dates end within 90 days | Add the next year to `config/calendar/us_macro_dates.yaml` |
| `remote_tower`, `remote_hermes` | A page is down | Section 10 |
| `remote_exposed` | A port answers on the local network | Stop that service first, then investigate |

**Logs** in `data/logs/`: `arc.jsonl` (everything), `routines-tick.log`, `health-check.log`, `watcher.jsonl`, `tower.launchd.log`. Live has `arc-live.jsonl`.

**Off-machine alert (E32.5):**

- After each check the agent pings the address in `ARC_HEARTBEAT_URL`. The outside service alerts the owner's phone on a failure, **and on silence**, which is how an outage of this Mac is noticed. The service is set to period 10 min and grace 20 min (owner, 2026-12-28), so silence alerts about 30 min after the last ping. An outage test must stop the agent for at least 35 min. Pause it there before planned downtime.
- `failed` alerts reach the phone. `degraded` alerts stay in Slack.
- After a reboot nothing runs until someone logs in.

## 5. Reconcile and orders

`broker.reconcile` compares Arc's records with the broker at 16:30.

**After a mismatch halt**

1. `.venv/bin/arc reconcile --no-halt` shows `mismatches` and `notices` without a new halt.
2. List the day's broker orders with their client ids. `arc2.` is Arc's prefix, `arc3.<strategy>.v<version>.` is an order of the rules engine, and `test.` is the tests'.
3. Close stray legs by hand in the broker's dashboard, never through Arc.
4. Run step 1 again. `position_*` mismatches must be gone. Today's stray fills keep showing until midnight ET.
5. The owner clears the halt.

**A dead order process.** `broker.reattach` adopts its order on the next tick. To look first: `.venv/bin/arc reattach --dry-run`. Exit code 1 means an order is still unconfirmed.

**An unknown order** (sent, but no clear answer) is looked up by client id. It is never resent and never assumed to have failed.

**Close quotes (D218).** A close needs a quote for each held leg, at most 60 s old. A leg to buy back needs an ask; a long leg with no bid counts as zero. Wide spreads, legs more than 30 s apart and a price off the strike curve are only warnings, kept in the close's journal row.

Without a usable quote nothing is sent. The owner gets an alert on the first try and about every 30 minutes, and `exits.mandatory` starts `arc routines exit-retry`, which re-runs the exit chain every minute until the close is proposed, a full stop is set or the session ends. Look for `exit:quote_unusable` in the journal and `retry:close_quote` in the routine runs.

A close starts at the mid and steps to the full spread, up to the spread width plus one price step per leg. An opens-only halt does not stop exits. A full stop does.

**Order budget.** 200 option orders a day for each account: careful from 100, no opens from 175. `.venv/bin/arc budget status` shows the count.

**Retries.** Only market-data reads are retried. Submits and cancels never are.

## 6. Expiry and assignment

Every position must be closed by the end of the session before expiry.

| When | What Arc does today |
|---|---|
| The two sessions up to the deadline | Up to 4 close attempts a day |
| 15 minutes before the deadline's close | `NOT FLAT` alert and an opens-only halt |
| Expiry day from 15:15 ET (12:15 on early closes) | No more closes. Do-not-exercise for long legs near the price (paper only) |
| Reconcile on or after expiry | Books the result, flags assigned shares |

**If shares are assigned or exercised**

1. Read the `[Ops]` notice. It says what to buy or sell.
2. The owner trades the shares in the broker's own app. Arc never trades shares.
3. The next reconcile matches that fill.
4. The owner clears the halt.

`.venv/bin/arc reconcile --activities --days 30` lists assignments and expiries, read-only.

## 7. Data

| Input | First source | Backup |
|---|---|---|
| SPY, QQQ, IWM prices | Alpaca (SIP for history, IEX live) | Robinhood |
| VIX, VIX3M close | Cboe daily files | FRED, usually one session late |
| 30-day implied volatility | Alpaca option chain | Rebuilt from option bars the next morning |
| Fed dates | Fed calendar page | `config/calendar/us_macro_dates.yaml` |
| CPI dates | BLS CPI page, then its `.ics` | The same file |
| Option history 2020 on | ThetaData, `data/options_eod/` | Cannot be re-pulled free |
| 2010-2019 study inputs | `scripts/index_inputs_2009.py fetch`, into `data/inputs_2009_2023/` | Run it again |
| SPY option history 2008-2023, research only | `scripts/spy_history.py fetch` | None; the source may vanish, so keep `data/vendor_files/` |

- **Macro dates.** If two sources disagree within the next 45 days, the earlier date counts. If no date is known, entry rules do not fire and exit rules still do. The committed lists end 2027-11-17 (Fed) and 2027-12-10 (CPI).
- **Past Fed and CPI dates** for studies are in `config/backtest/macro_calendar_*.yaml`. Studies see the schedule as it was known on the entry day; unscheduled Fed decisions are only a record.
- **VIX timing.** Cboe publishes VIX about 21:21 ET and VIX3M about 17:31, so `vol_term` runs at 21:45. If the close is still missing at 08:00, the job fails with an alert. A VIX close older than the last session counts as stale.
- **Option history** needs the Theta Terminal on `127.0.0.1:25503`. If it is down, the job is skipped with one notice. The free tier gives closing quotes one year back and **no open interest**, so open interest ends on 2026-10-09.
- **Option quotes on the free Alpaca feed** jitter by $0.10 to $0.30 between reads. Good enough to log, not to judge a fill.
- **XSP spread log** (E38.1, [first look](RESEARCH/xsp-check.md)). Read right after each SPY sample, on the expiries SPY used, into `data/index_spreads/xsp/`. The SPY report never reads that folder and ignores other tickers. An XSP failure is a miss in its own file and does not change the job's result.
- **Licence.** Never commit vendor rows or per-trade derived prices. Totals and averages only.
- **Never delete** `data/arc.db`, `data/arc-live.db`, `data/options_eod/`, `data/backtest/ledger.jsonl`, `config/index_studies/` or a board export. E32.10 handles the archive.

```
.venv/bin/arc history coverage --provider thetadata    # what is on disk
.venv/bin/arc data spread-report                       # spread cost tables, after 10 sessions
.venv/bin/arc data spread-report --tickers XSP --dir data/index_spreads/xsp
```

## 8. Rules and watcher

Rules are in `config/rules.yaml`, and its header lists the fields and the first inputs. One evaluator, `arc.rules.evaluate.decide`, serves the backtest and live. A typo or an unknown input fails at load. A new input needs an entry in `arc/rules/inputs.py` and a line in this table:

| Input (E34.9) | Meaning |
|---|---|
| `spy_live_vs_sma200_pct` | SPY's price now against its 200-session average, with that price as today's close, %. The only input that averages a partial session |
| `vix_term_slope_live_pct` | VIX3M's last completed close against VIX now, %; positive = contango |
| `iv_live_minus_rv_pts` | 30-day implied volatility of the option chain now, minus 20-session realised, vol points |
| `adx14` | Tracked: Wilder's ADX(14) on SPY's completed daily bars |
| `mfi14` | Tracked: Money Flow Index(14) |
| `ema8_21_gap_usd` | Tracked: EMA(8) minus EMA(21), $ |
| `shelf_distance_usd` | Tracked: nearest volume shelf (60 sessions) minus the short strike, $ |
| `shelves_above_strike` | Tracked: volume shelves between the short strike and the last close |

Tracked inputs (D215) are logged and never block a trade.

| Situation | Entry rule | Exit rule |
|---|---|---|
| Conditions hold, inputs usable | Fires | Fires |
| Conditions hold, another input missing or stale | Never fires | Fires, with an alert |
| A missing input leaves the answer open | Never fires | Unknown, with an alert |

The watcher (`com.projectarc.watcher`) evaluates rules on each 1-minute bar and **only logs**. It cannot reach the broker.

```
.venv/bin/arc watch log [--day YYYY-MM-DD]   # one session's events and feed health
hermes/watcher/install.sh                    # after a change to arc/watcher, arc/rules or their config
```

- Alpaca allows **one stream per account**. Never start a second watcher on the same keys.
- A minute without a bar is normal: IEX had none in 23 of 1,170 symbol-minutes on 2026-12-28. After three in a row the rule reads as stale.

## 9. Studies

```
.venv/bin/arc research index --spec config/index_studies/<name>.yaml
.venv/bin/arc research trials                                 # versions counted, per study
.venv/bin/python scripts/index_study_reprice.py <run-dir>     # independent price check
```

- Commit the spec, the rules and the pass rule **before** the run.
- **Trial log** (D216): `docs/RESEARCH/trials.jsonl` gets one line per version before the study runs, and one line that locks its result. Commit it with the report. The correction uses its count, so leave `prior_cells` out of new specs.
  - A run is refused when the spec, `arc/` or `config/` is not committed, when the log lacks a line of `HEAD` or `origin/main`, or when the same spec gave another result before.
  - A rerun keeps the correction of its first run. It adds a result line only when a cost or rule file changed since.
  - Two branches do not see each other's versions. Merge `origin/main` before a study.
  - A script that shows a new version's outcome must log it too (`TrialLog.register`).
- **Sealed years** (D200): `--validation` reads 2010-2019 and `--holdout` 2024+. Both need `sealed_read` in the spec (years, strategy, the owner's approval), and the spec must be on `origin/main`. At most three strategies read 2010-2019, one spec each. `descriptive: true` is counted, cannot pass and takes none of the three.
- **Never pass `--holdout`.** Only E30.7 may, once, after the owner writes "holdout ok".
- **Closes** (D219): put `closes: official` in every new 2020-2023 spec. Without it a study reads the old closes, which are wrong on many days of 2018-2022.
- Results go to `data/backtest/index/`. Keep `trades.parquet` out of git, because it holds derived prices.
- Write the result in `docs/RESEARCH/<study>.md` and add one paragraph to `docs/RESEARCH.md`.

**Strategy files (E34.6, D86).** One version is one file, `config/strategies/<id>.v<n>.yaml`. `config/strategy_stages.yaml` holds the hash the owner approved, the stage and the limits. A file with another hash does not run, in the engine or in a backtest.

```
.venv/bin/arc engine strategies                                             # hash, stage, and what will not run
.venv/bin/arc research index --spec config/strategies/s1.v1.yaml            # test one (2020-2023)
.venv/bin/arc research index --spec config/strategies/s3.v1.yaml --register-only   # count it, do not run it
```

- **New version:** copy the file to `v<n+1>`, change it, and commit. Run it or register it, add its hash to the stage file at `shadow`, and commit the trial log.
- **Promotion:** the owner merges a PR that changes only the stage line. The CI check wants a result for that hash on today's cost and rule files. Live also needs the date lock and the owner's switch.
- **Retire:** remove the stage line and keep the file, because old rows name it.

What the `strategy-lane` CI job wants in the PR body:

| Change | Line |
|---|---|
| New strategy version | `Study: <name>`, registered with its hash, or `Fix: <reason>` |
| Stage raised to paper or live | `Study: <name>` with a result. `Fix:` is not enough |
| Costs or rule code (`study_paths` in `config/strategy_lane.yaml`) | `Study: <name>` run or rerun with the new file, or `Fix: <reason>` |
| Exit rules of the old system (`fix_only_paths`) | `Fix: <reason>` |
| A value in an existing version | Never passes |

## 10. Remote access

Both pages listen on the Tailscale address only. Nothing listens on the local network or the internet.

| Page | Address | LaunchAgent |
|---|---|---|
| Tower (read-only) | `http://<ts-ip>:4174` | `com.projectarc.tower` |
| Hermes dashboard (login needed) | `http://<ts-ip>:1994` | `com.projectarc.hermes-dashboard` |

`tailscale ip -4` prints the address.

```
launchctl kickstart -k gui/$(id -u)/com.projectarc.tower      # restart the Tower
launchctl print gui/$(id -u)/com.projectarc.tower             # state and last exit code
hermes/remote/install.sh                                      # install both agents
hermes/remote/set-password.sh                                 # change the dashboard login
```

| Symptom | Fix |
|---|---|
| Tower pages fail after a merge, but `/api/health` is fine | Restart the Tower. It still runs the old code |
| "The web app is not built" | `make web`, then reload |
| `/api/health` returns 503 | The store is missing or unreadable. `detail` names it |
| Dashboard returns 400 "Invalid Host header" | Use the IP address, not the machine name |
| Dashboard returns 401 | Run `set-password.sh`, then restart that agent |
| Connection refused | Check Tailscale on both devices, then the agent's log |

Restart the Tower after merging a change to `arc/tower/`, to a module it imports, or a new config key.

## 11. Robinhood live

> Robinhood: "You are ultimately responsible for the trades your AI agent places."

**Real orders are locked** until 2027-01-04 (a constant in code) **and** the owner's `live.orders_enabled` switch. By our own plan they also wait for gates G2 to G5 (`docs/PLAN.md` section 3). Until then every live order is a review that places nothing.

- Only `arc/broker/robinhood/` and the live wiring read `~/.arc/live.env` and `~/.arc/robinhood/`. The Robinhood MCP server is never added to a Hermes or Claude profile.
- The account number is pinned in `~/.arc/live.env` and shown only as its last four digits.
- **The live scheduler `arc-routines-tick-live` is paused and must stay paused.** Its freshness check would halt on paused inputs.

```
.venv/bin/arc robinhood login            # owner: browser sign-in
.venv/bin/arc robinhood status           # exit 0 only when token, pin, approvals and schema are fine
.venv/bin/arc robinhood tools            # server tools against our allow-list
ARC_ENV=live .venv/bin/arc halt-status
```

**Current caps** (`config/live.yaml`, ceilings in `arc/live_limits.py`): $500 max loss per trade, 1 contract, 2 opens a day, 4 positions, 10% daily loss, $2,000 equity floor. The owner approved 1 position, then 2 (D205). E34.8 changes it.

**Kill switches** (opens only): tool schema changed, login expired, wrong account, an order in an unknown state, equity below the floor, approval setting changed, an order Arc did not place, or another AI client on this Mac connected to Robinhood.

| Problem | Do |
|---|---|
| Login expired | Owner runs `arc robinhood login`, then clears the halt |
| Schema changed | Review the change, then `arc robinhood tools --write-lock` |
| Unknown order | Check orders **and** pending approvals in the app before clearing the halt |
| Foreign order or client | Disconnect it in the app or remove its config entry, then clear the halt |

**Approvals.** Arc waits up to 15 minutes for a tap in the Robinhood app, then declines its own request. This applies to closes too, so hold live positions only when the owner can answer the phone.

**In any doubt, the owner revokes access in the Robinhood app:** MCP account, Agent Settings, Safety Controls. Turn Trade approvals on, or disconnect the agent. Then `!halt`.

Every live Slack post starts with `🔴 LIVE`.

## 12. Tests and CI

- **Merge only when** the PR's `check` job is green, main is green, and the owner has approved in the card's thread. If main is red, the next merge is the fix.
- `check` waits for the parallel jobs `static`, `tests (1-4)`, `gate`, `slow`, `heavy (1-4)` and `audit`. Branch protection uses the name `check`, so never rename it.
- `heavy` and `audit` run only when relevant files change, and every night on main. Paths are in `scripts/ci_heavy_paths.py`.
- `strategy-lane` fails when a PR changes a strategy, an exit rule or a cost assumption without `Study: <name>` or `Fix: <reason>` in its body (section 9).
- **Doc sizes.** `tests/test_docs.py` fails when PLAN or DECISIONS passes 12 KB, or when a doc link points to a missing file.
- The cron `arc-ci-watch` posts in `#project-arc` when main goes red or a nightly run is missing.

**Tests never read the clock.** Pass `now=`, or patch `now_et`. A live test that needs real time says so with `# wall-clock: <reason>`. A nightly job, `Future clock`, runs the suite 60 days ahead. If it fails, pin the date in the test.

**Which account.** Integration tests use only the `ALPACA_TEST_*` account. Without those keys they skip, and **a skip is not a pass**. If the test and production keys match, they fail on purpose. Test orders carry the prefix `test.`.

```
set -a; source ~/.hermes/.env; set +a
ARC_LIVE_EXEC_TESTS=1 .venv/bin/pytest tests/test_integration_execution.py -rA
```

That opens and closes one real SPY **paper** spread, in market hours, one run at a time. If its cleanup fails, it names the legs to close by hand.

## 13. Backup and restore

**Two sets of databases (E34.5).** The old audit stores are `data/arc.db` and `data/arc-live.db`. The new engine uses `data/engine-paper.db` and `data/engine-live.db`.

- `arc engine init` creates the engine's file for the current `ARC_ENV` and copies every active halt from the matching audit store. Running it again only adds halts that are missing.
- `arc engine status` says whether the engine may start, and lists its halts. It writes nothing.
- The engine refuses to start while the audit store has an active halt that was never copied, or cannot be read. The fix is `arc engine init`.
- `!stop`, `!halt`, `!resume` and `arc halt-status` cover both databases. A stop links the engine's row to the audit row, so `arc engine init` does not copy it again. They never create the engine's file. On copies, name both: `--db <copy> --engine-db <copy>`.

**The engine's inputs (E34.9).** `daily_inputs` in the engine's file holds every daily value with its source, the time it describes and the time we read it.

```
.venv/bin/arc engine inputs                   # every rule input: value, source, age, or why it is unknown
.venv/bin/arc engine inputs --update          # read all daily sources first, and store what is new
.venv/bin/arc engine inputs --update --live   # also read SPY, VIX and the 30-day volatility now
```

- `UNKNOWN` comes with a reason: missing, stale, future (dated after now) or conflict (two sources disagree). Unknown stops an entry, never an exit.
- A conflict is more than 0.1% between two closes, 0.1 points between two VIX closes, or 3 volatility points. Check both sources; nothing is averaged.
- VIX3M has no free live source. `vix_term_slope_pct` uses two closes, `vix_term_slope_live_pct` uses VIX now and the last VIX3M close.
- `Robinhood data tools input schema changed`: run `arc robinhood tools`, read the difference, then re-pin with `--write-data-lock`. Only this read stops, not the live venue.
- Nothing schedules `--update` yet. The engine service does (E34.10).

**Frozen old system:** git tag `pre-rebuild-2026-12`, with database and board backups in `~/arc-archive/pre-rebuild-2026-12/` (E32.1).

**Nightly (E32.5):** `store.backup` copies the databases at 16:40 ET to `~/arc-archive/nightly/<date>/`, checks each copy, and keeps 7 daily and 4 weekly sets. The engine's files are included from the first night they exist; after that a missing one fails the backup. `arc store backup` makes one now and `arc store backup --list` shows them. The copies are on the same disk, so they do not cover a lost disk.

**Restore**

1. The owner stops everything that writes the store: the tick cron and the watcher.
2. Copy the backup over `data/arc.db`, and delete `data/arc.db-wal` and `data/arc.db-shm`.
3. `.venv/bin/arc store identity --db data/arc.db`, then `.venv/bin/arc halt-status`. **Check that the active halts are still there.**
4. Start the jobs again.
