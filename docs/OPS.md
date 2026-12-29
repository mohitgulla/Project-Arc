# Project Arc — Operations Guide

**Status:** v0.2 · 2026-09-27 · maintained by: Hermes workers (E8 cards)

---

## 1. LLM Provider Configuration

### 1.1 Primary provider

| Setting | Value |
|---------|-------|
| Provider | Anthropic (subscription) |
| Default model | `anthropic/claude-opus-5.5` |
| Auth | `CLAUDE_CODE_OAUTH_TOKEN` in `~/.hermes/.env` |
| Hermes config | `model.default: anthropic/claude-opus-5.5`, `model.provider: auto` |

Decision D8 (PLAN.md §0): Anthropic Subscription (Claude Opus 5.5) for all
implementation/execution tasks. Both persona tiers (§2) also run on the
subscription.

### 1.2 Fallback provider

TODO: Fallback provider: not configured; wire in later — D8.

---

## 2. Per-Persona Model Tiers

PLAN.md §2.4 / D8 define two model tiers, both on the Anthropic subscription:

| Tier | Personas | Model |
|------|----------|-------|
| **frontier** | Director, Quant, Risk | `anthropic/claude-opus-5.5` |
| **cheap** | Scalp | `anthropic/claude-opus-5` |

D56 (E13.2): the Broker (order ladders, post-market reconcile) and Ops (weekly scorecard)
are deterministic jobs, not LLM personas, so they have no tier.

### 2.1 Where it is configured (one place)

`config/llm_routing.yaml` is the only place a persona's or a tier's model is
set:

```yaml
tiers:
  frontier: {model: anthropic/claude-opus-5.5}
  cheap:    {model: anthropic/claude-opus-5}
personas:
  director: frontier
  quant:    frontier
  risk:     frontier
  sweep:    cheap
```

- Change a whole tier: edit its `model`.
- Move one persona: change its tier name under `personas`.
- Model ids are `<provider>/<model>`; the prefix becomes `hermes -z --provider`.
- Use a different file (e.g. for an experiment) with `ARC_LLM_ROUTING_FILE`.

The file is validated by `arc.llm_routing` (pydantic, `extra="forbid"`):
every §2.4 persona must be listed, every tier it names must exist, and every
model must be provider-qualified. `tests/test_llm_routing.py` checks that each
persona resolves to the model above and that the persona SKILL.md
`**Model tier:**` lines agree with the config.

### 2.2 How call sites use it

Personas run as Hermes one-shots (`hermes -z -m <model> --provider <provider>
--ignore-rules -t todo`) via `arc.ingest.llm.HermesSweepLLM`. No call site
names a model:

- Sweep (`arc ingest` / `run_sweep`): `HermesSweepLLM.from_settings(settings)`
  → persona `sweep`.
- Director / Quant / Risk (`arc propose`, `PipelineEnv.live`):
  `HermesSweepLLM.from_settings(settings, persona, timeout_seconds=...)`, one
  backend per persona.

The model that actually answered is read back from the Hermes usage file and
stored with each persona reply for audit.

### 2.3 Cost estimation (per pipeline run)

| Persona | Calls/run | Tokens/call (est.) | Tier |
|---------|-----------|-------------------|------|
| Sweep | 1-5 | ~2K in / ~1K out | cheap |
| Director | 1 | ~4K in / ~2K out | frontier |
| Quant | 1-3 | ~4K in / ~3K out | frontier |
| Risk | 1 | ~3K in / ~2K out | frontier |

All calls draw on the subscription quota; the cheap tier keeps high-volume
personas off the frontier model.

---

## 3. Environment and Secrets

### 3.1 Required secrets (`~/.hermes/.env`)

| Variable | Purpose | Set? |
|----------|---------|------|
| `CLAUDE_CODE_OAUTH_TOKEN` | Anthropic subscription auth | Yes |
| `SLACK_BOT_TOKEN` | Hermes Slack bot | Yes |
| `SLACK_APP_TOKEN` | Slack Socket Mode | Yes |
| `ALPACA_API_KEY` | Alpaca paper trading (production paper account) | Yes |
| `ALPACA_SECRET_KEY` | Alpaca paper trading (production paper account) | Yes |
| `ALPACA_BASE_URL` | Alpaca API endpoint | Yes |
| `ALPACA_TEST_API_KEY` | Dedicated test paper account, integration tests only (§5.12, E6.2c) | Owner |
| `ALPACA_TEST_SECRET_KEY` | Dedicated test paper account, integration tests only (§5.12, E6.2c) | Owner |

### 3.2 Environment switch

`ARC_ENV` defaults to `paper`. The `live` credential file does not exist.
Never set `ARC_ENV=live` in Phase 1.

**Per-env stores (E11.3, D70).** Paper and live never share an audit store. The
first read-write open stamps the store's env (`store_identity`, append-only); a
process of the other env refuses it (`StoreEnvMismatchError`) before any broker or
LLM call, and the Tower returns 503 `store_env_mismatch`. Default path: paper
`data/arc.db`, live `data/arc-live.db`; `ARC_DB_PATH` / `--db` override both (the
stamp still guards a wrong override). Check a store with `arc store identity [--db P]`
(read-only; exit 1 on a mismatch). In live the E7.5a scorecard gate is unconditional
and counts live closes only (`auto_approve.live_min_closed_trades`, default 30);
until it is met live opens are capped at `live.max_contracts_until_gate` (default 1,
sizing + gate rule `live_size_cap`) and `auto_approve.live` is not effective. The
sticky `live.gate_met` is turned on only by `arc:live-gate` (D26 change log, one
day-thread notice); the owner may turn it off, never on. `arc approve auto status`
prints a `live gate:` line (`n/a (paper)` in paper).

**Store reset (E19.1, D80).** `arc store reset [--db P] [--out DIR]` is a dry run by
default: per-table kept/dropped rows, the config carry-over list and four prechecks
(scope-`all` halt, no lock held under `data/locks/`, no experiment `running`, store at
head migration); exit 1 when one fails. `--apply --actor <owner id>
[--account-last4 NNNN --starting-equity 25000]` then:
1. archives the store and every `data/arc-exp-*.db` with SQLite's online backup into
   `data/archive/<YYYYMMDD-HHMM>-pre-d80/` (chmod 0444, `MANIFEST.json` with row counts,
   sha256 and git sha);
2. builds `data/arc.db.new` at head migration (fresh `store_identity`) and copies the
   keep list in `config/store_reset.yaml` from the archive (market/reference tables,
   context kinds, `routine_state` prefixes such as `cursor:*`; edit the YAML to keep
   more, no code change);
3. re-asserts the halt (the new `halts` table is empty), re-applies every override
   whose latest `config_changes` row is `applied` through the control service (actor =
   owner, reason `D80 carry-over from <archive>`), checks that the effective settings and
   routines diff against the archive is empty, and writes `routine_state` `store:epoch`;
4. swaps the new file in with `os.replace` and removes the archived arm stores.
Any failure before the swap deletes `arc.db.new` and leaves the live store as it was.
Trading stays halted afterwards: resume only after the cutover checks (E19.3).

**D80 cutover log (E19.3).**
- 2026-10-10 16:34 PT: the owner cleared the experiment registry (XP-10; XP-3 was cleared
  2026-10-06) as a prep step for the D80 fresh start. This was not a defect (Sentinel S-36,
  owner decision 2026-10-11). The rows were deleted in place with the append-only triggers
  bypassed. Pre-deletion copies are in
  `data/archive/20261011-1315-pre-d80/xp-registry-pre-clear-20261010/` (XP-10 plus its arm
  store `arc-exp-XP-10.db`) and `.../xp-registry-pre-clear-20261006/` (XP-3). Their
  `verdict: stopped` files and registered specs were removed from the repo by the D111
  registry reset (2026-10-13); `git log -- config/experiments/live/` still has them.
- 2026-10-11 13:15 ET: `arc store reset --apply` swapped in the fresh store. Production is
  …63Y6 with $25,000 (`store:epoch`), the archive is `data/archive/20261011-1315-pre-d80/`,
  carry-over was 0 overrides, and the Analyst state is archived under
  `analyst/archive/pre-d80-20261011-1015/`. The pre-reset scorecards are in
  `docs/RESEARCH/weekly/archive/pre-d80/`. History on the new store starts here.

### 3.3 Broker venues (E13.11, D56)

Every trading entry point builds its broker through `arc/broker/registry.py`
(`resolve_broker(settings)`, or `trading_broker(conn)` for a store, which passes an
experiment arm's `keys_env`). The registry key is
`(ARC_BROKER_VENUE, ARC_ENV, ARC_BROKER_TRANSPORT)`:

| Venue / env / transport | Adapter | Status |
|---|---|---|
| `alpaca/paper/rest` (default) | `AlpacaPaperBroker` | the only one that constructs |
| `alpaca/live/rest` | `AlpacaLiveStub` | fail-closed stub |
| `alpaca/*/mcp` | `McpStub` | fail-closed stub (Alpaca MCP stays read-only in persona sessions) |
| `robinhood/live/rest`, `robinhood/live/mcp` | `RobinhoodStub` | fail-closed stub, interface only |
| anything else (e.g. `robinhood/paper/*`) | none | refused, not registered |

- A stub reads nothing (no env var, file or network). Building one logs
  `broker.stub_constructed` (WARNING) and raises `BrokerNotAvailable`
  ("`<venue>/<env>/<transport> not enabled (D1/D56); paper only`") before any
  credential read; `arc reconcile` / `arc execute` print it as `status: refused`
  and exit 2.
- `ARC_BROKER_VENUE` (`alpaca` | `robinhood`) and `ARC_BROKER_TRANSPORT`
  (`rest` | `mcp`) are NEVER_TUNABLE: process topology, changed only by env var + PR.
- `ARC_ENV=live` still requires `~/.arc/live.env` to exist; besides that check only
  `arc/broker/robinhood/` reads it (the `ARC_ROBINHOOD_ACCOUNT` pin, D142), and
  `alpaca/live` is a stub.
- **Robinhood (D1 → D142):** the E29 chain builds the adapter. E29.1 added the
  read-only MCP client (`arc robinhood login|status|tools`, see the E29 sections at
  the end of this file). E29.4 maps `robinhood/live/mcp` to the real
  `RobinhoodBroker` (`ARC_ENV=live` + the live store only); `robinhood/live/rest`
  stays a stub (there is no REST venue). Real orders are locked until
  `LIVE_ORDERS_NOT_BEFORE = 2027-01-04` and the owner's `live.orders_enabled`; until
  then every order is a shadow review (E29.4 section at the end of this file).
  D1's constraints (re-checked in D142): no paper mode; OAuth is now DCR + PKCE, not
  localhost-only; E29.2 verified atomic multi-leg reviews, so `supports_mleg` is True
  (a venue refusal raises `MultiLegUnavailable`; never legged in).
  `arc.execution.submit()` refuses any proposal with more than one leg on an
  adapter with `supports_mleg = False` (`RefusalCode.VENUE_SINGLE_LEG_ONLY`), so a
  future Robinhood adapter can never receive a spread. The arc-gate hook blocks
  every tool on a `*robinhood*` MCP server plus `cancel_option_order` /
  `exercise_option` on any server.

---

## 4. Hermes Configuration Summary

### 4.1 Active config (`~/.hermes/config.yaml`)

| Section | Key | Value |
|---------|-----|-------|
| `model.default` | Primary model | `anthropic/claude-opus-5.5` |
| `model.provider` | Provider resolution | `auto` (resolves to Anthropic) |
| `kanban.review_dispatch` | Auto-dispatch reviewers | `true` |
| `delegation.max_iterations` | Subagent turn cap | `250` |

### 4.2 Profiles

Phase 1 uses a single `default` profile. A dedicated `arc-worker` profile is
deferred (PLAN.md §2.6). Per-persona routing is done by Arc itself
(`config/llm_routing.yaml`), not by separate Hermes profiles.

---

## 5. Monitoring (E8.2)

Config: the `monitoring:` section of `config/routines.yaml` (validated by
`arc routines validate`). Code: `arc/monitoring/`. Tables: `heartbeats`
(append-only) and `ops_alerts` (migration 010).

### 5.1 What runs

| Piece | Runs as | Does |
|---|---|---|
| `arc routines tick` | Hermes cron `arc-routines-tick`, `*/10 * * * *` on the clock (D52; `hermes/routines/install.sh`) | Records one `tick` heartbeat per live tick with its `tick_id`, outcome counts and run ids. A crash still records a `failed` heartbeat. |
| `arc health check` | launchd agent `com.projectarc.health-check`, every 5m (E32.5; `hermes/monitoring/install.sh`) | Runs the checks below, records a `health` heartbeat, and opens/resolves ops alerts. Exit 1 while anything is `failed`, 0 when only `degraded`. The wrapper then pings the off-machine alert (§ E32.5). |

The health check runs under launchd rather than as a Hermes cron. The gateway
hosts the cron ticker, so a check running inside it could not report the
gateway (or the ticker) being down.

Install or refresh it with `hermes/monitoring/install.sh [REPO_DIR]`. Preview
the plist with `--print`, and remove it with `--uninstall`.

### 5.2 Checks

| Check | Fails when | Alert key |
|---|---|---|
| tick | There is no `tick` heartbeat for `tick_stale_after` (15m), or none ever. | `tick_stale` |
| tick_slow (E8.2a) | In the last `coverage_window` (60m), at least `tick_slow_count` (2) ticks took longer than `tick_slow_after` (8m since D61, was 4m; from E5.10's `tick_duration_ms`), or the p90 gap between ticks is above 1.5 × `tick.interval` (7m30s). The message names the slowest job. | `tick_slow` |
| routine_windows | Only for **slow-cadence** jobs (slots at least `per_slot_min_interval`, 60m, apart: Sweep overnight, broker.reconcile, earnings, the daily sources). A scheduled slot's catch-up window (+`miss_grace` 10m) closed and the slot never ran or was recorded as missed. Slots are only judged after the first tick heartbeat, looking back `miss_lookback` (1d). | `missed:<job>:<slot>` |
| slot_coverage (E8.2a) | For **fast** jobs (the 10-min loop, monitor, the 30-min Sweep, rss/edgar): the job ran fewer than `coverage_min` (80 %) of its slots judged in the last `coverage_window` (60m). Slots are judged the same way as routine_windows (collapse aware), and halted slots count in neither number. One alert per job, which names the likely cause from the tick heartbeats (slow ticks with the top job, or tick gaps). | `coverage:<job>` |
| earnings_coverage (E4.1d) | The `earnings` source job is enabled, the effective universe has at least one non-ETF ticker, and no earnings-calendar doc was stored in the last `earnings_stale_after` (7d). The message names the last earnings run's status and error (e.g. `skipped: no_api_key`, `failed: HTTPError …`). Without the dates `next_earnings` is empty and short premium on stocks fails closed. Never folded into a tick incident. | `coverage:earnings` |
| stuck_runs | A `routine_runs` row is still `running` after `stuck_after` (70m), or after its job's `stuck_after_jobs` override (`monitor: 10m`, E5.3a). | `stuck:<run_id>` |
| gateway | `hermes gateway status` or `hermes cron status` shows a `✗`, exits non-zero, or times out. `⚠` warnings count as degraded: they are recorded but not alerted unless `gateway.alert_on_degraded: true`. | `gateway` |
| remote_access (E8.6, on since 2026-10-03) | `GET <ts-ip>:1994/api/status` doesn't answer, or answers without `auth_required: true` and `basic` in `auth_providers`; `GET <ts-ip>:4174/api/health` isn't 200 with `status: ok`; or either port accepts a connection on a LAN address. See §5.7. | `remote_hermes`, `remote_tower`, `remote_exposed` |

Some skips are deliberate and are never counted as misses: halted personas and
jobs with no handler yet. Job failures are already alerted in the #arc-investor
day thread, and those alerts now end with the run id.

### 5.3 Alerts

Alerts are posted to `#project-arc` (`monitoring.alert_channel`) as one message
per check run:

- A condition alert (tick, slow ticks, slot coverage, stuck run, gateway) is
  posted once when it opens.
- While the condition persists, it is not posted again.
- When the check passes again, a `resolved` line is posted. It describes the
  current state (e.g. "routines tick heartbeat is fresh again (last tick 2 min
  ago, tick-…)"), not the text the alert opened with.
- A missed routine window of a slow-cadence job is posted exactly once. Several
  missed slots of the same job in one post collapse into one line per job.
- A fast job never gets one alert per slot (E8.2a). A degraded 10-min loop shows
  up as one `coverage:director` alert, e.g. "director ran 7/12 slots in the last
  60 min (58%) · likely cause: slow ticks (max 8m03s, sweep 5m40s)". It
  resolves with the recovered ratio: "director slot coverage recovered: ran
  12/12 slots in the last 60 min (100%)".
- Outages don't flood the channel. While a `tick_stale`, `gateway` or `tick_slow` incident is
  open, or opens in the same run, any missed slot whose window closed during
  it (from the last good tick onward) is recorded with
  `correlation.folded_into = <incident alert id>` and is not posted on its own.
  The incident's resolve line summarises them, e.g. "during it 23 routine
  slot(s) missed: rss ×18, edgar ×4, director ×1". A slot judged after the
  incident resolved goes out as one thread reply under the incident post. A
  full outage therefore produces two root posts: one when it opens and one
  when it resolves.
- Coverage alerts fold the same way. A `coverage:<job>` that opens while one of
  those incidents is open is recorded but not posted, and its own resolve is
  silent. The incident's resolve line lists it ("low slot coverage: director,
  monitor"). If the incident clears but the job still misses slots, the
  coverage alert is posted then, on its own.
- Per-slot detail for the fast jobs is in the tower's Ops page and in one
  line in the Broker's 16:30 reconcile card (`Ops` section): `Slots: director
  71/75, monitor 77/78, sweep 15/15 · missed 6 (list in tower Ops)`.
- Every threshold above lives under `monitoring:` in `config/routines.yaml` and
  can be changed from Slack (`!arc config set monitoring.coverage_min 70%`, §5.8).
  Setting `monitoring.per_slot_min_interval` to 5 gives back the old
  one-alert-per-slot behaviour for every job. `arc health trace <alert id>`
  works for both `missed:` and `coverage:` alerts.

Each post carries the alert id and the correlation ids. If Slack is
unreachable, the alert is still recorded in the DB with `posted_ts` NULL.

### 5.4 Logs and rotation

| File | Written by | Rotation |
|---|---|---|
| `data/logs/arc.jsonl` | Structured JSON lines from `routines tick` / `routines run` / `health check` (info and above) | 5 MB x 5 (`monitoring.log`) |
| `data/logs/routines-tick.log` | Report and stderr from the cron wrapper, per tick | 5 MB x 3 |
| `data/logs/health-check.log` | Report from the launchd wrapper, per check | 5 MB x 3 |
| `data/logs/health-check.launchd.log` | launchd stdout/stderr (normally empty) | none needed |

### 5.5 Run-id correlation (PLAN §6.12)

A single set of ids follows the work from the Hermes cron, through the
dispatcher, to Slack:

- The cron wrapper mints `ARC_TICK_ID` and sets `ARC_CRON_JOB`.
- `HERMES_KANBAN_TASK` / `HERMES_SESSION_ID` are picked up when they are present.
- The dispatcher binds `run_id`, `chain_run_id`, `job` and `step_index` for each run.

All of these ids are bound to every JSON log line and stored on the heartbeat.
Failure alerts end with the `run_id`, ops alerts show `tick_id`/`check_id`, and
a crashed tick's cron alert prints `arc health trace <tick_id>`.

```
arc health status                 # last tick/health heartbeat, open alerts
arc health check --no-slack       # run the checks now, alerts to the log only
arc health trace <id>             # tick_id | run_id | chain_run_id | alert id | Slack ts
```

`trace` lists the matching heartbeats, the routine runs (including every run of
a traced tick), the alerts, and the JSON log lines, current and rotated files
alike.

### 5.6 Control tower (E8.3 → v2 E8.7, D35)

A read-only web app over the audit store: a FastAPI JSON API plus a React SPA
(design spec: `docs/TOWER_DESIGN.md`), served by uvicorn on the host's Tailscale
address, port 4174. It replaced the E8.3 dashboard at the E8.7e cutover (D35).
Code: `arc/tower/` (`api.py`, `routes/`, `data*.py`), `web/` (SPA source).

**Build and serve.** The SPA is built once per deploy; Node is a build-time tool only,
not needed at runtime (uvicorn serves the built files from `arc/tower/static/`, which is
gitignored). CI's `web` job builds the same files and uploads them as the `tower-static`
artifact.

```
make web                               # build the SPA into arc/tower/static/ (needs Node >= 22.12)
arc tower serve                        # http://<tailscale-ip>:4174, uvicorn
arc tower serve --local --port 4180    # 127.0.0.1 only, this machine
arc tower serve --refresh 30           # client poll interval: 30 | 60 (default) | 120 s
arc tower serve --print-command        # show the uvicorn argv, don't start
arc tower snapshot [--json]            # the /api/snapshot payload as text/JSON, no server
curl http://<addr>:4174/api/health     # {status: "ok", db, as_of}
```

**Deploy (this Mac):** `git pull && uv sync --locked && make web &&
hermes/remote/install.sh` (§5.7). `install.sh` refuses to install the tower agent until
`arc/tower/static/index.html` exists ("run `make web` first"). After a later `make web`
the running agent serves the new files on the next page load; no restart is needed.
After a Python change, `launchctl kickstart -k gui/$(id -u)/com.projectarc.tower`.

**Pages** (bottom tab bar on mobile, sidebar on desktop):

| Page | Route | API |
|---|---|---|
| Overview (E8.7a) | `/` | `/api/overview?range=1D\|1W\|1M\|3M\|YTD\|ALL`, `/api/snapshot` |
| Trades (E8.7b) | `/trades`, `/trades/<proposal_hash>` | `/api/trades`, `/api/trades/filters`, `/api/trades/{hash}`, `/api/search?q=` |
| Positions (E8.7a; exit path E13.14) | `/positions` | `/api/positions?status=open\|closed\|all` |
| Performance (E8.7c; idea funnel E13.14) | `/performance` | `/api/performance`, `/api/performance/breakdown?by=…`, `/api/performance/funnel?range=1D\|1W\|1M\|3M` (or `from`/`to`) |
| Ops & pipeline (E8.7d) | `/ops`, `/ops/runs/<run_id>`, `/ops/context/<entry_id>` | `/api/ops/{session,health,alerts,halts,runs,runs/{id},budget,context,context/{id},sources,llm,config}` |

Plus `/settings` (theme, density, refresh; client-side only) and `/kitchen-sink` (every
design-system component in both themes). Shell data for every page: `/api/health`,
`/api/meta` (version, git sha, `ARC_ENV`, account profile, `config_version`,
`monitor`/`broker.reconcile`/`tick` cadences with stale thresholds, gate caps, and (E13.14,
D56) the persona catalogue `personas` (key, label, emoji, llm, group, from
`config/routines.yaml` + `arc/slack/personas.py`) and the `categories` list (the six D56
categories, D58 `retail_buzz`, then Reference data). The SPA takes every persona and category label from there. `/api/docs` is the
OpenAPI browser. Every response carries `as_of` (ET); errors are `{error, detail, as_of}`
(e.g. 503 `db_unavailable`, 503 `config_unavailable`).

**Arm-scoped reads (E15.6, D69).** Every `/api/*` GET takes `?arm=<experiment id>:<arm>`
(e.g. `?arm=XP-12:t1`; ids from `/api/meta` `arms`: `{id, experiment_id, arm, label
"XP-12 · T1", status, store_age_s, viewable}`, running first). It reads that arm's store
(`mode=ro`, the path control recorded at t0 in `routine_state experiment_arm:*`) with the
same loaders. Equity, positions, trades, performance, halts, runs, budget and context are
then the arm's own data: its virtual account and attributed fills (E15.2), never the
shared broker account. Pages fed by control-only data serve control's response with
`shared_from_control: true`: the session timeline, health strip, alerts, sources, LLM
spend, config, the idea funnel and experiments, plus the universe unless the arm runs
the Scout/Trending itself. Every response carries `scope: {arm_id}` (`null` means Arc
Investor). No param, or `arm=control`, gives today's response. An unknown, stopped or
store-less arm returns 404 `unknown_arm`, listing the valid arms.

**Environment switch (E29.5a, D142).** Every `/api/*` GET also takes `?env=paper|live`
(default: the store the Tower was started on, paper). `live` reads `arc-live.db` next to
the served store (override: `ARC_TOWER_LIVE_DB`), `mode=ro`, with live settings; it is looked
up per request, so a live store created later needs no restart. No live store, or live
settings that do not load: 404 `env_unavailable`. A file there that is not stamped `live`:
503 `store_env_mismatch`. `/api/meta` lists both in `envs: [{env, available, detail}]` and, in
live, `account` (`••••1234`, last 4 only). `?arm=` is resolved in the chosen environment's
store. In the UI the header's Paper / LIVE switch sets `?env=live` on the URL; a red banner
shows on every page with **Back to Paper**, and a fresh load is always paper.

**Arm switcher (E15.7, D69/D92).** The Tower shows one account at a time. On Overview the
status strip's account slot (`Paper Trade · Arc Investor`) is the switcher; every other page
has an account pill in the header. The switcher, its production row and the Back button
say "Arc Investor" (owner exception, E25.6); every other surface says "Production"
(D108). The menu lists Arc Investor plus each running arm from
`/api/meta` `arms` (`XP-12 · T1`, …). Choosing an arm puts `?arm=XP-12:t1` on the URL (copy
it to share the view) and on every API call; in-app links keep it. While an arm is under view,
a banner on every page reads
`Viewing XP-12 · T1` with
**Back to Arc Investor**. Nothing is remembered: any load without `?arm` is
Production. A stopped or unknown arm in the URL shows a red banner with the same way back.

**D56 views (E13.14).**
- *Positions:* each open row shows the latest
  Research exit watch (`hold | review` + thesis status), Quant exit case (recommendation +
  remaining EV) and Risk verdict, plus a pending mandatory signal (stop / DTE exit / expiry)
  from the latest `position_review`. The **Exit path** strip above the table shows mandatory
  pending · cases today · closes proposed · holds (always `Research` since E13.15). Close
  trades show Risk's `exit_review` on the
  Why tab.
- *Idea funnel:* docs fresh → read → stories → candidates → pool → shortlist → structures →
  proposals → approved → filled, split by feed (Scalp / Scout), with the top candidate
  sources and the Scout's discovery fill per day. The same report runs from the CLI:
  `arc funnel report --since 2026-09-29 --until 2026-10-05 [--json] [--db …]`.
- *Universe:* tail cuts (names past the active cap, with tier + rank) and today's
  discovery fill.

**Bind rules (D29).** The address is `tailscale ip -4` (CLI on PATH or the macOS
app bundle), otherwise the first `100.64.0.0/10` address on any interface.
`--address` accepts only a Tailscale or loopback IP. With no Tailscale address,
`serve` exits 2 rather than fall back to `0.0.0.0` or the LAN. It also exits 2 when the
DB is missing.

**Read-only.** Each request opens the DB `mode=ro` + `PRAGMA query_only`, and a missing
DB is an error, never created. The app has no POST/PUT/DELETE route (a test checks the
OpenAPI spec; a `POST` gets 405), and the import-linter contract `arc.tower is read-only`
forbids the broker, market data, personas, LLM routing, Alpaca and Slack. Approve, halt,
resume and config stay in Slack. D26 config overrides are read from the store on every
request, so a Slack `!arc config` change shows without a restart.

**No auth, no CORS.** The tailnet-only bind is the boundary. Don't bind it anywhere else.
**Offline:** Inter is bundled (`@fontsource/inter`); the page fetches nothing outside the tower.

**Freshness rule (D35).** No number is shown without its age: every response carries
`as_of`, and each section carries the timestamp of the row it came from. The SPA polls
every 60 s (30/60/120 in Settings), paused while the tab is hidden. There is no faster
feed: the data moves only when a routine writes, and the tick floor is 5 minutes.

**Stale thresholds** come from the effective routines config (`routines.yaml` plus
`!arc set` overrides, via `/api/meta`), never constants, so a cadence change moves them
with no code change:

| Data | Stale after |
|---|---|
| Monitor marks (Greeks, intraday equity, broker legs) | 3 × `personas.monitor.every` (30 min at 10m); `greeks.stale_after_s` in the snapshot |
| `broker.reconcile` and other cadenced jobs in `/api/meta` | 3 × the job's cadence |
| Tick | 3 × the tick interval (30 min at 10m); the Ops health strip uses `monitoring.tick_stale_after` |
| Health check heartbeat | 3 × the LaunchAgent's 5 min (E32.5) |

Outside the session the pages show the last in-session monitor run, marked stale.

**Where the numbers come from:**

| Section | Source |
|---|---|
| Status strip | active `halts`, latest `tick`/`health` heartbeats, open `ops_alerts` |
| P&L / equity | latest `monitor` heartbeat (intraday equity, day P&L); `pnl_snapshots` (reconciled realized/unrealized, Day/MTD/YTD via `arc.reconcile.performance`) |
| Greeks | latest `monitor` heartbeat: net dollar delta (Σ Δ × spot, D57; debit verticals and long calls/puts count sign(Δ) × max loss, D116/E3.8, with the plain Σ Δ × spot in the ⓘ) against the gate's `portfolio_dollar_delta_cap_pct` × equity (1.00), beta-weighted net dollar delta (the same terms × max(β, 1), D62) against `portfolio_beta_delta_cap_pct` × equity (2.00) with the per-underlying β in its ⓘ, ν against `portfolio_vega_cap_pct` × equity, plus Γ Θ and max loss per underlying against the active D116 tier (`max_alloc_pct` 15% while deployed max loss — open + in-flight opens — is below `alloc_tier_threshold_pct` 60% of equity, else `max_alloc_pct_reduced` 10%), with a "Deployed N% of equity · Base/Reduced Tier" line; every row has an ⓘ |
| Positions | `open_structures` + broker legs from the `monitor` heartbeat; "held at broker" from the last `positions_snapshots` |
| Proposals / Trades | `proposals` + latest `gate_decisions` + `approval_requests` + `executions` |
| Halts | `halts`, active first |
| Gate violations | failed `gate_decisions`, split by rule code |
| Ops | `routine_runs`, `run_manifests`, `heartbeats`, `ops_alerts`, `context_entries`, the D32 local order count, D26 control tables |

The intraday `monitor` routine runs every 10 minutes in session (D35/D52, was 5; `personas.monitor`
in `config/routines.yaml`) and writes one `heartbeats` row per run (`component = monitor`):
Greeks, `equity`, `last_equity`, `cash`, `buying_power`, `options_buying_power`,
`non_marginable_bp`, `broker_requests` (the run's request estimate), and the broker legs
with `current_price`, `lastday_price` and `change_today` when Alpaca reports them. The
tower reads only this row, so marks are at most ~11 minutes old in session.

Broker load: each run makes 2 + 4 × (open underlyings) Alpaca requests (account, positions,
then quote, chain snapshot, contracts page and volume snapshot per underlying): 34 at the
default 8 open positions, one run per 10 minutes, far below Alpaca Basic's 200 requests/min.

Quick check of the fields on a DB:

```
sqlite3 data/arc.db "select at, json_extract(detail,'$.equity'), json_extract(detail,'$.buying_power') from heartbeats where component='monitor' order by at desc limit 3"
```

**Dev:** `make web-check` (eslint, tsc, vitest), `make web-api` after changing a route or
response model (regenerates `web/openapi.json` and the typed client; a pytest fails if they
drift), `make web-e2e` (Playwright screenshots at 390×844, 768×1024 and 1440×900 in both
themes, against a scratch DB; set `PLAYWRIGHT_BROWSERS_PATH` to a dir with Chromium, e.g.
`~/.hermes/tools`). `.venv/bin/python scripts/tower_fixture_db.py <new.db> [--now ISO]
[--history] [--ops]` builds a populated fixture store anchored at *now* (3 open + 1 closed
structure, 10 reconciled days, 30 monitor marks, proposals in every status, a halt, alerts;
`--history` adds ~40 closed trades over 3+ months, `--ops` the Ops page's runs and
manifests); it refuses to overwrite an existing file. Serve it with
`arc tower serve --local --db <new.db>` to look at a full tower by hand.

**Page notes:**

- **Overview (E8.7a):** `GET /api/overview?range=1D|1W|1M|3M|YTD|ALL` (status strip,
  equity + range series, day P&L, positions, Greeks vs caps, 24 h proposals, movers,
  last 20 activity lines) and `GET /api/positions?status=open|closed|all`. `1D`
  plots today's monitor marks; other ranges plot reconciled daily closes.
- **Trades (E8.7b):** `/trades` lists every proposal (opens and closes). Filters,
  sort and paging all live in the URL, so a filtered view can be shared, e.g.
  `/trades?stage=gate_fail&date=7d&sort=net_ev`. The summary strip is computed over the
  whole filter, not just the current page. `/trades/<proposal_hash>` is the drill-down:
  header, payoff, quant, decision trail + persona calls, gate, approval, execution + order
  events + fills, position & exits (close-to-reallocate links), outcome & review, market
  context + regime snapshot + Sweep candidate, and the run manifest. The API routes are
  `GET /api/trades?<filters>&page&size&sort&dir`, `/api/trades/filters`,
  `/api/trades/{hash}` and `GET /api/search?q=` (ticker, hash prefix, run id, chain id,
  structure id; it backs the header search). Migration 017 adds only the indexes the
  list query needs (<220 ms with filters on a 100k-proposal store). The gate token is
  never served; only its version is.
- **Performance (E8.7c, E8.8c):** `/performance?range=1D|1W|1M|3M|YTD|ALL` (default 3M,
  URL-synced; `by=` picks the breakdown tab, `shadow=true` the D19 overlay). The range maps to
  the API preset 1D→`1d`, 1W→`7d`, 1M→`30d`, 3M→`90d`, YTD→`ytd`, ALL→`all`; the page sends
  only `preset` (no period comparison, paper test legs always left out). API:
  `GET /api/performance?preset=1d|7d|week|mtd|qtd|ytd|30d|90d|all|custom&from&to&compare=prev|yoy|none&include_tests=true`
  (every card; `compare` defaults to `none` and is kept for back-compat only, TODO: drop it in
  a cleanup PR) and
  `GET /api/performance/breakdown?by=ticker|structure|exit_reason|reason_code|profile|regime`.
  Responses are cached in memory for 60 s per (query, DB file mtime/size), so a poll
  doesn't re-scan the journal and any write to the store misses the cache. Every number comes
  from the weekly scorecard's functions (`arc.journal.scorecard.closed_positions`,
  `execution_costs`, `funnel`, `model_vs_realised`, `calibration_points` +
  `arc.journal.attribution.calibration`), trade stats from `arc.journal.tradestats`, and
  equity stats from `arc.reconcile.performance` (`daily_equity`, `drawdown`, `sharpe`, `sortino`,
  `period_return`). The tower and the Friday scorecard agree by construction. **Paper
  test legs:** a trade whose open or close has an `arc-<hex>` client id (the broker
  smoke test, not an `arc2.` ladder attempt) is left out of every trade card, and its
  realised P&L is taken out of the equity-based Net P&L (the API's `include_tests=true` puts
  them back; the page no longer offers it). `scripts/tower_fixture_db.py <new.db> --history` adds ~40 closed trades over
  3+ months (shadows, reviews, fees, a smoke-test trade) for the page's tests and e2e.
  Definitions (the page shows a one-line summary of each and the short form in an ⓘ tip):
  - **Net P&L**: change in daily closing equity over the period (realised + unrealised),
    minus test-leg realised P&L; when there are no equity closes, the realised P&L of
    trades closed in it. Bars by day up to 45 days, else by week (≤ 400 days) or month.
    The shadow overlay adds Σ(D19 hold-to-expiry shadow − realised) of closed trades.
  - **Sharpe**: mean ÷ sample standard deviation of daily close-to-close equity
    returns × √252. Risk-free rate 0; deposits/withdrawals are not netted out; needs ≥ 2
    returns with non-zero dispersion, else "—". The window includes the close before
    the period's first day.
  - **Sortino**: mean ÷ downside deviation of the same daily returns × √252, where
    downside deviation = √(mean of min(r, 0)²) over all returns (target 0, the
    experiments' definition). Needs ≥ 2 returns and at least one losing day, else "—".
  - **Max drawdown**: largest fall of a daily closing equity from any earlier peak in the
    window, in $ and as a fraction of that peak; *recovered* = first later close at or
    above the peak.
  - **Return**: last close in the period ÷ the close before its first day − 1 (the first
    close in the period when there is none before).
  - **Win / loss**: a win is realised P&L > 0; a $0 scratch counts as a loss (as in
    `PnlSummary`). Win rate = wins ÷ closed; profit factor = Σ wins ÷ |Σ losses| ("—"
    with no losing dollars); **expectancy** = Σ realised ÷ trades closed
    (= win rate × avg win + loss rate × avg loss). Fills only: commissions and fees are
    not deducted (they're on the Costs card). Days held = closed − opened.
  - **Costs**: commission and regulatory fees (ORF, OCC, CAT, TAF, SEC) from the fee
    model stored with each fill's proposal (a close without its own uses its open's);
    spread = the cost model's expected crossing cost; slippage = fill vs mid beyond it.
    Cost % of gross = total ÷ |Σ realised|.
  - **Modelled vs realised (D23)**: managed-exit net EV × contracts per closed trade vs
    its realised P&L; PoP hit rate = realised win rate vs mean managed PoP, and the
    hold-to-expiry variant = share of known D19 shadows > 0 vs mean static PoP.
  - **Calibration (E7.4)**: persona confidence (Director) and the Quant's PoP bucketed
    against the realised win rate over every closed trade to the period end.
- **Ops & pipeline (E8.7d):** the session timeline is `config/routines.yaml` slots
  (06:00–22:00 ET) joined to root `routine_runs`; missed slots are `--warn`. Run detail shows
  the stored D27 manifest and the `arc context trace` view (`arc.context.trace.trace_runs`),
  with undeclared reads/writes highlighted. The order budget is the local D32 count only (the
  tower never asks the broker). Config goes through `ControlService` reads.

### 5.7 Remote access over Tailscale (E8.6, D29)

Use Hermes (chat, sessions, cron, kanban, config) and the control tower from a
laptop or phone on the **same Tailscale tailnet** as the Mac Mini. Nothing listens
on the LAN or the internet.

| Service | URL | LaunchAgent | Runs |
|---|---|---|---|
| Control tower v2 (read-only, FastAPI + React, §5.6) | `http://<ts-ip>:4174` (health: `/api/health`) | `com.projectarc.tower` | `.venv/bin/arc tower serve` → uvicorn `arc.tower.serve:app_from_env` on `<ts-ip>:4174`; serves the SPA built by `make web` |
| Hermes dashboard (web admin, Chat tab, Hermes Desktop backend) | `http://<ts-ip>:1994` | `com.projectarc.hermes-dashboard` | `hermes/remote/run_dashboard.sh` → `arc remote dashboard` → `hermes dashboard --host <ts-ip> --port 1994 --no-open --skip-build` |

Both agents are `KeepAlive` + `RunAtLoad`, log to `data/logs/{hermes-dashboard,tower}.launchd.log`,
and use the repo `.venv` (not `/usr/bin/python3`). Code: `arc/remote/`, `hermes/remote/`.

**What the code enforces**

1. **Bind.** Both services bind only what `arc.tower.net.resolve_bind_address` returns:
   the Tailscale `100.64/10` IPv4 (or `127.0.0.1` with `--local`). `0.0.0.0`, LAN IPs and
   hostnames are refused. No Tailscale address → exit 2 ("no Tailscale IPv4 address
   found"), and launchd retries every 60s (`ThrottleInterval`). Nothing widens it.
2. **Login.** `arc remote dashboard` refuses to start unless `HERMES_DASHBOARD_BASIC_AUTH_USERNAME`,
   `..._PASSWORD_HASH` and `..._SECRET` are set, and refuses a plaintext `..._PASSWORD`.
   Hermes itself also refuses a non-loopback bind without an auth provider. Only key
   names are ever printed.
3. **One copy.** Before starting it runs `hermes dashboard --status` and also probes
   the port on loopback and the bind address. The port probe is needed: `--status`
   matches process argv, and a dashboard started through the source launcher
   (`python3 -I -c …`) is **not** listed by `--status` on this install (verified).
4. **Isolation.** `hermes/remote/install.sh` only ever boots out its own two labels. It
   never touches `ai.hermes.gateway` (Slack) or `com.projectarc.health-check`.

**Verified on this host (2026-09-28, Hermes 0.21.5)**

- *Dashboard extras: nothing to install.* The `hermes` launcher runs `hermes_bootstrap`,
  which activates the Hermes-managed dependency venv (`~/.hermes/installs/<id>/environments/<env>/venv`).
  That venv already has `fastapi 0.133.1`, `uvicorn 0.41.0`, `starlette 1.3.1` and
  `ptyprocess 0.7.0`, and the built UI is in `hermes_cli/web_dist`. The bare runtime
  interpreter (`~/.hermes/tools/python-3.14.7…/bin/python3 -I`) can't import them, which is
  expected: never import them from it directly. Do **not** run `uv pip install -e ".[web,pty]"`:
  it targets the wrong environment, and `pty` is now an empty back-compat extra.
  `hermes dashboard --host 127.0.0.1 --port 1994 --no-open --skip-build` served
  `/api/status` (`version 0.21.5`). If the imports ever break, Hermes' own message points to
  `hermes pm install` / `hermes pm repair`. (`hermes pm status` currently crashes on this
  install with a missing `pm/uv.lock`; that is a Hermes issue, unrelated to the dashboard.)
- *Host header.* The dashboard accepts the address it bound to (`http://<ts-ip>:1994`) plus
  exactly one name from `dashboard.public_url` in `~/.hermes/config.yaml`. This host trusts
  `http://mac-mini:1994` (set 2026-10-03); `http://mac-mini.<tailnet>.ts.net:1994` still returns
  **400 "Invalid Host header"** unless `public_url` is switched to that name. Restart the
  dashboard after changing it (`kill` the pid; launchd respawns within ~60 s).
- *Gate (loopback smoke test, basic provider):* `/api/status` →
  `{"auth_required": true, "auth_providers": ["basic"], "auth_flows": ["cookie", "native_pkce"]}`;
  `POST /auth/password-login` with a wrong password → `401 {"detail":"Invalid credentials"}`;
  `GET /api/sessions` without a session → 401; WebSockets `/api/pty` (Chat tab), `/api/pty?token=…`
  and `/api/ws` without a login ticket → handshake rejected (HTTP 403).

**Owner runbook** (the owner runs these)

1. **Tailscale on the Mac Mini.** Install the standalone macOS app from
   https://tailscale.com/download/mac (Homebrew isn't installed here). Sign in and turn on
   "Launch at login". In the menu-bar app: Settings → "Install CLI", so `tailscale` is on
   PATH. Check: `tailscale status` and `tailscale ip -4` (a `100.x.y.z` address).
2. **Tailscale on the laptop/phone** with the same account. In the admin console
   (https://login.tailscale.com/admin/machines) **disable key expiry** for the Mac Mini so it
   doesn't drop off the tailnet after 180 days. Do not enable Funnel.
3. **Dashboard extras:** nothing to do (see above). Optional check:
   `hermes dashboard --status` prints "No hermes dashboard or serve processes running."
4. **Dashboard login:** `~/GitHub/Project-Arc/hermes/remote/set-password.sh`
   Prompts for a username (default `$USER`) and a password twice (hidden, ≥ 12 chars).
   It hashes the password with Hermes' `hash_password` (scrypt), writes
   `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `..._PASSWORD_HASH`, adds `..._SECRET` only if it is
   unset, removes any plaintext `..._PASSWORD`, keeps `~/.hermes/.env` at `0600`, and prints
   key names only. Re-run it to change the password.
5. **Start both services:** `cd ~/GitHub/Project-Arc && make web && hermes/remote/install.sh`
   (`make web` builds the tower's web app; install refuses without it.)
   (`--print` shows the plists, `--uninstall` removes both.) It prints each agent's
   `state`/`last exit code`; `state = running` means it is up.
6. **Turn on the health check:** set `monitoring.remote_access.enabled: true` in
   `config/routines.yaml` (or via `!arc set` once E8.5 lands). The next 30-min health run
   alerts `remote_hermes` / `remote_tower` / `remote_exposed` to #project-arc once each.
7. **Use it** (`<ts-ip>` = output of `tailscale ip -4`):
   - Tower: `http://<ts-ip>:4174`
   - Hermes in a browser/phone: `http://<ts-ip>:1994` → sign in → Chat tab
   - Hermes Desktop: Settings → Gateways → Add connection → Remote gateway → URL
     `http://<ts-ip>:1994` → Sign in
8. **Optional shell access:** System Settings → General → Sharing → Remote Login (limit it to
   your user), then `ssh mohit.gulla@<ts-ip>` from a tailnet device. Hermes Desktop's "SSH"
   connection kind can use that too.

**Troubleshooting**

| Symptom | Cause / fix |
|---|---|
| Login returns 401 / "Invalid username or password." | Wrong username or password. Re-run `set-password.sh`, then `launchctl kickstart -k gui/$(id -u)/com.projectarc.hermes-dashboard` (the running process only reads `.env` at start). |
| No sign-in button / "no auth provider" | The basic provider didn't register: a key is missing or blank. `data/logs/hermes-dashboard.launchd.log` names the missing key. Run `set-password.sh` and kickstart. |
| Signed out after every restart | `HERMES_DASHBOARD_BASIC_AUTH_SECRET` is missing, so Hermes signs sessions with a random per-process key. `set-password.sh` adds one if unset. Don't delete it. |
| Connection refused | Check `tailscale ip -4` on the Mini and that the client device is on the tailnet. `launchctl print gui/$(id -u)/com.projectarc.hermes-dashboard` (or `.tower`): `last exit code = 2` → read the launchd log (no Tailscale address, login not configured, or port 1994 already in use by another dashboard). |
| 400 "Invalid Host header" | You used the machine name. Use `http://<ts-ip>:1994`, or set `dashboard.public_url` (see above). |
| Tower log: "audit store not found" | `data/arc.db` doesn't exist yet in the repo the agent runs from; the tower never creates it. |
| `install.sh`: "arc/tower/static/index.html missing", or the tower page says "the web app is not built" (503) | The SPA isn't built in that checkout (`arc/tower/static/` is gitignored). Run `make web` (Node >= 22.12), then re-run `install.sh` or just reload the page. The API (`/api/*`) works without it. |
| `/api/health` 503 (`remote_tower` alert) | The tower is up but can't read the store: `db_unavailable` = `data/arc.db` missing or unreadable (permissions, a half-restored backup); the body's `detail` names the path. Other `/api/*` 503s with `config_unavailable` mean `config/routines.yaml` or the D26 tables can't be read. Fix the file, no restart needed. A connection error instead of 503 means the agent isn't running (`launchctl print gui/$(id -u)/com.projectarc.tower`). |

The live check from a second tailnet device (tower loads, dashboard login, Chat tab
reply, Desktop "Remote gateway" connects, `remote_access` green) is owner-gated and
runs after steps 1–6.

### 5.8 Control panel (E8.5, D26)

Owner-only runtime config from Slack (`@hermes !arc …`) or the shell (`arc config …`).
The plugin shells out to the CLI; the CLI owns every rule.

| Slack | CLI | What |
|---|---|---|
| `!arc config [group\|key]` | `arc config show [group\|key]` | grouped summary; detail = value, default, bounds, hard ceiling, last change |
| `!arc set <key> <value> [-- reason]` | `arc config set <key> <value> [--reason R]` | change a key |
| `!arc profile <name>` | `arc config profile <name>` | shortcut for `account_profile` |
| `!arc diff` | `arc config diff` | overrides vs the file/env default |
| `!arc history [key]` | `arc config history [key]` | change log, newest first |
| `!arc revert <change_id\|key>` | `arc config revert <ref>` | undo a change / reset a key |
| `!arc confirm <code>` / `cancel <code>` | `arc config confirm\|cancel <code>` | riskier-change confirm step (also buttons) |

- **Registry** (`arc/control/registry.py`, `arc config keys`): every tunable has a type,
  bounds/choices, risk direction and a code-level hard ceiling Slack cannot exceed.
  Never tunable: `ARC_ENV`, gate code, secrets, paths, `config_version`.
  `!arc config` lists every key grouped (account, universe, risk, entries incl. each
  profile's DTE window, exits, positions, execution, costs, approvals, routines);
  categorical keys show their options inline, e.g. `account_profile = margin
  (options: cash_long_only | cash_debit | margin)`.
- **Adding a knob** (any card): add the `ArcSettings` field / YAML path to the registry,
  or list it in `NOT_EXPOSED` with a reason. `tests/test_control.py::
  test_every_setting_is_classified_tunable_or_not` fails otherwise. Code that reads
  exits/costs must go through `arc.control.effective.exit_config|cost_model(settings)`,
  not `load_exit_config()`, or Slack overrides won't reach it.
- **Owner-only**: the Slack user id (from the gateway event, never message text) must be
  in `ARC_APPROVER_SLACK_USER_IDS` from `~/.hermes/.env`. A local shell (`--actor local`)
  counts as the owner. Refusals are logged.
- **Riskier-direction** changes (raise a cap, loosen/remove a stop, `margin`, add a
  ticker, `auto_approve.paper|live` on, disable a routine) create a pending change with a
  6-char code and a 10-minute TTL; safer/neutral changes apply immediately.
- **Audit**: `config_changes` is append-only (triggers); reverts are new rows. The latest
  id is the `config_version` every `routine_runs` row and run manifest records.
- **Applies at the next tick**, no restart: the tick, `arc propose`, approvals,
  execution, reconcile and exits read `arc.control.effective_settings()` (defaults <
  YAML/env < DB overrides); YAML keys (exits, costs, profiles, routines) patch the raw
  YAML before pydantic validation.
- **Install / update the plugin** (repo is the source of truth):
  `cp -r hermes/plugins/arc-status ~/.hermes/plugins/`. The slash command reloads live;
  the Confirm/Cancel buttons need one gateway restart (when no kanban worker runs).
  Without the restart, type `!arc confirm <code>`.

### 5.9 Daily options order budget (E6.5, D32)

At most `order_budget.daily_max` broker option-order submissions per ET day (default and
code hard ceiling 200). Every ladder attempt counts, filled or cancelled, opens and closes,
plus orders placed by hand in the Alpaca dashboard (the count is `max(local orders rows,
broker order list)` plus the remaining attempts of ladders still working).

| Tier | When (defaults) | Effect |
|---|---|---|
| normal | used < `restrict_at` (100) | none |
| restrictive | used ≥ 100 | Quant/Risk budget (`pipeline_max_shortlist`) ≤ 1 (Director still ranks all), ≤ 1 new open per loop, managed Net EV ≥ 1.5× round-trip costs, PoP ≥ breakeven + 5pp, ≤ 2 improvement steps; E5.9's idea-dedupe cooldown reads `arc.budget.effective_cooldown` (×2) |
| opens_exhausted | used ≥ `daily_max − close_reserve` (175) | no new opens (entry chain stops before any LLM call); closes still run |
| exhausted | used ≥ 200 | nothing goes to the broker, closes included; use the Alpaca dashboard |

Enforced twice, deterministically: the gate rule `order_budget` (charges the band's worst-case
attempts) and the ladder guard (re-counts before every attempt, journal `order:budget_exhausted`).
Each tier crossing posts one notice in the day thread. `!arc budget` / `arc budget status
[--db …] [--day …] [--json]` shows used/limit/tier and the local-vs-broker cross-check; the
tower's ops strip and the monitor heartbeat carry the same numbers. Tunables:
`order_budget.daily_max|restrict_at|close_reserve` plus the `order_budget.restrictive.*`
knobs (see `!arc config execution`). Raising the cap is the riskier direction (confirm step).

**Shared experiment account (D69, E15.3; D108).** Every arm on the shared `ALPACA_EXP_*`
account (control `XP-<n>:control` and each treatment) gets production's **full** budget:
the same `order_budget.daily_max` / `restrict_at` / `close_reserve` (200 / 100 / 25), so
each arm turns restrictive at 100 of its own orders and stops opens at 175. There is no
per-arm slice any more (D108 removed `order_budget.per_arm`). An arm counts only the
account's option orders tagged with its arm code (`arc2.<code>.…`), read in the same broker
call as the whole account's count. The **account guard** (`order_budget_account_max` =
arms on the account × `daily_max`, derived, never set by hand; *arms* = shared-mode arms of
running experiments on that account, e.g. 4 × 200 = 800 for a K = 3 XP) stops every arm on
the account once the account reaches it that ET day, whatever each arm's own count says;
the ladder journals `order:budget_exhausted` with "shared account order cap reached".
Production and dedicated-mode arms are unchanged (200/day each, no guard). `arc budget
status --arm <XP-n:arm | arm> [--db <control store>]` prints the arm line and the account
line. The real throttle at that volume is the shared rate bucket below.

**Alpaca rate bucket (D69).** Every REST call of a shared-mode arm draws from one
file-locked token bucket per account key (`data/locks/alpaca-<last4>.bucket`), shared by all
arm processes: `alpaca_rate_per_min` (default 180, Alpaca allows 200) with a burst of
rate/10. Order submits (`POST /v2/orders`) take a token whenever one is left; reads leave a
quarter of the burst for submits. A 429 empties the bucket (every arm backs off) and logs
`alpaca.rate_limited` with the bucket state.

**Market-data read retry (D114).** Every market-data GET (`AlpacaMarketData`: chains,
snapshots, contracts list, quotes, bars), in production and in every arm, is sent again
after a transient failure (HTTP 500/502/503, DNS `no such host`, connection reset, timeout):
at most `alpaca_read_retries` (2) retries, ~0.5 s then ~1.5 s (±25% jitter), at most
`alpaca_read_retry_budget_s` (3 s) of sleep in total. Each retry takes a read token from
this bucket. 4xx (auth, 403 subscription), 429/504 (alpaca-py retries those) and every
non-GET (order submits, cancels) are never retried. Grep `arc.jsonl` for
`marketdata.retry` / `marketdata.retry_exhausted`; on exhaustion the job fails exactly as
before. Off: `ARC_ALPACA_READ_RETRIES=0`.

**Cross-arm conflicts (D69).** Before each submit a shared-mode arm checks the account:
an order opposite to another arm's working order on the same contract (Alpaca rejects it
as a wash trade, 403 `40310000`), or one that would cross another arm's position beyond
this arm's own holding, is **refused** before the broker and journalled
`order:cross_arm_conflict` (`source: pre_check`). No netting, no simulated fills; closing an
arm's own position never conflicts. A wash-trade 403 that still comes back is journalled
the same way (`source: broker_403`). If the account can't be read the order is refused
(`cross_arm_unchecked`). The arm report counts both as `cross_arm_conflicts`.

### 5.10 Auto-approve and in-chain Execute (E6.6, D34)

`auto_approve` is one switch per environment, both **off** by default. When it is on for the
running `ARC_ENV`, the chain step `broker.execute` (right after `quant.propose`, and after
`exits.mandatory` in the position-marks chain) publishes that chain's proposal cards,
approves them as `arc:auto-approve` (card marked `Auto-approved (paper|LIVE)`, no buttons),
and hands each one to a Broker subprocess (`arc routines run broker --event <id>`,
its own per-event lock, never the LLM lock), so the ladder starts in the same tick. When it
is off, `broker.execute` reports `awaiting approval (N cards)` and the click flow is unchanged.

Not relaxed by the switch: the gate, the order budget (§5.9), the daily-loss halt, `!halt`,
and the GateToken + ApprovalRecord requirement in `submit()`. The ApprovalRecord's approver
is `arc:auto-approve`; the journal row carries `env`.

Freshness (`max_quote_age`, default 60 s, ceiling 600): when the proposal is older than
that at the first attempt, the ladder re-prices at the current mid and re-anchors the band
there (`PriceBand.reanchor`, pure gate code; the band is never widened). A mid outside the
signed band sends nothing (journal `order:stale_band`); the next loop may propose afresh.

Re-gate on band move (D101, E24.1; `execution.regate_max`, default 1, ceiling 3;
`execution.regate_max_move_pct`, default 5%, ceiling 20%): before every attempt after the
first, the Broker re-reads the legs' quotes. A mid still inside the band changes nothing.
A mid past the band's worst price stops the walk (journal `order:band_moved` with the old
band, the fresh mid, far touch and quote age). With a re-gate left and the approval TTL
still open, the same structure is re-priced at the fresh mid and runs the **full** gate
again (opens: the live Net EV floor too); a pass mints a new token and walks the new band
under the same `executions` row, a fail stops (`gate:<rule>` / `net_ev_floor` row). A new
worst price more than `regate_max_move_pct` of the approved mid past the approved one is
refused (`regate: refused_move`), except for closes inside the D73 expiry guard window.
The loop root and the broker card say `re-priced once: 4.65–4.75 → 4.82–4.95, filled
4.88`; the Tower trade detail lists each re-gated band. Rollback:
`!arc config set execution.regate_max 0` (no between-step check, as before D101).

Runbook (paper): auto-approve and auto-exit are **on by default in paper** (D85, was off);
live defaults stay off.
1. `.venv/bin/arc approve auto status` → `auto_approve: on (paper); paper=on live=off`
2. Off at any time: `.venv/bin/arc approve auto off`, or `!halt` to stop all trading.
3. Back on after an `off`: `.venv/bin/arc approve auto on --reason "paper loop"`.

Live: `arc approve auto on --env live` only *stages* the change and prints a one-time code;
re-run within 10 min with `--confirm-live <code>`. `off` is immediate. `ARC_AUTO_APPROVE`
(env var) sets the paper value only: a live process forces it off, whatever the env says.
Every flip is a `config_changes` row (`arc config history auto_approve.paper|live`,
revertable) and posts `Auto-approve: ON|OFF (env)` to the day thread; each day thread's
first line repeats the current state. The same keys are Slack-tunable
(`!arc config set auto_approve.paper true` → confirm code, owner only).
`auto_exit_defined_risk` (D24) is per-env the same way (D85: paper default on, live off).

Approval event lifecycle (E6.2d): every `approval` routine event is started exactly once,
by exactly one path. `created` (the approval service writes it with the decision) →
`dispatched` (only on the D34 path: `broker.execute` claims the event, `dispatched_at` /
`dispatched_by` = its run id, *before* it spawns the Broker subprocess; the tick's event
drain never fires a dispatched event, so no ladder runs inline and the tick never waits
on one) → `consumed` (`consumed_at` / `consumed_by` = the one Broker run, keyed by the
event id, so two approvals in the same second both execute). On paper a click
approval skips `dispatched`: the next tick's drain runs it. If the spawn fails the claim is
released and the same tick's drain runs it instead.

Live (E29.4c): the drain never runs a ladder inline. It claims the approval
(`dispatched_by` = the tick id) and spawns `arc routines run broker --event <id>`; the tick
report shows the broker as `spawned`. Two clicked approvals are worked in parallel. If the
spawn fails, the claim is released, a `FAILED: spawn failed` alert is posted and the next
tick retries until the proposal's TTL, after which the approval lapses as below.

Stranded dispatch (E6.2e): if the spawned Broker dies before it claims its run (no
`routine_runs.event_id` row), the tick reclaims the event once `dispatched_at` is older
than `tick.dispatch_grace` (`config/routines.yaml`, default 10m): log
`routines.event_reclaimed`, `reclaimed N stranded event(s)` in the tick report (and
`reclaimed` in `--json` / the tick heartbeat). The drain then handles it normally: runs the
Broker, defers it while halted, or, past the proposal TTL, consumes it with a skipped
run, an `order:refused` journal row "approval lapsed: the Broker never started" and the
card edited to "not executed". `arc health check` also reports each such event once
(`stranded_events`, key `stranded:<event id>`), which matters when the tick itself is not
running. `arc routines events [--json]` lists every dispatched, unconsumed event with its
age, its run (if one started) and `STRANDED` when it is past the grace with no run.

Card post failed (E6.1b): the approval request is committed before its card is posted, so
a Slack error (`approvals.post_failed`) leaves a `pending` request with
`channel = 'post_failed'` and no `message_ts`. Every later tick's sweep (never the
in-chain `broker.execute` publish, and only once the request is a minute old) re-renders the
card for the same proposal hash and posts it once (`approvals.reposted`); a retry that
fails again is one `approvals.repost_failed` line per sweep. The tick heartbeat detail
carries `approvals: {sweep_failed, post_failed, reposted}` and the Broker reconcile card's Ops
section shows the day's sums (`Approvals: sweep failed 0 · card posts failed 1 ·
re-posted 1 · unposted 0`, hidden when all are zero). `arc health check` raises the
`approvals_unposted` condition when a pending request older than one tick still has no
card, and resolves it once every pending request has one (or expired). D34 auto-approval
is unaffected: it is decided at publish time whether or not the card posted, and a
decided request is never re-posted. Dry-run / `--no-slack` cards go to `channel = 'log'`
on purpose and are neither retried nor alerted.

Halted: an approval that arrives (or is dispatched) while halted stays pending; the drain
reports it `deferred` ("held until !resume or HH:MM ET") every tick. After `!resume`
inside the proposal's TTL (`proposals.expires_at`) the Broker runs; past the TTL the
event is consumed with a skipped broker run, a journal row (`order` / `order:refused`,
"approval lapsed under halt") and the card edited to "not executed". Nothing is sent.

Trace: `arc context trace <chain_run_id>` prints an `event` line on the `broker.execute` step
(role `dispatched`) and on the Broker step (role `ran_for`) with
`created=… dispatched=… by=<broker.execute run> consumed=… by=<broker run>`; `--json` has the
same under `events`. `sqlite3 data/arc.db "select id, dispatched_by, consumed_by from
routine_events where consumed_at is null"` lists what is still waiting.

#### Scorecard gate in front of auto-approve (E7.5a)

With `auto_approve` on, an **open** is only auto-approved when the E7.3 scorecard
(`arc/journal/scorecard.py`, `auto_approve_readiness`) shows, at approval time:

| Key (`!arc config set …` / `arc config set …`) | Default | Bounds | Meaning |
|---|---|---|---|
| `auto_approve.scorecard_gate` | `off` (paper, D85; was `on`) | on/off; off needs a confirm | off = explicit opt-out (paper as pure calibration); live always runs the gate (D70) |
| `auto_approve.min_closed_trades` | 30 | 10–500 (never below 10) | closed trades required; also the window for the next two |
| `auto_approve.slippage_tolerance` | 1.5 | 0.5–3.0 (never above 3.0) | realised entry slippage ≤ modelled half-spread × this |

and realised net EV ≥ 0: mean realised P&L of the latest `min_closed_trades` closed
positions after entry fees (and close fees when closed by an order). Slippage is fill −
mid at entry over the same window's fills; the half-spread is the spread the proposal was
priced with (quote when valid, else the cost-model estimate). No fill with a spread →
`slippage_unknown` (fails closed). Env vars: `ARC_AUTO_APPROVE_SCORECARD_GATE`,
`ARC_AUTO_APPROVE_MIN_CLOSED_TRADES`, `ARC_AUTO_APPROVE_SLIPPAGE_TOLERANCE`.

When a criterion fails, the card is posted **with** Approve/Reject buttons and a line
`Auto-approve held back (scorecard gate): <reason>. Approve manually.`, the request stays
pending (click or `!approve` as usual; it expires on the normal TTL), and the journal gets a
`system` / `approval` / `noted` row with `reason_code=auto_approve_gated`; its payload has
`failing` (`min_closed_trades`, `negative_realised_ev`, `slippage_over_tolerance`,
`slippage_unknown`) and every number. The chain's `broker.execute` step reports
`scorecard gate held N back` and the tick summary counts them. Closes (exits) are never
gated: they reduce risk.

With `auto_approve.scorecard_gate` off, every auto-approval logs a
`approvals.auto_approve_scorecard_gate_off` **warning** and the journal reason says
`scorecard gate off`. The AUTO_APPROVE journal row (gate on or off, E6.6a) carries what
the gate said: `scorecard_gate` (`off` / `met`), `failing`, `closed_trades`,
`realised_net_ev`, `realised_slippage`, `half_spread` (`arc journal explain <hash>`), and
the card reads `Auto-approved (paper, gate off)`. `arc approve auto status`, the weekly
scorecard header and the tower Ops page print the same line:

    auto_approve: on (paper); paper=on live=off
    scorecard gate: OFF (opt-out) — 12 closed trades < 30 required; realised net EV -$8.10/trade over 12 trades

A new paper account therefore runs click-to-approve until 30 trades have closed. To
calibrate on paper anyway: `.venv/bin/arc config set auto_approve.scorecard_gate off
--reason "paper calibration"` (then `arc config confirm <code>` with the printed code).
The opt-out ends by itself (PLAN D34 paper exception): the first approvals sweep that
finds ≥ `auto_approve.min_closed_trades` closed trades sets the gate back on (change
log actor `arc:scorecard-gate`, reason `E7.5a: collection phase complete (n=30)`) and
posts `Scorecard gate: ON (auto, …)` to the day thread. It does this once; turning the
gate off again afterwards is respected.

### 5.11 Open universe (E5.7, D9/D28) and tiers (E12.1, D56)

The trade universe is four tiers (D58, each capped at 25) resolved into one **active
list** (max `universe_active_max` 50): core (`universe`, 20 names in
`config/universe.yaml` `core:`, ceiling 25) > momentum (E12.2, 20) > discovery (the
Scout's picks, ≤ 25) > trending (code-ranked from `retail_buzz`, ≤ 25). A name keeps its
highest tier; names past the cap are journaled `universe:over_active_cap`. SPY/QQQ/IWM
are the `market_reference`: they always get a Research `regime` entry but are not
trade names. The active list resolves at 05:30 ET each trading day (`symbols` job,
context `active_universe`) and at the start of every Scalp run; ingest, EDGAR, briefs,
`ex_dividend`, Finnhub scope, monitoring and `arc history` read it (core until the
first resolve of the day). E13.15 removed the D51 layout (trending tier, Sweep
discoveries, `universe.tiers.model`); an old `model:` / `trending:` key in
`config/universe.yaml` loads and is ignored with a log.

- See it: `arc universe tiers [--json] [--db PATH] [--now ISO]` (read-only).
- **Momentum tier (E12.2):** job `universe.momentum`, 06:00 ET on the first trading
  session of each month (`days: month_start`). It writes the top holdings of Invesco
  SPMO (the S&P 500 Momentum proxy) from stockanalysis.com, falling back to Schwab's
  first 20 rows (`partial`); the tier keeps the first `universe_momentum_size` (20)
  that pass the standard screen. GOOG folds into GOOGL; ETFs/funds and non-optionable
  names are dropped. The entry lives 35 days, so a failed month keeps last month's list;
  if no entry was written since the month-start slot, the job retries every trading
  session at 06:00 (`catch_up:`) until one run succeeds. The diff posts as a notice
  (`Momentum tier: +LITE +GS −NEM · 25 names · as of Oct 2`). A page as-of older than 40
  days raises `coverage:universe.momentum`. By hand: `arc universe momentum --dry-run`
  (fetch + print, no write) or `arc universe momentum [--db PATH] [--no-slack]` (runs the
  job). Weekly instead: `days: [mon]` and `context: {ttl: 8d}` in `config/routines.yaml`.
- **Discovery tier (E13.4):** only the Scout admits names here (`scout_read`
  `discovery`), screened `loose`; the Scalp never admits a name outside the tiers.
- **Discovery RTH re-screen (E13.7c, D138), on by default.** Job `scout.rescreen`
  (10:00 ET, trading days, ttl 1h, no LLM, no catch-up) re-screens today's Scout
  nominations the 06:00 run dropped **only** on the liquidity screen (`scout_read`
  `screened_out` reason `screened_out: …`: pre-market spreads, 401/data errors). Names
  dropped by any other rule (not in calls, higher tier, ETF/reference, below floor, over
  cap) are never revived and no new name is added. Each is re-checked (higher tier now,
  the discovery cap counting today's members) and screened `loose`; a pass is appended
  to today's discovery members through the Scout's tier writer (D64 carry-over, active
  list re-resolved) with the 06:00 entry's expiry, journaled `scout_discovery_rescreened`;
  a fail is journaled `scout_discovery_screened_out` with `rescreen: <reason>`. A data
  error admits nothing for that name and the summary ends `· data error (…)`. Idempotent
  per ET day; `scout_read` is never edited. Summary: `rescreen N dropped → +K admitted
  (TICKERS) · discovery X/25`; no `scout_read` today = `skipped`. Off: set
  `personas.scout.rescreen.enabled: false` in `config/routines.yaml`; another slot =
  add a time to its `schedule`. By hand: `arc routines run scout.rescreen --db <copy>`.
- **Trending tier (E13.19, D58):** source job `retail_buzz` (05:40 ET, trading days)
  pulls Reddit (ApeWisdom all-stocks, pages 1–2) and the Stocktwits trending list into
  one `retail_buzz` entry (category `retail_buzz`, 24h); inputs are configured under
  `sources.retail_buzz.inputs` (a failed input is recorded `failed`, the other still
  writes; both failing fails the job). `universe.trending` (05:50) ranks it in code: each
  input is rank-normalised (Reddit = mean of mentions and 24h rank gain; Stocktwits =
  `trending_score`), `trend_score` = sum ÷ enabled inputs (a missing or stale input
  counts 0, never renormalised), names in both inputs first, then single-input fill.
  Core/momentum/discovery names, SPY/QQQ/IWM and leveraged/inverse funds
  (`universe:trending_leveraged`) are excluded before the cut; the first `pool` (40)
  get the `loose` screen and the tier keeps `universe_trending_size` (25), floor 0.6.
  The active list fills core, then momentum; the slots left (cap 50 − core ∪ momentum)
  go to discovery and trending by **round robin** (D67, E14.9: D1, T1, D2, T2, …,
  discovery takes the odd slot, a tier that runs out spills to the other).
  `universe.active_fill: precedence` (`!arc config set universe.active_fill precedence`)
  restores D58's discovery-before-trending cut. The resolve's `active_universe` entry
  records `fill`, `open_slots` and `slots` (per tier), and `arc universe tiers` prints
  them. By hand: `arc universe trending --dry-run [--no-screen]` (score
  table, no write) or `arc universe trending [--db PATH] [--no-slack]` (runs the job).
  The job's `[Routines]` notice is the diff against the previous list
  (`Trending tier: 23 names, 11 in both inputs (+SPCX −RIVN) · inputs reddit, stocktwits`).
- **Two-run carry-over (E14.7, D64; window D138), discovery + trending, on by default.** Both
  tiers' `universe_tier` entries live **48 h** (strict clock hours; job-level
  `context:` on `universe.trending`, `context_kinds: {universe_tier: …}` on the Scout so
  its other kinds keep their TTLs). Each run writes a **merged** list: this run's names
  plus the previous entry's own names, where previous = the latest entry for the tier
  (any status, so an expired one still counts) written on an **earlier ET day** inside
  the window (a same-day re-run never merges today with today). D138: the window is
  `window_sessions` trading sessions (1 = from 00:00 ET of the previous session), so
  Monday merges Friday and the Monday after a Friday holiday merges Thursday. With
  `window_sessions` null/0 it is the D64 rule, ≤ `window_h` clock hours ago (Monday's run
  is > 48 h after Friday's, so then it has no previous run).
  `score = round(0.6 × today + 0.4 × previous, 4)` (a name missing from a run scores 0
  there), sorted by score, today's rank, previous rank, ticker, cut to the tier size (25).
  Each run uses the previous run's **own** score (`score_today`), so a name never informs
  more than 2 runs. Carried names keep their details plus `· carried from <date>`, are
  re-checked against today's exclusions (SPY/QQQ/IWM, leveraged funds, the Scout's
  excluded list; higher tiers are deduped by the resolver) but never re-screened, get no
  candidate row, and are journaled once per day `universe:carried_over`. `reason` keeps
  its trailing `· score x.xx`, now the combined score. Members carry `score`,
  `score_today`, `score_prev`, `runs` (discovery also `stance`, `origins`); the entry
  carries `merged_from` (previous entry id) and `merge` (knobs). A failed run writes
  nothing, so the previous list serves until its 48 h end. Knobs:
  `universe.carryover.enabled` (true; off = each run's list only), `.window_sessions`
  (1, 0–3; 0 = off → `window_h`), `.window_h` (48, 24–96), `.w_today` (0.6, 0.5–1.0) in
  `config/universe.yaml` `carryover:` (E20.4) /
  `!arc config set`.
  Rehearse on a scratch copy: `arc universe trending --db <scratch> --now <next 05:50>`
  (`--now` on a real run needs an explicit `--db`); the printout shows
  `score (today · prev)` per name. `/api/ops/universe` active rows carry the same fields.
- **Reddit mention velocity (E14.5, D60).** `retail_buzz` v2 rows also store ApeWisdom's
  `mentions_24h_ago` and `upvotes`. Velocity = `(mentions + k) / (mentions_24h_ago + k)`
  (`universe.trending.velocity.smoothing` k = 5; under `min_mentions` 10, or with no 24 h
  count, it is none, never 0), computed in code (`arc.universe.velocity`). Two default-off
  strategy-lane switches: `universe.trending.scoring: rank_gain | velocity` (velocity
  swaps the Reddit rank-gain half for rank-normalised velocity) and
  `personas.scout_buzz_velocity: off | on` (each Reddit name in the Scout's retail-buzz
  section shows `velocity 4.6× (157 vs 30)`, plus a "Fastest risers" line: top 5 rising,
  leveraged funds and stop words left out). Compare both rankings without a config change:
  `arc universe trending --dry-run --scoring velocity` (the table gains a `vel` column and
  a `fastest_risers` line). The Tower's trending members carry `velocity` /
  `velocity_detail` (`reddit #3 · 6.2× (180 vs 25)`).
- **Stocktwits per-ticker sentiment (E14.6, D60), context only.** Source job
  `retail_sentiment` (05:45 + 12:30 ET, trading days, background lane, category
  `retail_buzz`, feed scout) fetches `api.stocktwits.com/api/2/streams/symbol/<T>.json`
  (free, no key; latest 30 messages) for the active list ∪ open underlyings (≤ 55),
  `pace_s` 1.5 apart, and writes one `retail_sentiment` entry per ticker (24h, latest
  supersedes): `messages`, `tagged`, `bullish`, `bearish`, `bull_ratio` (bullish /
  tagged; null under `min_tagged` 5 = "too few tags", never 0 % / 100 %),
  `window_minutes` (oldest → newest message, a chatter-intensity proxy) and
  `watchlist_count`. Untagged messages count only in `messages`. `pages: 2` reads one
  older page (`max` cursor) for a ticker under `min_tagged`; `max_requests` 150 caps a
  run. A 429 stops the run `partial` and keeps what was fetched; a 404 or bad body skips
  that ticker; nothing fetched fails the run. Live 2026-10-08 (14:19 ET, scratch copy):
  `49 tickers · 49 with ratio · 49 requests in 86s`, no 429, no rate-limit headers;
  tagged per ticker min 5 / median 11 / max 19. Quiet names span days
  (`window_minutes` 31 067 for YOU), so read a long span as low chatter, not fresh mood.
  Prompts (strategy, `personas.retail_sentiment_context: off | on`, default off):
  on adds a `## Retail sentiment (Stocktwits …)` block to the Scout (top 15 by tagged
  count, `- NVDA · 80% bull (10 tagged, 2.7h) of 30 messages`) and one
  `· ST 80% bull (10 tagged, 2.7h)` fact to each Research pool line; the readings join
  the D31 loop digest by `as_of`, so the 12:30 refresh wakes the loop once. Off = both
  prompts byte-identical. Never a gate or tier-ranking input. The Tower lists the
  source under `/api/ops/sources` and each `/api/ops/universe` active row carries
  `sentiment` (the chip detail shows `Stocktwits: 80% bull (…)`).
  **Paused since 2026-12-26 (E29.12, D143):** `enabled: false`, because no prompt reads it.
  No run is planned, no missed-window alert is raised, the source leaves
  `/api/ops/sources`, and every `sentiment*` field of `/api/ops/universe` is null (an
  unexpired old reading is not shown). `retail_buzz` and `universe.trending` stay on.
  Re-enable (config only, next tick): `!arc config set routines.retail_sentiment.enabled
  on`, then, for the prompts, `!arc config set personas.retail_sentiment_context on`. The
  prompt switch on with the job paused warns the same way as §5.34.
- **Scout reads retail buzz (E13.20, D58), context only.** The Scout prompt carries a
  code-built `## Retail buzz (as of …)` section: the top 15 names of the fresh
  `retail_buzz` entry (both-input names first, crypto dropped), each
  `reddit #r/mentions · stocktwits #s · in trending tier y|n`, where `y` comes from
  today's trending tier only. A missing or stale (> 24h) entry reads `no info`. The
  prompt's category line counts `n/4 present` (youtube_macro, youtube_micro,
  options_slow, retail_buzz). The Scout cannot add or remove trending names and buzz
  never makes a discovery name on its own. `scout_read` v2 records
  `inputs.retail_buzz` (as_of, or null). The Scout card adds
  `Trending: n/25 (k both-source) · m in active list`, and `retail_buzz` joins its
  `No fresh input` list when absent.
- **Ticker extraction (E12.3):** bare upper-case words of 2–3 letters count only for
  core + momentum names (`extraction.bare_min_len: 4`); `$SYM`, `(SYM)`, `(NYSE: SYM)`
  and `ticker symbol SYM` still match any length. RSI, ET, SA, TD, MSCI, COLA, NOW… are
  stop words in bare form (`config/universe.yaml`).
- A `universe` override longer than 25 names (D58 `MAX_CORE`) is ignored in favour
  of the yaml core (logged `universe.core_override_ignored`). Reset it from Slack with
  `!arc config universe <core 20>` so the Tower shows the core.

In seed mode (`ARC_UNIVERSE_MODE=seed`, the default) a name is admitted only through
its tier: core is never screened, momentum and discovery use their tier's screen profile
in `config/universe.yaml` (`standard` / `loose`). Each tier has its own Scalp confidence
floor (`universe_floor_core` 0.4 / `_momentum` 0.5 / `_discovery` 0.6). A name in no
tier is rejected `not_in_tier`. `ARC_UNIVERSE_MODE=strict` makes the active list the
allow-list.

1. First install (once, before the first seed-mode Sweep run; needs the paper keys):
   `set -a; source ~/.hermes/.env; set +a; arc universe refresh`
   (about 10k symbols; writes `data/symbol_master.json`). After that the `symbols`
   routine refetches it on Mondays 05:30 ET (or when missing/stale).
2. Check it: `arc universe status` (exit 1 = missing cache; ingest then uses the seed
   list only and the Sweep rejects non-seed names as `unknown_symbol`).
3. Would a name be admitted? `arc universe check PLTR HOOD` (read-only market data;
   tier membership from `--db`, default `data/arc.db`, read-only; `--fixture` =
   offline). `--profile relaxed|strict` screens every name with that profile, core
   and momentum included (a what-if; exit code = the screen result). The same checks
   run in the Scalp; rejects are journalled as `universe:<reason>` and shown on the
   Scalp card.
4. Knobs: `universe_screen_relaxed_min_price` /
   `_min_adv_shares` / `_min_atm_open_interest` / `_max_atm_spread_pct` (Slack-tunable;
   looser is riskier and needs the confirm), `universe_mode`, `pipeline_max_shortlist`
   (the Quant/Risk budget, not a Director cap).

### 5.11 Source fairness + options data (E4.5, D30; categories + freshness E4.7, D47; six categories E4.9, D49)

Every Sweep source is a named entry in `config/routines.yaml`: each RSS feed under
`sources.rss.feeds` (`name`, `url`, optional `label`, `category`, `weight`,
`max_age`, `max_docs_per_run`, `hosts`), and `edgar` / `earnings` with a
`category` and `label`. Every context-writing source **must** declare exactly one of
the 7 categories or `reference: true` (D56, D58); neither, both, or an unknown category
fails config load. Adding or re-weighting a source is a YAML edit only.

**Ticker news (E14.1, D60).** Source job `ticker_news` (every 15m, 06:00-20:00, trading
days, `lane: background`) pulls news tagged by ticker for the active list ∪ open
underlyings (≤ 50). Inputs live under `sources.ticker_news.inputs`; each is its own
registry source `ticker_news.<input>` in `company_data` at the job's `weight` (2):
`alpaca` (`type: alpaca_news`, Alpaca `/v1beta1/news` = Benzinga on the existing
Alpaca key; ≤ 50 symbols per call, every `next_page_token` page walked; `start` = the
`ingest_cursors` row `ticker_news:alpaca`, never older than `max_age`) and `finnhub`
(`type: finnhub_company_news`, `enabled_when: primary_failed`: `/company-news` per
ticker through the shared 55/min Finnhub budget, only for tickers the primary failed).
A doc's `tickers_hint` is the provider's `symbols` ∩ the scope (no regex); an article
with none is stored closed `filtered`. A URL already stored by any source (RSS too) is
dropped. The cursor advances only after every chunk's full page walk. Run outcomes: no
key on every input → `skipped` (`no_api_key`); nothing answered → `failed`
(`ticker_news forbidden` for 401/403, `rate_limited` after one Retry-After retry on
429, else `error`); otherwise `ok` with `failed_tickers`. Summary:
`n new docs (alpaca n, finnhub n), m filtered · covered/scope names`.

| category | label | `max_age` | sources | read by |
|---|---|---|---|---|
| `market_news` | Market news | 6h | WSJ Markets, Nasdaq RSS (weight 0.5 + title filters, D60), Fed RSS (D56) | Scalp, Research |
| `company_data` | Company data | 12h | `ticker_news` (Benzinga, weight 2, D60), Seeking Alpha (weight 0.5, D60), PR Newswire + Business Wire (title-filtered wires, D60), WSJ Business, EDGAR (8-K/10-Q/10-K, D60) | Scalp, Research |
| `options_fast` | Options fast | 30m | none yet (E13.6 adds the 30-min RTH source) | Scalp (typed context) |
| `options_slow` | Options slow | 24h | `vol_term`, `options_daily`, `vix_futures` (`feed: scout`) | Scout, Research (typed context) |
| `youtube_macro` | YouTube macro | 48h (D60) | FX Evolution, Bravos Research | Scout, Research (channel briefs, §5.22) |
| `youtube_micro` | YouTube micro | 48h (D60) | StockedUp, Trade Brigade, Arete Trading, Warrior Trading, IBD | Scout, Research (channel briefs, §5.22) |
| `retail_buzz` | Retail buzz | 24h | `retail_buzz` (Reddit via ApeWisdom + Stocktwits trending, 05:40, D58); `retail_sentiment` (Stocktwits per-ticker bull/bear, 05:45 + 12:30, E14.6; paused, D143) | trending tier (code), Scout (context only); Research reads only `retail_sentiment`, only with `personas.retail_sentiment_context` on |

**Reference data (D56)** is not a category: `ex_dividend`, `macro_calendar`, the
`earnings` calendar, the `finnhub.*` kinds and `iv.record` (`iv_daily`). Those jobs
declare `reference: true`, have no weight, are never Scalp-read, keep their own
`context_ttl`, and feed the Risk step (`steps.risk.reads`), the gate's earnings
blackout (`next_earnings()` on `raw_docs source='earnings'`) and the regime step
unchanged. The Tower Sources page lists them under one *Reference data* group after
the six categories. `unusual_options` was removed (D56): stored rows expire by TTL,
and `arc context show --kind unusual_options` still lists them until then.

- **Renames (D49, D56; aliases expired in E20.2, D85).** Config accepts only the
  current category names. `company`, `company_news`, `filings`, `calendar` and
  `options_data` fail config load as unknown categories (use `company_data` /
  `options_slow`). `macro_data` / `macro` fail with a pointer (the Fed feed is
  `market_news`, `macro_calendar` is reference data), and `video` fails with a pointer
  to the per-channel `category: youtube_macro | youtube_micro`. Stored rows that still
  say `company` / `filings` / `macro` / `video` are read through `normalize_category`
  (a `video` brief resolves by its channel slug; a stored `macro_data` story has no
  category). A change-log override on any removed key (old category keys, `uoa_*`,
  removed flags) is logged `control.override_unknown_key` and ignored.
- **Categories.** The top-level `categories:` block sets each category's `weight`
  (all 1 = equal) and freshness `max_age` (table above). Both are Slack-tunable:
  `!arc config set categories.<c>.weight 0-5` and `categories.<c>.max_age <minutes>`
  (30-10080, every category). A source's `weight` is its
  share *inside* its category, so a 4th market_news feed takes a quarter of
  market_news, and other categories don't move. YouTube channels split their own
  category the same way (2 macro channels = 1/2 each, 3 micro = 1/3 each).
- **Budget.** Each Scalp run reads `scalp_doc_budget` docs (default 120, Slack-tunable
  20-400), split equally across its two doc categories (`market_news`,
  `company_data`; D56 `funnel.scalp.doc_budget_split: equal`) that have fresh docs, then
  by source weight inside each category (weighted round-robin; a category or source
  with nothing left gives its share to the others). Newest first within a source.
  Docs over budget wait for the next run.
- **Freshness.** A doc older than its category's `max_age` (published time;
  `earnings` uses ingested time, `age_basis: ingested`) is never read: the Sweep
  closes it `raw_docs.scalp_status='skipped_stale'` with the run id, and the `rss` /
  `edgar` connectors don't store it at all (`ingest.skipped_stale count= source=`).
  Docs still inside their window but past the `raw_doc_ref` TTL (5d) are closed
  `skipped_budget`. Never deleted. `story` and `candidate` entries expire at
  min(1 session, freshest source's `max_age` + 2h).
- **Title filters (D55, E4.11).** An RSS feed may set `title_exclude` / `title_include`
  regex lists (case-insensitive, on the entry title). A filtered entry is stored
  already closed `raw_docs.scalp_status='filtered'` and never read; the next Sweep run
  claims it (`sweep_run_id`) and counts it once (`filtered` metric, a *Filtered* line on
  the Sweep card); the `rss` run reports `new_<feed>` / `filtered_<feed>` metrics and the
  Tower Sources page shows `N filtered (title)` per feed today. Seeking Alpha ships with
  three patterns for fund/ETF dividend declarations (~31% of its docs). Nasdaq (E14.2,
  D60) excludes foreign-market wraps and listicle/opinion titles (160 of 514 stored
  titles over 2026-10-06..08, 31%). The two press-release wires (E14.2) use
  `title_include` (results, guidance, M&A, FDA, offerings, buybacks, dividends) plus a
  `title_exclude` for earnings-date / conference-call notices, AGM poll results and
  law-firm alerts (live 2026-10-08: PR Newswire 3/20 kept, Business Wire Earnings
  5/63). The lists are edited in `config/routines.yaml` by PR only (not `!arc
  config`). Retired keys keep their label and category for old rows
  (`LEGACY_SOURCES`): `cnbc` (CNBC Economy, D55) and `cnbc_earnings` /
  `cnbc_business` (E14.2, replaced by `prnewswire` + `businesswire`).
- **EDGAR (E14.2, D60).** Forms 8-K, 10-Q, 10-K and their `/A` amendments (Form 4 is
  dropped: `finnhub.insider` covers insider trades). Each doc's `title` is
  `<form> <ticker> <items|period>` (`8-K NVDA Items 2.02, 9.01`, `10-Q NVDA period
  2026-07-26`, from the submissions `items` / `reportDate`). `text` drops `<style>`,
  `<script>`, `<head>`, the inline XBRL header and leaked CSS rule sets
  (`arc.ingest.edgar.clean_filing_text`). `tickers_hint` is the filer's ticker only
  (the CIK the filing was fetched for); no regex over the body.
- **Source mix.** The Sweep card groups it by category: `*Market news* 50% · 6
  read: WSJ 1 · Nasdaq 5 (10 over budget)`, with `(N stale)` per source.
- **Director.** Its prompt carries a code-built *Context by category* block: the 6
  headers in fixed order, each with a freshness line (`Market news: 14 stories,
  newest 22m`, `Options slow: vol_term 5h, options_daily 8h`, `YouTube macro: 1/2
  channels (missing: Bravos)`); an empty category reads `no fresh info`. Reference
  data is never listed there.
- **Typed-kind freshness (D49).** The category `max_age` also applies to typed
  context (vol_term, options_daily, channel_brief), measured from `valid_from`. An older
  entry is listed as `stale (age)`, e.g. `Options slow: no fresh info (vol_term stale
  (13h))`; a category with nothing fresh reads `no fresh info`. The context TTL is
  unchanged, so stale entries stay readable for audit and the Tower. A Director call
  recorded before D49 (no `categories` input) replays with the old 5-category block,
  and one recorded under D49 (`macro_data` / `options_data` in its `categories`
  input) with the D49 six-category block and unusual options, byte for byte
  (`arc journal replay`).
- **EDGAR.** `published_at` is the filing's `acceptanceDateTime` (filing date if
  absent). Filings older than the company window are skipped before download, and
  the cursor is the newest accession seen, so a filing re-listed on the feed (or the
  backlog of a newly added ticker) is never ingested.
- **Stories.** Near-duplicate headlines (Jaccard ≥ `sweep_story_threshold` within
  `sweep_story_window_hours`) are one story; EDGAR filings group by filer + form.
  Corroboration on a candidate = distinct *sources* behind its URLs, computed in code
  (`candidates.corroboration`); the LLM cannot raise it.
- **Two stages.** Stage 1 digests stories in batches of `sweep_batch_size` on the
  Sweep's (cheap) model; evidence quotes must appear verbatim in a doc, else dropped;
  a failed batch falls back to an extractive digest (headline + lead). Stage 2 reads
  the digests, `sweep_story_batch_size` (40) per Sweep call. Both stages'
  tokens/cost land in `scalp_batches`
  (`stage` = `digest` | `sweep`) and the run manifest.
- **Options and reference data** (free, no key; typed context kinds):

  | Job | Source | Kind | Category | When (ET) |
  |---|---|---|---|---|
  | `vol_term` | Cboe VIX9D/VIX/VIX3M/VVIX daily history; FRED `VIXCLS` / `VXVCLS` as backup for VIX and VIX3M | `vol_term` (contango/backwardation) | `options_slow` | 21:45 + 08:00 catch-up (§E32.4) |
  | `macro_calendar` | federalreserve.gov FOMC page + BLS CPI page + BLS release ICS + BEA release ICS + committed dates (§E32.3) | `macro_calendar` | reference | 05:45 |
  | `ex_dividend` | Alpaca corporate actions | `ex_dividend` per ticker | reference | 06:15 |
  | `earnings.robinhood` | Robinhood MCP `get_earnings_calendar` (needs the owner's Robinhood login) | `earnings_dates`, subject `market` | reference | 06:20 (E29.11, see "Earnings-date cross-check") |

  BLS rejects a User-Agent without a contact email (403): it is sent
  `ARC_EDGAR_USER_AGENT`, same as EDGAR. The self-computed unusual options detector
  (`unusual_options`, `uoa_*` settings) was removed in D56; `options_volume_daily`
  keeps its history rows but nothing writes them.

### 5.12 Close quote check (E6.2a) and the live execution test

Every close (monitor exits, Quant exits, the close leg of a swap) is priced
from quotes that must pass `close_quote_sanity` first; otherwise nothing is
proposed, no gate token is minted and no order is sent. The journal gets an
`exit:quote_unusable` row with every leg's bid/ask/sizes/quote time/spread, and
the next tick re-prices. The `close.quotes` log line carries the same evidence
on every close attempt (pass or fail), so a missed close can be diagnosed from
the logs.

| Check | Knob (`!arc config execution`) | Default |
|---|---|---|
| each leg's quote age, from the quote's own timestamp | `close_quote.max_age_seconds` | 60 s |
| gap between the legs' quote timestamps | `close_quote.max_skew_seconds` | 30 s |
| each leg's spread (passes if under either cap) | `close_quote.max_spread_pct` / `close_quote.max_spread_abs` | 10% / $0.10 |
| combo mid vs the same combo read off the expiry's strike curve | `close_quote.max_curve_dev` | $0.15/share |
| owner alert in #arc-investor after N failures in a row (defined risk) | `close_quote.alert_after` | 6 (30 min at the 5-min monitor) |

Why the curve check: the free `indicative` options feed (D7) is derived, not
OPRA. Its per-strike quotes are fresh and tight on every read but jitter by
$0.10–0.30 from read to read, so a vertical priced from one read can sit
entirely outside the market (the 2026-09-29 cleanup miss). The neighbouring
strikes smooth that out; a read that disagrees with them is skipped.

**Live execution test.** `tests/test_integration_execution.py` opens and closes a
real 1-lot SPY paper vertical **on the dedicated test account** (below). It is
opt-in, so `make check` and ordinary full suites never trade:

```
set -a; source ~/.hermes/.env; set +a
ARC_LIVE_EXEC_TESTS=1 .venv/bin/pytest tests/test_integration_execution.py -rA
```

It needs the test account's keys, `ARC_GATE_SECRET` and RTH (off-hours it skips; a skip is
not a pass). It skips without trading if the close's quotes are unusable before
the open. Cleanup retries the close once from fresh quotes; if that also fails
the test fails and names the legs to close by hand. Each run sends up to ~12
orders. Run one at a time: two concurrent runs
trade against each other (wash-trade rejects) and leave spreads open.

**Two paper accounts (E6.2c).** Integration tests never trade the production
paper account. On 2026-09-28/29 RTH test runs left 8 and 21 fills there with no
local record; the 16:30 reconcile halted production (`fill_unknown`) and the
next 09:30 chain was skipped both days.

| Account | Keys (`~/.hermes/.env`) | Used by |
|---|---|---|
| production paper | `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` | every `arc` command, the tick, the tower |
| test paper | `ALPACA_TEST_API_KEY` / `ALPACA_TEST_SECRET_KEY` | `tests/test_integration_alpaca.py`, `tests/test_integration_execution.py`, `.github/workflows/integration.yml` only |

- Nothing under `arc/` reads the `TEST_` keys (a unit test enforces it). The tests
  build the adapters with explicit keys (`AlpacaPaperBroker(api_key=…, secret_key=…)`).
- Without the `TEST_` keys the integration tests **skip**. If `ALPACA_TEST_API_KEY`
  equals `ALPACA_API_KEY` they **fail**: that is the accident this rule prevents.
- Every test order's `client_order_id` starts with `test.` (the tests' broker
  wrapper adds it; `arc.execution.submit()` never does). If one still lands on
  the production account, reconcile reports it as a `fill_test` notice (journal
  `reconcile:test_fill`, info line on the Broker reconcile card) and does **not** halt. A
  leg such an order left open is still `position_unattributed` and halts.
- The D32 order budget counts orders per account, so test runs no longer use
  the production account's daily budget.

Owner setup (once):

1. In the Alpaca dashboard (paper), open the account menu → *Open new paper
   account* (or use a second Alpaca login). Enable options trading (level 3) on it.
2. On that account, *API Keys* → *Generate*. Copy the key id and secret.
3. Add to `~/.hermes/.env` (never commit it):
   `ALPACA_TEST_API_KEY=<key id>` and `ALPACA_TEST_SECRET_KEY=<secret>`.
4. Add the same pair as repo secrets for the weekly workflow:
   `gh secret set ALPACA_TEST_API_KEY -R mohitgulla/Project-Arc` and
   `gh secret set ALPACA_TEST_SECRET_KEY -R mohitgulla/Project-Arc`. The old
   `ALPACA_API_KEY`/`ALPACA_SECRET_KEY` repo secrets are no longer read and can be deleted.
5. Check: `set -a; source ~/.hermes/.env; set +a; .venv/bin/pytest tests/test_integration_alpaca.py -rA`
   passes (not skipped), and the `account_id` the test sees is not the production one.

Close strays and resume after a reconcile halt:

1. See what reconcile found without raising another halt:
   `.venv/bin/arc reconcile --no-halt` (JSON: `mismatches`, `notices`).
2. List the day's orders with their client ids:
   `.venv/bin/python ~/.hermes/skills/software-development/project-arc-development/scripts/paper_account_audit.py --after <YYYY-MM-DD>T13:30:00Z`.
   `test.`/`arc2.` ids without a local record and legs no structure accounts
   for are the strays.
3. Close stray legs in the Alpaca dashboard (paper → Positions → Close), or
   cancel stray open orders there. Don't trade them closed through Arc.
4. Re-run `.venv/bin/arc reconcile --no-halt`. `position_*` mismatches must be
   gone. Today's untagged stray fills keep showing as `fill_unknown` for the
   rest of the ET day even after you close them (the fills happened); that is
   expected once every one is accounted for in step 2. `test.` fills appear only
   under `notices` and never block.
5. Resume: `!resume` in Slack, or `.venv/bin/arc resume --actor <owner Slack id>`.
   Check with `.venv/bin/arc halt-status` (exit 0 = not halted).

A ladder process died mid-order (E11.2, D72): the `broker.reattach` job adopts it
on the next 10-min tick and posts `Re-attached <ticker> <kind>: ladder pid N died at
step k; …`. To look or act now: `.venv/bin/arc reattach --dry-run` lists orphans
(run, pid, heartbeat age, open orders; no broker call, no writes);
`.venv/bin/arc reattach --json` adopts them (exit 0 clean, 1 if any ended
`unconfirmed` or errored → `reconcile.intraday` follows; 2 broker refused). A
`wedged` line means the ladder holds its lock but stopped beating; it gets one
SIGTERM after 10 min and is adopted on the following tick.

### 5.13 Portfolio-aware Director, idea dedupe, no-trade (E5.9, D33)

Before every entry chain the Director step runs three deterministic pieces
(no LLM, audit DB only), in this order:

1. **Market guard** (`arc/pipeline/market_guard.py`). VIX comes from the fresh
   `vol_term` context (E4.5), else `PipelineEnv.vix_quote` (fixtures:
   `arc/pipeline/fixtures/vix.json`). New opens are blocked, and the chain stops
   before any LLM call, when VIX ≥ `no_trade.vix_max`, the term structure is in
   backwardation (`no_trade.on_backwardation`), or SPY's regime is transitional:
   on a v2 entry the trend label has held fewer than `regime.guard_min_run`
   sessions or its z is within `regime.guard_min_margin_z` of a bull/bear
   threshold (D77, E17.2); entries without `run_length`/`margin_z` fall back to
   stickiness under `no_trade.transitional_min_confidence` (`regime_check: legacy`).
   The confirmation test **ships off**: the defaults (run 1, margin z 0.0) never
   block. The reference setting run 3 / margin z 0.10 (23.4 % of SPY sessions
   over 2 y) is what E17.3 measures; turn it on with `arc config set` only if
   trades opened on would-be-blocked days underperform.
   No VIX at all fails closed
   (`market_data_missing`) unless `no_trade.require_vix` is off. Exits never go
   through the guard: the positions chain keeps closing.
2. **Portfolio context** (`arc/pipeline/portfolio_context.py`, kind
   `portfolio_context`, subject `session`, 10 min TTL). Account, every open
   structure with its mark P&L, max loss, Greeks, sector
   (`config/sectors.yaml`; unmapped → `unknown`), expiry bucket and original
   thesis, plus aggregates (allocation by underlying/sector/stance/expiry, HHI,
   Greeks vs caps, flags, underlyings at the 10% cap). With an empty book the
   prompt is E5.7's plus one line; otherwise the rendered block (capped at
   `portfolio.context_max_positions`) is added and the Director must return a
   `portfolio_view`, a `portfolio_fit` per pick and `thesis_checks` per holding.
   Those go to `note` context (`portfolio_view`, `thesis_check` topics) and the
   journal; they never reach the gate.
3. **Idea dedupe** (`arc/pipeline/dedupe.py`). Fingerprint = ticker, stance,
   structure type, expiry ISO week, short-strike bucket (1% of spot). An idea
   is held while its fingerprint was executed (open, or closed within
   `dedupe.executed_cooldown` sessions), proposed (`dedupe.proposed_cooldown`)
   or owner-rejected (`dedupe.rejected_cooldown`). Windows double in the D32
   restrictive tier. A closed/proposed/rejected prior is re-admitted when spot
   moved ≥ `dedupe.reprice_move_pct` or the regime changed
   (`dedupe_override` journal row); an open structure is never overridden. The
   Director stage holds `ticker|stance` prefixes (listed to the Director as
   "recently suggested or held"); the propose stage checks the full fingerprint
   on the live spot. Migration 016 replaces the one-open-per-ticker-per-day
   index with `(chain_run_id, ticker)`; manual `arc propose` runs use
   `manual-<day>-<run_id>`.
   **Missed-open retry (D101, E24.2):** an approved open whose ladder ended
   `cancelled` with nothing filled for a no-fill reason (`no fill after N
   attempt(s)`, `order:stale_band`, `order:band_moved`) is `missed`. It is held
   (`dedupe:missed_wait`) for `dedupe.missed_retry_after` (default 30m, 5m–240m)
   after the ladder finished, then re-admitted at the Research and propose stages
   (`dedupe:missed_retry`) at most `dedupe.missed_retry_max` times per session
   (default 1, 0–3). Research gets a code-built line per due idea (`Retry: TSLA
   bearish put debit (missed 13:16 ET, 1/1)`, max 5) and must still rank it; Quant
   re-prices from fresh quotes and the gate decides again. Budget stops, submit
   failures and halts are not misses; a miss is never retried in a later session.
   The restrictive tier doubles the wait and halves the cap (1 → 0). Rollback:
   `!arc config set dedupe.missed_retry_max 0` (a miss is plain `proposed`).

An empty shortlist is an explicit outcome: the Director's `no_trade_reason`
(`no_fit | too_volatile | unclear | budget | portfolio_full`) is journalled as
`director_no_trade`, shown on the card as `[Director] No trade: …`, and the
chain stops (`stop_chain` in the run's metrics; no Quant/Risk calls).

Deterministic Director-stage drops, journalled per ticker: `dedupe_executed`
(the ticker is held in that stance), `drop_at_cap` (underlying at its max-loss
cap), `drop_concentration` (the Director says `adds_concentration` on a sector,
stance or underlying that is already flagged).

Knobs live under `!arc config dedupe | portfolio | no_trade`.

### 5.14 Two-speed routines: 30-min Scalp, 10-min trading loop (E5.8, D31/D36/D52; Scalp was Sweep until D56)

**What runs (ET, trading days).** `config/routines.yaml` declares it; nothing
fires without the `arc routines tick` cron (E5.3).

| job | cadence | what |
|---|---|---|
| `rss`, `edgar` | every 15m 06:00-20:00 | sources, at least as often as the Sweep |
| `scalp` | every 30m 06:30-20:00 (28 runs, D91; was 09:00-16:00 + a 22:00 `scalp.overnight`, dropped) | candidates from the last 30 min of sources; ttl 20m, no catch-up |
| `director` | every 10m 09:40-15:50 (38 slots, D52) | the trading loop: director → quant → risk → propose → execute; ttl 5m |
| `monitor` | every 10m 09:30-16:00 (40 slots, D52) | positions, Greeks, marks (D35) |

The `sweep.completed → director` trigger is gone: the loop picks a new candidate
up within one slot.

**Loop rules (deterministic, in the dispatcher / Director, not the LLM):**

- *No overlap.* A loop slot that finds the previous loop (or a Sweep holding the
  LLM lock) still running is recorded as `skipped` and never caught up. In one
  tick the loop runs before the Sweep (name order), so a Sweep can't starve it.
- *Deadline.* `loop.max_runtime` (7m, D61; was 4m). A step already running may finish; no
  later step starts (`timeout: loop exceeded 7m`). One Slack notice per day.
- *Parallel branches (D63, E13.21).* After `exits.mandatory` the exit branch
  (`quant.exit → risk.exit`) and the open branch (`quant.open → risk.open →
  quant.revise`) run side by side, each in its own thread on its own SQLite
  connection, and join before `quant.propose`. The deadline is shared; a failed
  step ends only its branch, then `quant.propose` does not run (as before). Proof:
  overlapping `started_at`/`finished_at` in `routine_runs`, `wall=…ms parallel` on the
  `[Routines]` reply, `loop_wall_ms` in the loop summary and the tick heartbeat. Serial
  fallback (log `routines.parallel_branches_serial`): a branch persona on a `local`
  model tier, or an in-memory store. Rollback: `loop.parallel_branches: []`.
- *Change-aware.* The Director digests its inputs (candidate ids, regime entries,
  positions, day-P&L bucket of `loop.pnl_bucket_pct` % equity, pending orders,
  budget tier, suppressed ideas). Same digest as the last full run and less than
  `loop.max_idle` (15m, D85; was 30m) since it → `no_change`: Director/Quant/Risk/Propose are
  skipped (no LLM call), `broker.execute` still runs (`on_no_change: run` in `steps:`)
  so pending approvals and ladders carry on. Journal row `loop_no_change`; the
  run manifest carries `loop_inputs` (digest). A manual `arc propose` never skips.
  E22.3 (D97): while any DTE sleeve has a free slot and some sleeve has had no open
  today, the bound is `loop.max_idle_with_free_slots` (20m) instead; such a forced
  full run is journaled `loop_forced_free_slots` with the free-slots line.
  Only a Director run that *completed* its evaluation advances the loop's
  `last_full_run`: a failed LLM call leaves the previous one in place, so the
  next slot evaluates in full again instead of being muted as `no_change`.

**Slack (D36).** Every loop slot posts one root line in #arc-investor:

```
✅ 2026-09-28 09:40ET • Portfolio: $101,234 • P&L: +$312 • Orders: 3/200 • BUY: SPY
_*HOOD bear put debit spread x2 filled at 6.75; it hedges the book.*_
⏳ … • PENDING: SPY          (card awaiting the owner)  /  WIP: SPY (ladder running)
✖ … • HOLD | HOLD (skip) | HOLD (timeout) | HOLD (skipped: previous loop running)
```

D65: under the status line, a bold-italic headline (`arc.routines.headline.loop_headline`):
ONE sentence, never longer than two lines (≤150 chars), `<main point>; <why>.`
The main point is an open fill (or pending / working / missed), else a close, else
why nothing traded; the why is Research's thesis, Risk's close reason, a close
stuck on wide quotes, or the market read. A second point that would overflow is
dropped rather than wrapped. It is rebuilt from the chain's journal with the root,
so a later fill or approval updates it. `HOLD (skip)` slots (inputs unchanged,
D31) get a fixed one-liner.

After the 16:30 `broker.reconcile`, a `:rolled_up_newspaper: Thu Oct 8 · Day Recap` reply
posts in the day's Session Notes thread with "Also send to #arc-investor" ticked
(`reply_broadcast`): the bold title, a blank line, then the headline. D109: the recap
headline may run to 300 chars (2× a loop headline) and keeps, in order, every point that
fits: the biggest closed P&L, the opposite extreme, the main blocker. No per-sleeve lines.

```
:rolled_up_newspaper: *Thu Oct 8 · Day Recap*

_*Red day: -$1,946 (-2.0%) on 2 opens and 5 closes; biggest hit META -$8,765; best win VST +$160; Net EV floor blocked 2 of 2 picks.*_
```

The thread under it, in order: `[Sweep] Context: N Candidates • run <stamp>`
(the candidate entries the Director read, with the Sweep run that wrote them),
`🧠 [Research]`, `🤺 [Quant]`, `🛡️ [Risk]`, the proposal card, `🏦 [Broker]` when a ladder
ran, and last a `[Routines] <chain> director=12ms … digest=…` code block. A
`no_change` loop gets only the `[Routines]` reply. The root is re-rendered from the DB
on approve / reject / expire and after the Broker's fill. `loop.post_hold_roots`
off drops the roots of skipped slots; `loop.slack_layout = day_thread` is the
rollback to the single day thread (cards and heartbeats as before D36).

**Knobs** (`!arc config loop`): `loop.max_idle` (5-240 m, riskier up),
`loop.max_idle_with_free_slots` (5-240 m, E22.3),
`loop.max_runtime` (1-8 m, hard ceiling 8; D61), `loop.pnl_bucket_pct`,
`loop.post_hold_roots`, `loop.slack_layout`. Cadences: `routines.sweep.cadence`,
`routines.director.cadence` as before.

**Check it:**

```
arc routines validate
arc routines tick --dry-run --since 2026-10-01T00:00-04:00 --now 2026-10-01T23:59-04:00 --step 5m --no-slack
#  planned: director ×75, sweep ×15, sweep.overnight ×1, monitor ×79, rss ×57 …
sqlite3 data/arc.db "select key, value from routine_state where key like 'loop%' order by key"
```

### 5.15 Asking why: journal explain / attribution / counterfactual (E9.3)

Three read-only views of the audit store answer "why was this decision made,
was it good in hindsight, what would have been better". They open the DB with
`mode=ro` + `PRAGMA query_only` (never create, migrate or write it; a missing
`--db` path exits 2 instead of creating an empty store). Point `--db` at a copy
(`sqlite3 data/arc.db ".backup /tmp/arc-copy.db"`) when you want to be sure.
Every command prints a short text summary; `--json` prints the full typed,
versioned document (what the Analyst's pre-run script E9.2 and the future D26
`!arc explain` read).

**Why was this decision made?** One document per proposal: the journal
decisions, every persona call of its chain (prompt sha256 + raw reply, model,
tokens), the gate verdict and violations (`token_present` only, the token is
never printed), the approval request + `approvals` row, the order/fill timeline
(`orders`, `order_events`, `fills`), the local position, the outcome row
(`realised_pnl`, `pnl_vs_ev`, `slippage_bps`, `hold_to_expiry_shadow_pnl`,
`exit_reason`) and any reviews. Proposals that never traded (open, rejected,
expired, gate-failed) get the same document with `outcome: null`.

```
arc journal explain de7880f035d2 --json          # proposal hash or unique prefix
arc journal explain run-5361867e7d304272 --json  # the propose run → its chain's proposals
arc journal explain chain-1e583f91cdda           # + chain decisions with no proposal
```

`status` is derived, most advanced fact first: outcome status → position
open/closed → `execution_<status>` → approval status → `gate_failed` → `proposed`.

**Did it pay, and where?** Realised P&L attribution over closed trades
(positions closed in the window, plus `outcomes` rows with no local position):

```
arc scorecard attribution --since 2026-09-01 --by kind,regime,persona_model --json
#  buckets: [{key: {kind: iron_condor, regime: risk_on, persona_model: director=…,quant=…,risk=…},
#             n, realised_pnl, win_rate, avg_pnl_vs_ev, slippage_realised_usd,
#             slippage_modelled_usd, n_slippage, low_sample: true}]
```

Dimensions: `kind` (structure), `regime` (Director regime at proposal time),
`persona_model` (the `persona=model` set of the chain's successful LLM calls),
`ticker`. Buckets with `n < 30` carry `low_sample: true`; the Analyst's
MIN-SAMPLE gate reads that flag rather than re-deriving it. Slippage is entry
slippage (fill − mid) summed over trades that have a modelled value, next to
the modelled `entry_slippage`. `arc journal scorecard` is still the weekly report.

**Which DTE sleeve pays? (E22.5, D97)**

```
arc scorecard sleeves [--since 2026-10-11] [--json]
#  short 10–35 DTE: opens 7 · closed n=4 · win 50% · mean +$12.00 · median … ·
#    mean net … · 90% CI [… , …] · verdict collect (not ready)
#    P&L/max loss … · days held … · costs … · entry slippage … · MAE … · MFE … · exits …
```

A trade's sleeve is derived from its **entry DTE** against the effective profile's
sleeves (never a stored field), so pre-D97 30–60 DTE trades count as `swing` and a
DTE that fits no sleeve shows as `other`. The keep/shrink rule is fixed in advance
and the view only reports it, it never changes config: read once a sleeve has ≥ 30
closed trades or 6 weeks have passed since the `store:epoch` (D80), whichever comes
first; `keep` if mean net P&L (realised − cost-model fees) ≥ 0, `shrink` (to 2 slots,
`profiles.cash_debit.sleeves.<s>.max_positions 2` by hand) if the mean < 0 and the
bootstrap 90% CI of the mean is entirely below 0, otherwise `collect`. The Tower has
the same split: a `Sleeve` filter (All · Short · Swing) on Trades and Performance
(`?sleeve=`), a Sleeves card and a Sleeve breakdown tab on Performance, and
`Short n/5 · Swing n/5` on the Overview Positions card, and the Analyst's
realised-vs-model tables split by sleeve. Slack shows no sleeve stats (D109: the Day
Recap's per-sleeve lines and the loop root's `Sleeves:` fact were dropped).

**What would have been better?**

```
arc journal counterfactual --since 2026-09-01 --json
```

- `closed`: each closed trade's realised P&L next to the D19 hold-to-expiry
  shadow (`pending` until the legs expire and a settlement is known) and the
  no-trade alternative ($0).
- `not_traded`: every rejected / expired / not-actionable / gate-failed open
  proposal, marked as if filled at its limit at the latest cached E7.1 EOD
  session (`--data-dir`, default `data/`; `n/a` when the history isn't cached).
- `alternatives`: Quant menu alternatives vs the chosen structure (per contract).

The `not_traded` and `alternatives` rows come from the same code as
`arc journal gaps` (which now prints a "proposals not traded" section too), so
the two never disagree.

### 5.16 Arc Analyst: weekly strategy review (E9.2)

An independent reviewer of the *strategy* (the Sentinel, D23, reviews the code).
Boundary: does the fix change a decision the system makes → Analyst; does it
change whether the system does what the spec says → Sentinel. The Sentinel's
lens 7 (strategy) is info-only: it cross-references the Analyst and never files
strategy cards (skill versioned in `hermes/sentinel/`, installed by
`hermes/sentinel/install.sh`; E9.4). The Analyst's artefacts are
versioned in `hermes/analyst/` and copied into its own Hermes profile
`arc-analyst` by `hermes/analyst/install.sh` (E9.4 does the profile and the start):

| Repo file | Installed as |
|---|---|
| `hermes/analyst/skills/arc-analyst/SKILL.md` | `~/.hermes/profiles/arc-analyst/skills/arc-analyst/SKILL.md` |
| `hermes/analyst/arc_analyst.py` | `~/.hermes/profiles/arc-analyst/scripts/arc_analyst.py` (cron pre-run gate) |
| `hermes/analyst/prompt.md` | the weekly cron prompt |
| `hermes/analyst/arc_analyst_verdict.py` | `~/.hermes/profiles/arc-analyst/scripts/arc_analyst_verdict.py` (verdict cron gate = `arc_analyst.py gate --mode verdict`) |
| `hermes/analyst/prompt_verdict.md` | the verdict cron prompt |

The cron `arc-analyst-weekly-audit` runs Sunday 14:00 PT (after the weekly scorecard)
on `anthropic/claude-fable-5.1` at `max` effort and delivers to #arc-analyst.
`install.sh` creates it **paused**; `install.sh --dry-run` prints every step. After a
re-install, resume it (`hermes -p arc-analyst cron resume <id>`): E9.4's start
condition is met.

E26.4 (D121): the cron `arc-analyst-verdict-check` runs daily 09:30 PT (same model and
delivery) and is created **active**. Its gate stays silent unless a BT holdout verdict
(research ledger) or an XP verdict file (`config/experiments/live/verdicts/XP-<n>.yaml`)
landed that no run has read; it runs at most once per ET day and never when the weekly
run is due within 24 h. The short run reads only those verdicts, posts ≤ 1,400 chars
top-level in #arc-analyst (the runner's message ts is not stored, so it can't thread),
and may add ≤ 1 XP + ≤ 1 BT proposal citing a verdict (`record RUN_DIR --mode verdict`).
`mark` on a verdict run marks only those verdicts as read; the weekly watermark is
untouched, and the weekly context shows the proposals with their age.

The pre-run gate needs no secret (no Alpaca key, no `ARC_GATE_SECRET`, no Slack
token; they are stripped from every command it runs). It:

1. copies `data/arc.db` with the SQLite backup API (live file opened `mode=ro`,
   only `backup()` is called on it) to `~/.hermes/profiles/arc-analyst/analyst/runs/<date>/arc-copy.db`;
2. prints `{"wakeAgent": false}` (no LLM run, nothing posted) unless the journal
   has ≥ 1 closed outcome **and** a closed outcome or a halt arrived since the
   last run;
3. otherwise runs the read-only views on the copy (`arc scorecard attribution`,
   `arc journal scorecard|gaps|counterfactual|show`, `arc config diff|history|show`),
   builds a realised-vs-model table (realised P&L vs EV, slippage bps vs the
   Quant's cost bps) by structure kind × regime, lists halts, the newest
   `docs/RESEARCH/*.md` and the A-id ledger, and prints it (≤ 30k chars).
   E21.3 (D86) adds the XP backlog (`xp_backlog.json`, P-ids, statuses synced
   from the registry by `proposal_ref`), arm capacity per area, the K=3
   sessions-needed grid (`arc experiment plan --k 3 --effects …`, D108), the open
   idea-seed leads, quick changes shipped since the last run, and strategy PRs
   merged since the last run with their `XP-advisory` lines (`gh pr list`).

```
python3 hermes/analyst/arc_analyst.py                         # the gate (ARC_ANALYST_DB / ARC_REPO to override)
python3 …/arc_analyst.py record RUN_DIR                       # validate findings.json → ledger (A-ids) + backlog (P-ids)
python3 …/arc_analyst.py check-report RUN_DIR/report.md       # ≤ 4,000 chars, all sections
python3 …/arc_analyst.py mark RUN_DIR                         # advance the watermark
python3 …/arc_analyst.py triage A-3 wontfix "why"             # owner: accepted|wontfix|fixed
python3 …/arc_analyst.py ship A-4 "note"                      # owner: quick change shipped → next run reviews it
python3 …/arc_analyst.py approve XP-4 "note" --approval slack:<ts>  # owner: proposals/XP-4.yaml → arc experiment adopt --id XP-4 (E21.4, D121)
python3 …/arc_analyst.py drop XP-5 "why"                      # owner (XP-5 stays a gap, never reused)
python3 …/arc_analyst.py reprioritise XP-5 "why" [--score X]  # owner: pin to the top / override value
python3 …/arc_analyst.py backlog                              # ranked backlog with each value formula
python3 …/arc_analyst.py reset                                # next run reviews unconditionally
```

`record` rejects findings that break the strategy gates (D86): a live-evidence
quick change or XP proposal from a bucket with fewer than 20 closed trades
(MIN-SAMPLE; a `BT-<n>` holdout study may back a proposal, never a quick
change), a proposal that is not control + exactly 3 treatments on one leaf set (D108;
an open 4-treatment backlog entry is flagged `needs_rewrite`, unranked and unapprovable
until re-proposed with 3),
carries an `id`, or whose `value_score` ≠ effect × share × p ÷ sessions, more
than 3 quick changes or 2 new proposals, a shipped quick change left
unreviewed, a backlog over 12 open entries, a `next_experiment` that is not a
ranked P-id (or `none: <why>`) or whose `next_slot` misses a blocking
experiment, a running experiment without `stop_advice`, or a missing status
line for any of the six standing themes. Obvious config flaws are allowed at
any N. Owner commands in the report thread: `create A-<n>`, `ship A-<n>`,
`comment A-<n>`, `wontfix A-<n> <why>`, `accept A-<n>`, `approve XP-<n>`,
`drop XP-<n> <why>`, `reprioritise XP-<n> <why>`, `rerun`.

### 5.17 Forward A/B experiment registry (E10.1, D44)

Pre-registration only: nothing here trades (the treatment runner is E10.2).
Specs live in `config/experiments/live/<id>.yaml`; defaults (alpha 0.05, power
0.8, 20/60 sessions, A/A 10 sessions) in `config/experiments.yaml`,
tunable as `experiments.*` (`!arc config experiments`). The treatment overlay uses
the same deep-merge format as the backtest overlays in `config/experiments/*.yaml`.

    arc experiment create --spec config/experiments/live/xp1_aa_k3.yaml --owner-approval XP-<n>
    arc experiment register XP-1 --owner-approval XP-<n>   # locks sha256(canonical spec); queued if the area is busy
    arc experiment show XP-1 [--json]
    arc experiment verify XP-1          # exit 1 when the stored spec no longer matches the lock
    arc experiment list [--status running]
    arc experiment stop XP-1 --reason owner --actor local

- After `register` the spec is locked (store check plus a DB trigger): a change
  needs a new id. The one exception (D122, E25.10) is the `analysis` block of a
  registered/running XP, owner only and audited:

      arc experiment amend-analysis XP-1 --covariates spy_ret --hac-lag 5 \
          --actor <owner id> --reason "#project-arc <thread ts>"

  It appends a new spec revision (`amends_revision` = the one it replaces; the DB
  trigger refuses any other diff) plus an `experiment_events` row with the status
  unchanged and `{amended: analysis, from, to, from_hash, to_hash,
  sessions_at_amend, owner_approval}`. The registration row and hash stay. `verify`
  then checks the chain registered hash → amendment(s) → current hash, recomputing
  every link; `show` prints the amendment, and reports carry `analysis_amended`.
  Back up the store first (`sqlite3 data/arc.db ".backup <scratch>/arc.db.bak"`).
- One `registered`/`running` experiment per area; the next
  queued one is registered when it stops.
- **Owner approval (D86, E21.2).** `create` and `register` refuse without
  `--owner-approval <ref>`: `XP-<n>` (an Analyst proposal the owner approved in
  #arc-analyst), `slack:<ts>` (the owner's message) or `owner:<note>`. The ref is stored
  in the event `detail` and shown by `arc experiment show`. The refusal names
  `arc experiment adopt` (E21.4), the normal path. Dev cards never create or register
  experiments.
- An `ab` experiment cannot start before an `aa` stopped with sigma recorded
  (E10.4), unless the owner overrides it (journaled `experiment:aa_override`).
- Every step writes a `decisions` row (stage `experiment`). `arm_id` on
  `run_manifests`, `proposals`, `decisions`, `outcomes`, `pnl_snapshots` and
  `executions` is NULL for control (all rows today).

### 5.18 Daily evaluation and verdict (E10.3, D44)

The `experiments.evaluate` routine (trading days 16:40 ET, after the 16:30 broker.reconcile
reconcile; deterministic, halt-exempt) evaluates every running experiment and
stores one `ExperimentReport` in the append-only `experiment_reports` table:

    arc experiment report XP-2 --db <db> [--json]      # computed now, read-only
    arc experiment report XP-2 --db <db> --stored      # latest stored report
    arc experiment evaluate [XP-2] --db <db> [--now ISO]   # what the routine does

- Series: `d_t = (treat_pnl_t − ctrl_pnl_t) / t0_equity` per session from each
  arm's EOD `pnl_snapshots`; control's legacy-book P&L (marks in control's
  `positions_snapshots` + close cash) is removed. Missing sessions are listed.
  The treatment arm is read on its **virtual** equity only
  (`details_json.virtual_equity`, = t0 equity at t0, written by the E10.2 arm
  reconcile); the experiment account's broker `equity` is never used, so a
  treatment row without `virtual_equity` counts as a missing session.
- Primary: always-valid mSPRT confidence sequence (normal mixture). σ is the
  A/A's when recorded, else the running sd inflated to its chi² upper bound
  (`experiments.stats.sigma_upper_q`). Win = lower bound > 0 after
  `min_sessions` **and** Sortino non-inferior (paired bootstrap CI vs margin).
- **Pre-registered SPY adjustment + HAC (E25.7, D119).** A spec may carry
  `analysis: {covariates: [spy_ret], hac_lag: 5}` (hash-locked; `arc experiment
  adopt` writes it into every new spec from `experiments.defaults.analysis`; an
  owner-written spec may omit it). With it, the primary is the intercept `a` of
  `d_t = a + b·SPY_ret_t` (OLS on the running data, n ≥ 3): **the daily edge on a
  flat-market day**. A treatment whose only gain is extra market beta (b > 0) in an
  up-tape is **not** a win; b̂ is in the report per pair (`primary.adjustment.beta`).
  Its σ is the residual sd × sqrt(f) × sqrt(1 + n·x̄²/Sxx), f = the Bartlett
  (Newey-West) long-run factor at lag L on the residual autocorrelations (bias-
  corrected, floored at 1 and at the AR(1)-implied value, so it only widens the CI).
  Below 2L+2 sessions f is the A/A's recorded f, else `experiments.stats.hac_max_factor`
  (4). The chi² `sigma_upper_q` inflation still applies to the plug-in residual sd.
  The mSPRT, Holm and MDE math run unchanged on (â, σ_LR). `primary_unadjusted` keeps
  the old iid number for transparency. x_t = SPY close-to-close (D117 partial first
  session: SPY at t0 → close), read from Alpaca daily bars on `data.alpaca_history_feed`
  by the 16:40 routine and **stored on the report** (`series[].spy_ret`), so
  `arc experiment report` reproduces it offline (`--spy alpaca` fetches days no
  stored report has). A day without a SPY return is listed in `covariate_missing`
  and **the verdict waits** (the daily Slack line says "Verdict on hold"); it never
  falls back to the unadjusted CI. A spec without `analysis` (XP-1) keeps the D44
  iid verdict; the report shows the adjusted + HAC numbers as descriptive fields and
  the A/A stop records raw, adjusted (`sigma_adj`) and long-run (`hac_factor`) σ plus
  the β spread, which an adjusted ab spec then uses (pre-D119 A/A stops: the running
  σ). The Sortino secondary, Ti − P lines and breakdowns stay unadjusted. Changing the
  method of a pre-registered spec is a PR + D# row, not a registry knob.
- ΔVIX covariate check (D120, E25.9; descriptive, never a verdict). Each report also
  persists `series[].vix_chg` = VIX close − the previous session's close (vol points,
  Cboe's free `VIX_History.csv`, fetched once per 16:40 tick; the D117 partial first
  session has none) and carries `covariate_check` per Ti − C pair and pooled in
  `calibration`: residual σ of SPY-only vs SPY + ΔVIX on the same sessions, the
  partial F of ΔVIX given SPY (divided by the primary's long-run factor f), b̂_vix ± SE,
  and the always-valid CI half-width at n = 20 for each (chi² bound on its own df, so
  the extra regressor's df loss is priced in). Read it with:

      arc experiment covariate-check XP-1 --db <db> [--spy stored|alpaca] [--vix stored|cboe] [--json]

  (read-only, stores nothing). It prints the pre-registered rule: add `vix_chg` to
  `experiments.defaults.analysis.covariates` only if, pooled, (1) partial-F p < 0.05,
  (2) the n = 20 half-width shrinks ≥ 10%, and (3) the 2-covariate type-I sim
  (`tests/test_experiment_covariate_check.py`, slow) holds; the flip is a separate
  owner-approved `D120:` PR. `vix_chg` is a legal `analysis.covariates` entry, so a
  spec may pre-register it (a missing ΔVIX day then holds that spec's verdict).
- No guardrail (harm) auto-stops (owner, 2026-10-03): only the primary and
  secondary metrics decide. Each arm's drawdown, worst day and order count are
  in the report for the owner, who stops an experiment by hand
  (`arc experiment stop XP-2 --reason harm --actor local`).
- `max_sessions` without a win → stop(futility); for an A/A that is the normal
  end and records σ (unlocks ab starts). An A/A whose CI excludes 0 → stop(invalid).
- Breakdowns by regime / structure kind are reported, never decision inputs.

**Approve → register → owner start (E21.4, D86; D112).** After the owner approves a
proposal, everything up to `registered` is automatic; the **start is manual**:

    arc experiment adopt XP-4 --id XP-4 --proposal <XP-4.yaml | xp_backlog.json> \
        --owner-approval slack:<ts> --db <db> [--dry-run] [--no-pr] [--no-slack] [--json]
    arc experiment verdict XP-11 [--dry-run]     # retry / preview a verdict PR

- **adopt** (the Analyst's `approve XP-<n>` runs it on the live store): with `--id XP-<n>`
  (D121) it registers under the proposal's reserved id and refuses one already taken in the
  DB, the committed specs or `origin/main` (the Analyst then re-reserves); without `--id`
  it picks the next free `XP-<n>` across the same places. It fills the defaults from
  `config/experiments.yaml` and validates the spec. It must be `ab` with exactly 3
  treatments (D108; any other count is refused, never trimmed), overlays that validate,
  and arms (control + 3) that fit `max_parallel_arms`. A v2- or v3-shaped proposal is
  always written as spec v3 (`spec_version: 3`, `arms.control: {overlay: {}}`), so control
  runs as the flat-start arm `XP-<n>:control`. Then it runs
  `create` + `register` with `proposal_ref: XP-<n>`, which leaves the experiment
  `registered`, or `queued` with the reason. It commits
  `config/experiments/live/xp<n>_<slug>.yaml` on branch `xp/<n>` through a PR with
  `gh pr merge --auto --squash`, and posts one #arc-investor line ("XP-4 registered,
  control + 3 treatments, area entries, owner to start after the spec PR merges:
  `arc experiment start XP-4`" or "… queued behind XP-2"; the proposal is named in
  brackets only when it differs from the registered id).
  Re-running for the same proposal only retries what is missing, such as a failed PR.
- **Owner start (D112; the 09:05 `experiments.autostart` routine and its
  `experiments.autostart.*` knobs are removed).** A `registered` experiment waits for
  the owner. The adopt Slack line, the spec PR body and the Analyst's `approve` reply
  name the command (`owner to start after the spec PR merges: arc experiment start XP-<n>`).
  Start it before the 09:40 loop, once the spec PR is merged and the A/A calibration
  verdict is committed:

      arc experiment start XP-<n> --dry-run   # each arm's plan, nothing written
      arc experiment start XP-<n>             # t0: arm stores, capacity checks, running

  `start` keeps its own checks (A/A sigma unless `--aa-override`, arm stores,
  `max_parallel_arms`, shared account flat / `shared_capacity_frac`). When a stop frees
  the area, the next queued experiment becomes `registered` and waits for the owner the
  same way.
- **Verdict file for every outcome:** after each evaluation, `experiments.evaluate`
  opens an auto-merging PR (branch `xp/<n>-verdict`) with
  `config/experiments/live/verdicts/XP-<n>.yaml` for every concluded experiment that
  does not have one yet. That covers its own stops and the owner's `arc experiment
  stop`. The verdict is `win` (+ `winner: t<k>`), `loss` (harm), `futility`, `stopped`
  (owner) or `invalid`, with the stored `report_hash`. The file unlocks the spec's
  leaves (§5.20). The store's queue promotion has already made the next queued
  experiment `registered` for the owner to start (D112). A verdict already on main
  (hand-committed) is never overwritten. A failed publish raises a notice, and the
  next day retries it. A `win` appears in the Analyst's context as the "promote XP-<n>
  winner t<k>" lead.

### 5.19 Arm runner (E10.2, D44)

The treatment arm is the same trading loop on its own paper account
(`ALPACA_EXP_*`) and its own store (`experiments.runner.arms` in
`config/experiments.yaml`; N arms is configuration, e.g. a paper shadow control).

    arc experiment start XP-1 --db data/arc.db           # t0 (live: arm account must be flat)
    arc experiment start XP-1 --fixtures --arm-dir <scratch> --db <scratch>.db
    arc experiment pair <control chain id> --db <db> [--fixtures --fixture-set bullish]
    arc experiment arms-tick --db data/arc.db           # what the live tick spawns
    arc experiment arm-tick XP-1:treatment --db data/arc.db   # one arm (arms-tick spawns these)

- t0: each arm store gets a one-row `arm_identity` and a virtual account opened
  at control's equity (broker equity for live, the fixture account offline);
  control's open structures are the legacy book, their max loss is reserved in
  the arm until each closes on control. The arm account must have no positions
  or open orders: close them in the Alpaca dashboard (no auto-flatten).
- Spec v3 (E25.1, D108): `control` is its own arm `XP-<n>:control` (runner arm
  `control` in `config/experiments.yaml`, store `data/arc-exp-<id>-control.db`) that
  runs production's config (empty overlay) on the shared `ALPACA_EXP_*` account next
  to t1..tK. Every v3 arm (control included) starts **flat** at production's t0
  equity: no `legacy_hold` rows. Production's open structures at t0 are recorded
  as the start book (`running.production_book`, `start --json` `production_book`),
  for reporting only. Control's fork step is the earliest fork among the
  treatments (`ArmPlan.fork_step`). The shipped runner is `account_mode: shared`
  with a `t` treatments template plus the `control` arm; v1/v2 specs never run the
  control arm (their control is production) and keep the legacy-book reservation.
  A K=3 v3 experiment is 4 arms: `max_parallel_arms` and the shared capacity check
  (4 × t0 equity ≤ account equity × `shared_capacity_frac`) count control.
- v3 reports (E25.3, D108): `arc experiment report|evaluate` on a spec v3 writes
  `report_version: 3` with `reference: control` for any K. Verdicts are Ti vs the
  control arm (its `virtual_equity`, nothing subtracted), mSPRT per pair with Holm
  across the K control pairs, in an A/B and an A/A alike (a v3 A/A is `invalid`
  when any Ti vs C is rejected; Ti vs Tj stays descriptive). The `production` panel
  follows the pair table and is descriptive only (never a verdict, stop or
  promotion input). Per session it shows P P&L, the start book's P&L, P ex start
  book, C P&L, `d_p_c = start_book + residual` (fractions of t0), the P/C
  open-structure counts and `ramped` (trailing 5-session median of C's open count
  ≥ P's, sticky). It also tracks the start book to its last close and gives each
  arm − P CI on the `total`, `ex_start_book` and `post_ramp` bases. Verdict files
  of a v3 carry `reference: control`. v1/v2 reports are byte-unchanged.
- Regime panel (E25.5, D108 (c)): every v3 production-panel session carries
  `regime` (the SPY `regime` context entry valid at that session's close: trend,
  vol state, run length / margin z, `transitional` at the E17.2 reference run 3 /
  margin z 0.10; `null` = no entry) and control's `c_deployed` (held max-loss
  capital / its virtual equity); the panel carries `regime_at_start`.
  `arc experiment regime-panel [--json] [--db …]` (opens the store `mode=ro`, never
  creates or migrates it) pools the latest v3 report of every XP (running and
  concluded) by `trend`, `vol`, `trend_vol` and `transitional`: n sessions, the XPs,
  mean + 95% normal CI of `d_p_c`, `residual` and each `XP-<n>:<ti>` − C (plus `all`).
  Untagged sessions go to `unknown` (counted, never dropped); buckets with n < 10 are
  marked `thin`. It also lists each XP's start (t0, regime at start, cum P − C /
  residual) and control's ramp curve (open structures, deployed %) by session index,
  averaged per regime at start. With no v3 report it prints `no v3 sessions yet`.
  Descriptive only: no verdict, stop or promotion path imports it. The weekly
  Analyst gets it as the `## Regime panel` context section (`regime-panel.log`).
- The arm sizes and gates from its virtual account (`VirtualBroker`): equity
  moves only with its own fills/marks, buying power = min(broker, virtual −
  legacy), and under a cash profile only settled cash (T+1) counts. Under a margin
  profile (D129) the arm's options buying power is that figure less the collateral
  its own open structures hold (credit spreads: width × 100; debit spreads: 0, the
  debit already left cash), logged as `collateral` on `experiments.virtual_account`.
  Control's account profile (D128: margin by default; day-trade limit, D32 budget)
  applies unchanged.
- Shared inputs: Sweep/sources run once, in control. The arm reuses control's
  steps before the fork step (the first step its overlay changes; never later
  than `propose`) and replays control's market tape (`market_tape`). Every arm
  manifest carries `paired_chain_run_id`, `fork_step`, `arm_id`, `git_sha`.
- Reference tables (E10.2e, D106): before the arm's first forked step, and before
  its own jobs on each arm tick, `arc.experiments.reference.sync_reference_tables`
  upserts control's `betas` and `iv_daily`/`iv_skips` (`day <=` the chain's ET date)
  and the earnings calendar's `raw_docs` (ingested by the chain time) into the arm
  store, keyed by each table's primary key, so the β$Δ cap, IV rank and earnings
  guard read what control read. `arm_pairs.reason` ends `…, N reference rows`; a
  repeat sync writes 0. `ARM_REFERENCE_TABLES` / `ARM_OWN_TABLES` classify every
  table the arm's code reads (`tests/test_experiment_reference_sync.py` fails on a
  new unlisted one).
- Own book (E10.2b, D75): while the arm holds any open structure of its own, its
  paired chain forks at `research` (its own Research call, own `exit_watchlist`
  and exit cases); `arm_pairs.reason` then reads `forked at research (own book:
  N open; plan exits.mandatory) …`. With an empty book it reuses control's
  Research as before.
- After each live control tick, `arc routines tick` spawns `arc experiment
  arms-tick` detached, only while an experiment runs.
- Parallel arms (E15.4, D69): `arms-tick` holds `experiment-arms` only while it
  plans (tape prune, book invariant, account checks), then runs each arm as its own
  `arc experiment arm-tick XP-<n>:<arm>` process, at most
  `experiments.runner.max_parallel_arms` at once. Each child holds its own lock
  `experiment-arms:<arm>` (`data/locks/experiment-arms_XP-<n>_<arm>.lock`), reads
  control `mode=ro`, syncs control's context itself and runs its loop with the
  same `loop.max_runtime` deadline as control. A still-running arm skips its next
  slot (`skipped: previous arm tick running`); a slow arm never blocks another.
  The D39 `_llm` lock (local tiers only) stays in control's lock dir, shared by
  every arm, so local runs stay serialised; remote routes run concurrently.
  `arms-tick` waits at most 2 × `loop.max_runtime` + 5 min per child, then
  reports the arm `failed` (the child keeps its lock until it ends).
- The `arms-tick` report gives each arm `status` (`ok | skipped | failed`),
  `started_at`, `finished_at`, `wall_ms`, plus `wall_ms` / `arms_wall_ms_max` for
  the tick. Each arms tick records an `arms_tick` heartbeat on control; the
  routines `tick` heartbeat carries the latest `arms_wall_ms_max`. Check it:

      sqlite3 "file:data/arc.db?mode=ro" "select at, status, json_extract(detail,'$.arms_wall_ms_max') from heartbeats where component='arms_tick' order by at desc limit 5"
- Evaluation reads arm rows through `arc.experiments.paired.paired_view`: arm
  stores ATTACHed read-only, `arm_id` projected per store. Nothing is copied
  into the control store (D32 counts and Tower stay control-only).
- Fill ledger (E10.2c): a leg fill is keyed `order:symbol:cumulative qty` and
  books only the increment over what the ledger already holds for that leg, so a
  re-fetch (Alpaca's mleg leg `filled_at` drifts by µs between calls) books
  nothing and a partial → full fill totals the full fill. Arm stores booked
  before the fix can hold a fill twice; repair them (append-only `adjust` rows,
  restated EOD `pnl_snapshots`, then a fresh stored report in control):

      arc experiment repair-ledger XP-10 --db <control> --dry-run   # print, write nothing
      arc experiment repair-ledger XP-10 --db <control> [--arm-db <arm store>]

  `--arm-db` defaults to the stores control recorded at t0. Rehearse on
  `.backup` copies first (repoint `routine_state experiment_arm:<arm>` in the
  control copy, or pass `--arm-db`); a live run needs the owner's ok.
- Shared account (E15.2, D69; `experiments.runner.account_mode: shared`): every
  treatment arm trades on the one `ALPACA_EXP_*` account. At t0 each arm gets a
  1-char base62 arm code (`arm_identity.arm_code`, migration 037), unique among
  the account's running arms and stopped arms that still hold contracts; a
  stopped, flat arm's code is reused, and t0 fails when none is free (62 codes).
  Arm orders go out as `arc2.<code>.<token>.s<k>` (`arc.execution.submission`;
  the gate verifies the id with the code stripped; control's ids carry none).
- The arm's ledger is booked from the account's activities, not `fills()`:
  FILL (an mleg leg's id maps to its parent order's tag) → `act:<id>`; FEE →
  `fee:<id>`, joined to its fill when Alpaca links one, else split over the ET
  day's contracts per arm to the cent; OPEXP/OPASN/OPEXC → `evt:<id>`, split by
  the arms holding the contract, with the paired OPTRD share leg. Positions and
  equity are the arm's own ledger marked at the broker's prices.
- Book invariant (each arms tick, once per account, before any arm runs, and in
  each arm's `broker.reconcile`): the arms' net contracts per symbol equal the
  broker's; broker cash − cash at the first arm's t0 equals the arms' flows
  within the fees Alpaca has accrued but not posted (≤ $0.05/contract on days
  with no FEE row yet) + 1¢ per fee row; every order since t0 carries a live arm
  tag (smoke ids `arc-…`/`test.` are exempt). A one-arm qty drift halts that
  arm; anything account-wide (untagged order/fill, cash, a symbol no single arm
  explains) halts every running arm on the account. Halt reason
  `book_invariant: …`, journal `reconcile:book_invariant`, one `[Ops]` notice
  per arm; after fixing the cause, the owner resumes the arm with
  `ARC_DB_PATH=<arm store> arc resume --actor <owner>`.
- Book epoch (E15.11, D135): "t0" above is the account's current *epoch*, which
  starts at the latest arm t0 with no earlier arm still running (broker-flat by
  the t0 rules). Arms stopped before it, their stale ledgers and the owner's
  `owner-flatten-*` orders between experiments are out of the check, and their
  arm codes are free again. Owner manual orders *during* an experiment still
  halt every arm, so flatten only between experiments, after `arc experiment stop`.
- Arm candidate rows (E15.11): every `candidate` context entry copied into an arm
  (shared-context sync or `_reuse_upstream`) brings its `candidates` row, or is
  re-pointed at the arm's own row for that ticker/day, so `quant.propose`'s
  `proposals.candidate_id` FK always resolves.

### 5.20 Strategy-lane CI check: locked leaves + XP advisory (E21.1, D86; was E10.7 / D44)

Every pull request runs the `strategy-lane` CI job (`scripts/strategy_lane_check.py`;
paths in `config/strategy_lane.yaml`). It is deterministic: `git diff` between the
merge base and the PR head plus a YAML leaf diff, no network beyond reading the PR
body, no LLM.

**Dev changes ship on, to every arm (D86).** A strategy change (entries, exits,
ranking, sizing, prompts, strategy config) lands in the shared binary/config, so
control and every treatment arm get it alike. Cards and PRs never draft experiment
specs and never add default-off flags just so an XP can flip them; experiments come
from the weekly Analyst and enter `config/experiments/live/` only through
`arc experiment adopt` (E21.4) after the owner approves.

**The one hard rule: locked leaves.** An *open* experiment is a spec in
`config/experiments/live/` with no verdict file in `verdicts/` on the base branch. Every
leaf its treatment overlays set (v1 `arms.treatment`, v2 `arms.treatments.t<k>`) is
locked: the PR fails if it adds, changes or removes that leaf in `config/<stem>.yaml`
(any overlay stem, `routines.yaml` included). The one way through is that
experiment's **promotion**:

    Experiment: XP-<n>

plus a committed `config/experiments/live/verdicts/XP-<n>.yaml` (`experiment_id`,
`verdict: win`, `report_hash` from `arc experiment show XP-<n> --json`, and
`winner: t<k>` for a multi-treatment run; a verdict without `winner` means `t1`), and
every changed value must equal arm `t<k>`'s overlay value. Removing a locked value is
never a promotion. Once any verdict file is on main the leaves unlock. A spec the PR
adds locks nothing yet; a PR that deletes an open spec (retiring a never-registered
draft) unlocks its leaves with a warning that arc-sentinel audits.

**Advisory (never fails).** A PR is *strategy lane* when it touches a strategy path:
`arc/exits/`, `arc/scanner/`, `arc/sizing.py`, the pipeline selection/ranking modules
(`arc/pipeline/steps.py`, `research_pool.py`, `dedupe.py`, `portfolio_context.py`),
persona prompts (`arc/personas/builders.py`, `entry_window.py`,
`hermes/skills/arc-*/SKILL.md`), `config/{exits,ranking,account_profiles,universe,costs}.yaml`
and the lane config itself. Gate and safety code (`arc/gate/`, `arc/budget/`,
`market_guard.py`, execution, reconcile, halts) is not. Such a PR gets a job summary
and a PR annotation listing the strategy files and config leaves it changes, and its
body should carry one line:

    XP-advisory: none
    XP-advisory: <why this change might deserve an experiment>

A missing line is a warning only. The Analyst and arc-sentinel read these lines (a
`none` on a PR that obviously changes trading behaviour is a Sentinel info finding).

Old lane lines (`Flag:`, `Lane: fast — …`, `Experiment:`) are still accepted and
ignored, except `Experiment:` on a promotion. The E10.7 `Flag:` default-off rule, the
promotion-stem rule and the D78 owner waivers are gone (D86).

**Card and PR conventions (D86, E21.2).** Every dev card that changes strategy ships
its behaviour on and carries the `XP-advisory:` line in its PR body; infra/process
cards may use `Lane: fast — <reason>` instead. Cards never add files to
`config/experiments/live/`, never run `arc experiment create|register` (both need
`--owner-approval`), and never add a default-off flag just so an experiment can flip
it. An idea worth testing goes in the `XP-advisory:` line; the weekly Analyst turns
leads (those lines, plus `hermes/analyst/idea_seed.yaml`, which holds the retired
dev drafts) into `XP-<n>` proposals with 3 treatments (D108).

- `arc experiment report XP-<n>` lists the strategy-path commits that landed since the
  experiment's t0 under "Changes shipped to all arms during this run" (local
  `git log`, read-only): context for reading the verdict, not a validity failure.
- The job reads the PR body at run time: after fixing the body, re-run the
  `strategy-lane` job (`gh run rerun <id> --failed`); no new push is needed.
- Local dry run: `.venv/bin/python scripts/strategy_lane_check.py --base origin/main
  --head HEAD --body-file <body.md>` (exit 0 pass, 1 fail, 2 config error).

### 5.21 A/A calibration run XP-1: runbook for E10.8 (E10.4, D44)

> **D108 (E25.1):** the shipped runner is `account_mode: shared` with a `t`
> treatments template and a `control` arm. A new A/A is a spec v3 (control + t1–t3,
> empty overlays, every arm flat on `ALPACA_EXP_*`; E15.9). Since the D111 registry
> reset (2026-10-13) XP-1 *is* that K=3 A/A: `config/experiments/live/xp1_aa_k3.yaml`,
> run in-session under card E15.9. The text below is the historical v1 runbook; the
> v1 spec it describes now lives as a test fixture
> (`tests/fixtures/experiments/xp1_aa_baseline.yaml`), and the dry run still uses it
> with a dedicated-mode copy of the config.

The v1 A/A (`tests/fixtures/experiments/xp1_aa_baseline.yaml`) runs the production config on
both paper accounts (empty overlay on both arms) for `experiments.aa_sessions` (10)
sessions. It measures sigma of the paired daily difference d_t, the achievable MDE at
20/40/60 sessions, the slippage and fill-rate gap between the two accounts and the
LLM-divergence rate. alpha 0.05 and min 20 / max 60 sessions are owner policy (D44)
and are not changed by the A/A. The report template is
`docs/RESEARCH/experiments/XP-1-aa.md` (header "pending live run (E15.9)").

Dry run (scratch stores, fixtures, no broker, no orders), any time:

    .venv/bin/python scripts/xp1_aa_dry_run.py --dir <empty scratch dir> [--inject-usd 150]

`--inject-usd` gives the treatment a fake daily edge: the run must end `invalid`.

**Pre-checks (all must hold; E10.2a's RTH evidence must be done first):**

1. Experiment account flat. `arc experiment start` refuses otherwise
   (`live_flat_check`: no positions and no open orders on `ALPACA_EXP_*`). Close or
   cancel anything in the Alpaca dashboard; there is no auto-flatten.
2. Control's legacy book holds at most 2 structures:

       sqlite3 -readonly data/arc.db "select count(*) from open_structures where status='open'"

   Every open structure becomes legacy at t0: excluded from both arms, with its
   max loss reserved in the arm until it closes on control. More than 2 means
   waiting for closes.
3. Halts clear: `.venv/bin/arc halt-status` prints `trading allowed` (exit 0).
4. No experiment running in area `other`: `arc experiment list --db data/arc.db`.
5. `experiments.runner.enabled` is `true` (`!arc config experiments`) and the
   routines tick cron is installed (`hermes cron list`).

**Start** (spec v3: any time before the 16:00 ET close counts that day, partially if after the open, D117; v1/v2: before the 09:30 ET open, else the first session is the next day):

    arc experiment create --spec config/experiments/live/xp1_aa_k3.yaml --owner-approval slack:<ts> --db data/arc.db
    arc experiment register XP-1 --owner-approval slack:<ts> --db data/arc.db
    arc experiment start XP-1 --db data/arc.db

`start` reads control's broker equity as t0 equity, creates
`data/arc-exp-XP-1.db` and opens the arm's virtual account. From the next tick on,
the tick spawns `arc experiment arms-tick` after every control loop chain.

**Reading the daily status (D108, E25.6).** After the 16:40 ET `experiments.evaluate`
routine, the #arc-investor day thread gets one status per running experiment (also
sent to the channel):

    *:microscope: [XP-30] Day 14/40*

    T2 leads control by +0.05%/day (p 1.00 Holm); T1 and T3 within noise after 14 sessions.

The per-arm lines below are on the Tower's Experiments page (Slack shows only the
title and headline, owner 2026-10-16):

    T1 − C • P&L ∆ +0.03%/day (p 1.00 Holm) • Sortino ∆ +1.62 (p 0.04)
    T2 − C • P&L ∆ +0.05%/day (p 1.00 Holm) • Sortino ∆ +2.91 (p 0.07)
    T3 − C • P&L ∆ +0.01%/day (p 1.00 Holm) • Sortino ∆ +0.48 (p 0.19)

- `Day N/max`: paired sessions so far (every arm has an EOD snapshot) over the spec's
  max. A session an arm missed is skipped and listed under `missing` in the report.
- The headline (bold italic in Slack, up to 300 chars like the Day Recap, D109) says
  where the treatments stand: decided arms first, else the arm with the largest gap,
  then the rest.
- `Ti − C`: treatment minus the flat control arm (spec v3). `P&L ∆` is the mean of
  d_t, % of t0 equity per day, with its always-valid p, Holm-adjusted across the K
  treatments. On an A/A it should hover around 0 with a large p. A v1/v2 report
  reads `T1 − P` (its reference series was production).
- Production (P − C = start book + residual, Ti − P) is on the Tower's Experiments
  page and the stop card, never in the daily status.
- A stop card posts when the verdict changes: `Futility` after 10 sessions is the
  normal end and records sigma (it unlocks A/B starts); `Invalid` (CI excludes 0)
  means the harness is broken: the arms differ when they should not. Investigate
  the pairing (`arm_pairs`, manifests) before any A/B.
- The full report: `arc experiment report XP-1 --db data/arc.db` (computed now) or
  `--stored` (the 16:40 one). Tower: Experiments page.

**Stop by hand** (any time, e.g. arm trouble):

    arc experiment stop XP-1 --reason owner --actor local --db data/arc.db --note "<why>"

The tick stops spawning arms-tick once no experiment is running. To pause the arms
without stopping the experiment: `!arc set experiments.runner.enabled false`.

**Write the report** after the stop (futility or invalid):

    arc experiment report XP-1 --db data/arc.db --stored --format md \
      --out docs/RESEARCH/experiments/XP-1-aa.md

and commit it (replaces the template's dry-run example).

### 5.22 YouTube channel briefs: one 02:00 ET run, five channels (E4.6, D45; categories E4.9, D49)

**What runs.** `youtube.briefs` in `config/routines.yaml`, 02:00 ET (23:00 PT the evening before) on
trading days, background lane, holds the LLM lock, `ttl: 3h` (a missed night is
skipped after 05:00, never caught up). Every channel declares its category
(`youtube_macro` or `youtube_micro`, required; the job has no `category:`).
Channels, in config order:

| slug | channel | category | notes |
|---|---|---|---|
| `stockedup` | StockedUp `UC-m6zNItyoDk5lSykDlhE4Q` | `youtube_micro` | Shorts skipped |
| `fxevolution` | FX Evolution `UCvJZEG5x-DVYZKTz--pS39w` | `youtube_macro` | `Live Stream` titles excluded |
| `tradebrigade` | Trade Brigade `UCYKtr6GfycBqQJf32tbQSbQ` | `youtube_micro` | 50-77 min videos: `max_audio_minutes: 90` |
| `arete` | Arete Trading `UCTeFsS-bP0XEt3NBMjfW2cA` | `youtube_micro` | `^PREMARKET LIVE` clips excluded, `max_videos: 10` |
| `bravos` | Bravos Research `UCOHxDwCcOzBaLkeTazanwcw` | `youtube_macro` | macro-thesis channel (`horizon: multi_week`); about 2 long-form uploads a week (15 from 2026-08-09 to 10-03), 10-22 min, published about 15:00-18:00 ET, so the 48 h lookback (D60) finds a video on most mornings. Paid-package pitch stripped by `sponsor_patterns` |
| `warrior` | Warrior Trading `UCBayuhgYpKNbhJxfExYkPfA` | `youtube_micro` | D60: one 10-25 min small-cap momentum recap per weekday about 09:40 ET (+ Sunday watch list); `/streams` lives excluded; Warrior Pro / trial pitch stripped. Most names fail the liquidity screen (expected) |
| `ibd` | Investor's Business Daily `UC5fZv7bPcF5j2RsfO-9OiLA` | `youtube_micro` | D60: `include_streams: true`: the daily *Stock Market Today* (20-25 min, about 17:00 ET) is a post-live stream on `/streams`; `/videos` adds interviews. `MarketSurge` / `How To ` titles excluded |

**Per channel (deterministic, in code):**
1. Flat-list the newest `max_videos` uploads (with `include_streams`, `/streams` too,
   D60). A listing failure (yt-dlp missing, timeout, non-zero exit) is an **error**:
   the summary shows `✗` and a notice posts.
2. Drop live/upcoming streams (finished `post_live` streams are kept with
   `include_streams`), Shorts (≤ 60 s or `/shorts/`) and `title_exclude` matches; take
   the newest remaining video published in the last `lookback` (48 h, D60) across both
   listings.
3. None → **no brief** (`– (no video 48h)`): no info, not a neutral vote.
   If the newest video is pending (no captions yet, audio cap) or fails, the channel's
   older brief stays active (`StockedUp ✓ (older brief 31h; newer pending: …)`):
   a newer video never blanks a channel.
4. Transcript: captions first, audio fallback; one caption breaker and one audio
   budget (`yt_max_audio_per_slot`, default 5, D60) for the whole run, so a 429 on one
   channel sends the rest to audio instead of starting four cooldowns.
5. The transcript is stored as a `raw_docs` row (`source_key youtube.<slug>`) and
   closed `scalp_status='brief_only'`: **the 30-min Sweep never reads video**.
6. The channel profile (`arc/ingest/channels/<slug>/profile.yaml` + `GUIDELINES.md`)
   extracts a `ChannelBrief`; every item needs a verbatim quote, and sponsor/promo
   reads are stripped first. The brief expires 48 h after its **video was published**
   (D60; the context entry's `valid_from` is the publish time) and supersedes the
   channel's previous `channel_brief` entry.

**What the Director sees.** A code-built block per YouTube category: `YouTube macro
briefs: 1/2 channels: FX Evolution (13h) (missing: Bravos)` and `YouTube micro briefs:
5/5 channels: StockedUp (31h), …` (D60: each present brief's age),
each followed by agreement per (ticker, stance) counted over distinct channels
*inside that category* (the category's channel count is the denominator), then
each brief. Each YouTube category is one equal voice among the six; its channels
split it (`trust_weight: 0.5` each); free text never feeds the gate.
A new brief changes the loop's input digest, so the next Director slot runs in full.

**Adding a channel.** One `channels:` entry (slug, `UC…` id or a channel URL,
label, `category: youtube_macro | youtube_micro`, optional `title_exclude` /
`max_videos` / `max_audio_minutes` / `skip_shorts`) plus
`arc/ingest/channels/<slug>/` with `profile.yaml`, `GUIDELINES.md` and fixtures.
No code change; `tests/test_youtube_briefs.py` checks that every configured slug
has a profile.

**Run it by hand** (scratch DB, never `data/arc.db`):

```
.venv/bin/arc routines run youtube.briefs --db ~/.hermes/cache/scratch/yt.db \
  --no-slack --lock-dir ~/.hermes/cache/scratch/yt-lock
sqlite3 ~/.hermes/cache/scratch/yt.db \
  "select channel_slug, video_id, status, expires_at from channel_briefs"
```

The run's manifest metrics carry one record per channel (`outcome`, excluded
videos with reasons, video id/title/published, transcript source, items kept and
dropped by reason, model, tokens, wall time, error).

### 5.23 Finnhub per-ticker context (E4.8, D46)

**What runs.** Four background-lane jobs on the free key `ARC_FINNHUB_API_KEY`
(`~/.hermes/.env`). Each writes one typed context kind per ticker. They are never raw docs, so
they never use the Sweep's D30 budget, and the gate never reads them (import-linter contract):

| Job | Endpoint | Kind (TTL) | When (ET) |
|---|---|---|---|
| `finnhub.insider` | `/stock/insider-transactions` | `insider_activity` (2d) | 06:30 trading days |
| `finnhub.recs` | `/stock/recommendation` | `analyst_recs` (8d) | Mon 06:40 |
| `finnhub.fundamentals` | `/stock/metric?metric=all` (trimmed) | `fundamentals` (8d) | Mon 06:50 |
| `finnhub.earnings_history` | `/stock/earnings` | `earnings_history` (8d) | 07:00 trading days |

`finnhub.earnings_history` fetches the whole scope on Mondays, and on any run once the
last full run is 7 or more days old (`full_every_days`). On other days it fetches only
tickers whose earnings date in the calendar docs was 1–3 days ago.

**One budget for the key.** Every Finnhub caller shares `finnhub_calls_per_minute`
(55 of the key's 60/min), the earnings calendar included. A sliding window kept in
`routine_state[finnhub:calls]` enforces it across processes. A job that has to wait
logs `finnhub.rate_wait wait_s=…`.

**Scope (D51, E12.4).** Open-structure underlyings → live `candidate` subjects → core
→ momentum → discovery (today's active list by tier), with ETFs skipped: the names
being traded get context first. It is capped at `finnhub_max_tickers` (50) in that
order, and the cap logs `finnhub.scope_capped dropped=…`. 50 tickers × 3 jobs fit the
shared 55/min budget (the jobs run 10 min apart). The job option `tickers` replaces
the tier part of the scope and `max_tickers` the cap, per job in YAML.

**Outcomes** follow the E4.1d earnings rules:

- no key → `skipped no_api_key`, with one notice per day
- HTTP 403 → `failed forbidden`, meaning a free endpoint went paid, so it fails loudly
- HTTP 429 after one retry → `failed rate_limited`
- more than half the tickers failed → `failed`
- fewer than half failed → `ok`, with `metrics.failed_tickers`

The paid endpoints are never called: economic calendar, dividends, chains, candles,
price target, up/downgrades and social sentiment.

**Run one by hand** (scratch DB):

```
.venv/bin/arc routines run finnhub.insider --db ~/.hermes/cache/scratch/fh.db \
  --no-slack --lock-dir ~/.hermes/cache/scratch/fh-lock
sqlite3 ~/.hermes/cache/scratch/fh.db \
  "select kind, subject, payload from context_entries where status='active'"
```

### 5.24 Finnhub facts in the persona prompts (E4.8a, D46, D44)

The four kinds above reach the Sweep and the Director only when the switch is on:

    finnhub_context:                    # config/strategy.yaml (E20.3)
      enabled: on                       # key personas.finnhub_context; off | on

On is the shipped default since D85 (owner decision, D44 waived; the XP-2 draft was
retired). Off is the rollback: both prompts are byte-identical to the pre-E4.8a prompts
(golden hashes in `tests/test_finnhub_persona_context.py`) and the D31 no-change
digest is unchanged. `!arc set personas.finnhub_context off` rolls it back without a
PR (a safer change, applied at once).

On, the prompt gets a `Ticker facts (Finnhub, code-built)` block: one line per ticker,
at most `finnhub_context.max_chars_per_ticker` (300) characters, whole parts dropped
in order to fit:

    AAPL: EPS surprise -0.9/+1.1/+4.2/+4.5% (3 beat/1 miss) [1d] | insider 90d net +$2.4M, cluster buy [1d] | analysts net -4 m/m, 64% bullish of 53 [1d] | beta 1.21, 5% off 52w high, …

- **Which tickers:** the Sweep gets the tickers its story digests in each batch name
  (first `sweep_max_tickers`, 8); the Director gets its candidates, highest confidence
  first (first `director_max_tickers`, 10).
- **Missing or stale parts are omitted**, never zero-filled: an expired context entry
  is not in the snapshot, and a part whose fetch date (`as_of`) is older than
  `finnhub_context.max_age_days.<kind>` is dropped. `[Nd]` is the data's age.
- 52-week distances need the ticker's `regime` entry (`last_close`); without one they
  are left out. The market-cap bucket uses `finnhub_context.cap_buckets_musd`.
- **D31 digest:** with the switch on, the loop digest adds `<kind>:<ticker>@<as_of>`
  for the Director's tickers, so a re-fetch of the same day's data is no change and
  a weekly refresh is one.
- The gate never sees any of it, and `Candidate` gains no field.

### 5.25 Director diversification: strict | relaxed (E12.5, D51, D44)

    director_diversification:                     # config/strategy.yaml (E20.3)
      mode: relaxed                               # key personas.director_diversification; strict | relaxed

`relaxed` is the shipped default since D85 (owner decision, D44 waived; the XP-3 draft
was retired). `strict` (the rollback) is the E5.9 behaviour: the prompt and the Director
rules are byte-identical to the pre-E12.5 ones (golden hashes in
`tests/test_director_diversification.py`), and the prompt input `diversification` is
not recorded, so `arc journal replay` of older calls is unchanged. `relaxed`:

- **Prompt:** a held name's correlation or a shared industry is not, by itself, a
  reason to exclude; two same-industry names may both rank when each has its own
  catalyst, and the thesis says how the second differs. `adds_concentration` is for
  an add that would push a sector past its flagged level. `portfolio_fit` stays.
- **Deterministic drop** (`_portfolio_filter`): an `adds_concentration` pick drops
  only when its sector is flagged **and** the book (plus picks already kept this
  run) holds `director_diversification.max_names_per_industry` (2) names in its
  industry (`config/sectors.yaml` `industries:`; an unmapped name counts by sector).
  Stance skew alone no longer drops. A pick on an already-held ticker still drops.
- **Flag thresholds:** `director_diversification.relaxed` sector 0.55 / stance 0.85 /
  expiry 0.70 (strict `portfolio.*_max_pct` 0.40 / 0.75 / 0.60; relaxed never goes
  below the strict value).

Unchanged in both modes: the gate's per-underlying cap (D116 tiers), the
8-position max, the Greek caps, the D33 idea dedupe, and Risk's advisory
`concentration_warning`. Roll back with `!arc config
personas.director_diversification strict` (safer, applied at once).

### 5.26 IV history: `iv_daily`, `iv.record`, backfill, Option Strategist (E4.12, D55)

**Spot.** Every spot used for pricing comes from `arc.data.base.market_spot`: the
quote mid when both sides are > 0 and the spread is at most `spot_max_spread_pct`
(5 %), else today's daily close (a wide quote), else the last close (one-sided, e.g.
after hours `ask=0`, which used to halve TSLA to 171 and read 77 % IV). A quote
stamped after the session close (16:00 ET, 13:00 on early-close days) uses
today's daily close whenever that bar exists (D102: the closing book can leave a stale
far bid behind; QQQ 2026-10-12 16:00 quoted 727.10 / 746.09 and read 736.60 vs a
746.04 close). The monitor's SPY/QQQ benchmark marks use a 0.5 % spread cap
(`BENCHMARK_MAX_SPREAD_PCT`) instead of 5 %. No spot at
all fails closed for entries (`NoSpotError` / `LookupError` / `PortfolioError`);
exits still price at mids without Greeks. `arc chains` prints `spot … (mid|last_close)`.

**Table.** `iv_daily(ticker, day, source)` holds one 30-DTE constant-maturity ATM IV
per row (decimal). Sources:

| source | written by | use |
|---|---|---|
| `alpaca_cm30` | `iv.record` (15:50 ET, retries 16:00 and 16:10, trading days), `arc chains --record-iv`, `arc iv import-csv` | our series (preferred per day) |
| `alpaca_backfill` | `arc iv backfill` | our series where no forward row exists |
| `optionstrategist` | `arc iv import-optionstrategist` (by hand) | cross-check + labelled fallback percentile only, never in the series |

Skipped backfill days sit in `iv_skips` with a reason (re-runs skip them; delete the
rows to retry). IV rank/percentile need `iv_min_obs_rank` (120) observations over the
252-day lookback; below that the regime context shows `iv_percentile_ext` with its
`iv_percentile_ext_source` (`optionstrategist@<date>`, at most `iv_ext_max_age_days` 8
old). IV is context only: `arc.gate` may not import `arc.iv` (import-linter).

**Daily record + [Ops] alert.** `iv.record` (background lane, `writes: []`) records
SPY, QQQ, IWM, the job's list, open underlyings and candidates, and checks SPY, QQQ and
up to `iv_crosscheck_max_names` (5) names against Robinhood's IV for the same
at-the-money contracts (E2.5c; Cboe's `iv30` answers 403 since 2026-11-20). A gap over
`iv_crosscheck_max_pts` (3 vol pts) flags the row; the monitor's `iv_crosscheck`
check opens one `[Ops]` alert (degraded, nothing halted) and resolves it on the
next recorded day within the threshold. A day on which no sampled name got a reference
IV alerts too. The run summary lists `ours/Robinhood` per name.

**Backfill (owner-approved one-off on the live DB; rehearse on a copy first).**

    sqlite3 data/arc.db ".backup /tmp/arc-iv.db"
    .venv/bin/arc iv backfill --tickers watch --since 2024-03-01 --db /tmp/arc-iv.db
    .venv/bin/arc iv backfill --tickers watch --since 2024-03-01        # live, resumable

`watch` = today's watch list + open underlyings + SPY/QQQ/IWM. Per day: the underlying
close, the expiries bracketing 30 DTE (nearest traded within six per side), the
nearest strike to the close whose call and put both traded (within 3 %), BS inversion
of the two closes (`scanner_risk_free_rate`, `iv_dividend_yields` for ETFs),
total-variance interpolation to 30 DTE. Requests share the
`routine_state[alpaca_data:calls]` budget (`alpaca_data_calls_per_minute`, 150).
About 25 s and 110 requests per ticker-year. Bars are last trades, not mids, and
not simultaneous with the stock close: about ±2 vol pts of daily noise.

**Pre-market top-up: `iv.backfill` (E16.1, D76; retimed by D81).** The active list
churns daily (Discovery / Trending), so the one-off backfill goes stale. `iv.backfill`
(07:15 ET, trading days, background lane, `ttl: 2h`) runs once the day's active list is
final (`symbols` 05:30, `universe.trending` 05:50, `universe.momentum` and the Scout
06:00, Scout catch-up until 07:00), so a name new to the list has IV rank from its first
session. A missed slot still runs until 09:15 and, with the 900 s runtime cap, is done
before the 09:40 research loop; later it is skipped for the day. It runs the same
backfill on the names still short of IV rank:

- candidates: open underlyings, then today's active list in order, then SPY/QQQ/IWM;
- short: fewer than `iv_min_obs_rank` (120) days in our series (`alpaca_cm30` or
  `alpaca_backfill`) over the last 252 sessions;
- not retried: a short name whose every missing day already has an `iv_skips` row
  (counted as `exhausted` in the summary; delete its skips to retry);
- SPY, QQQ and IWM are also picked when any of those sessions has no value, however many
  days they have (§E32.4);
- at most `iv_backfill.max_tickers_per_run` (10) names; no new name starts after
  `iv_backfill.max_runtime_s` (900 s); the next run resumes (per-day rows);
- range `iv_backfill.since` (2024-03-01) .. the previous session; requests share
  the `alpaca_data:calls` budget with every other Alpaca data job.

Run summary: `n tickers filled, n days added, n skipped (reasons), n still short`
(plus `deferred` / `exhausted` counts); a quiet morning says `no short names`. No Slack
post unless every picked name errors (the run fails → the usual `[Ops]` path).
Knobs: `!arc config set iv_backfill.max_tickers_per_run|max_runtime_s`; `since` by PR.

    .venv/bin/arc routines run iv.backfill --db <scratch> --no-slack   # rehearse

**Option Strategist (ad hoc, internal use only — D55).** McMillan's free weekly file
(Saturdays). Never scheduled, never redistributed or quoted outside Arc.

    .venv/bin/arc iv import-optionstrategist [--file saved.html] [--db …]
    .venv/bin/arc iv validate [--tickers watch|all|A,B] [--no-hv] [--db …]
    .venv/bin/arc iv status [--db …]

`validate` compares on the latest OS date: our iv30 vs OS `cur_iv`, our 252-obs
percentile vs OS percentile (plus ours over OS's own `Days` window), our HV20 vs OS
`hv20`, with the E4.12 pass bar. OS `cur_iv` is McMillan's composite implied vol,
not a 30-day ATM constant maturity: compare our forward rows with Cboe `iv30`
(same definition) for method checks; OS is the level/percentile sanity check.

## 6. Local Models (E8.4)

Placeholder — populated by card E8.4 when the 128 GB Mac Studio arrives.
See PLAN.md §2.4 for target: Scalp (cheap tier) routed
locally via llama.cpp or omlx server; that is a `tiers.cheap.model` edit in
`config/llm_routing.yaml` once Hermes has a local provider.

---

## 7. Green main (E1.1b)

Main must stay green. On 2026-09-29 it was red from 17:34 to 18:49Z while three PRs
(#59, #60, #61) merged on top of it, because a test stamped rows with the wall clock
and nothing stopped a merge onto a red main.

### 5.27 Quant <-> Risk open path (E13.9, D56; always on since E13.15)

The open chain's steps are `quant.open` -> `risk.open` -> [`quant.revise`] ->
`quant.propose` -> `broker.execute`. The pre-E13.9 names (`quant`, `risk`, `propose`)
and the D56 job aliases (`investor`, `auditor`, `execute`, `investor.exits`) no longer
resolve since E13.15; `arc.journal.legacy` still maps stored `routine_runs.job` rows.
`personas.research.chain: auto` resolves to the fixed `AUTO_CHAINS` entry (§5.32).

- Risk gives each structure a verdict (`accept` / `revise` with a `revise_request` /
  `reject`). Rejects never reach a proposal (journal `risk_reject`). When any verdict
  is `revise`, one `quant.revise` round re-chooses from the same scanner menu or keeps
  the first structure (`quant_revised` / `quant_kept`); its `structures` entry
  (`revision_of` = the review id) supersedes the first. Risk does not run again; the
  gate and approval do. The Slack Risk card shows verdict chips and the Quant card a
  `[Quant (revised)]` header. `quant.propose` rows in the journal are `persona='quant'`.
- **Cost guard:** `steps.quant.revise.min_remaining_s: 90`. The dispatcher skips any
  loop step whose `min_remaining_s` exceeds the `loop.max_runtime` budget left
  (`step_skipped_deadline`); later steps still run. `quant.revise` also skips itself
  (chain continues) with nothing to revise, and on a no-change loop slot.
- E13.15 removed the `personas.quant_risk_loop` switch (and `scalp_options_tape`,
  `scout_feed`, `research_idea_pool`, `research_compact_prompt`, `exit_path`): each is
  on. A leftover key in `config/routines.yaml` is ignored with a log; `!arc set` on one
  answers `unknown key`, and a stored override for one is skipped as orphaned.

### 5.28 Cboe options data: `options_daily` + `vix_futures` (E13.5, D56)

Two `options_slow` sources (`feed: scout`) write typed context, subject `market`,
never raw docs and never gate inputs. Code: `arc/ingest/cboe_daily.py`; recorded
fixtures: `arc/ingest/fixtures/cboe/` (session 2026-10-05).

| Job | Endpoint (free, no key, D3) | Kind |
|---|---|---|
| `options_daily` | `https://cdn.cboe.com/data/us/options/market_statistics/daily/<YYYY-MM-DD>_daily_options` (JSON) | `options_daily`: P/C ratio x6 (total, index, ETP, equity, VIX, SPX+SPXW) with call/put volume, plus call/put/total OI and volume per product |
| `vix_futures` | `https://www.cboe.com/us/futures/market_statistics/settlement/csv?dt=<YYYY-MM-DD>` (CSV) | `vx_curve`: VX monthlies then weeklies (`weekly: true`), front / second / back monthly settle, `slope_1_2_pct`, `shape` |

- **Session read:** a slot at/after 16:30 ET on a session reads that session; earlier
  slots read the previous session (`arc.utils.calendar.completed_session`).
- **Schedule:** `["23:00", "08:00"]` trading days (D96: catch-up was 08:15) (E14.2, D60: was 18:30, which was
  always before the publish), `catch_up: {until_written: "<kind>:{day}"}`. Any slot
  whose session already has an entry (payload `as_of`) is planned `skip-written`
  (`already written: options_daily for 2026-10-05`), so 08:00 runs only when the
  evening slot did not write. Not published (CDN 403/404, empty body, or a
  header-only CSV) = `skipped` at 23:00, `failed` at 08:00. The 06:00 Scout reads
  the previous evening's 23:00 write; an 08:00 catch-up lands after the Scout, so it
  only serves Research and the Scalp that day. `vol_term` uses the same per-session
  catch-up at 21:45 / 08:00 (§E32.4).
- **Shape:** `flat` when `|slope_1_2_pct| < options_slow.vx_flat_band` (0.5, tunable
  0-10, Risk none); else `contango` / `backwardation`. Weeklies never set front /
  second / back.
- **Measured publish time** (CDN `Last-Modified` of `_daily_options`, 2026-10-06):
  21:08-22:50 ET over 8 sessions (09-24 21:34, 09-25 21:34, 09-28 21:43, 09-29 21:47,
  09-30 21:39, 10-01 21:14, 10-02 22:50, 10-05 21:08). Today's file is a 403 until
  then and the VX CSV is header-only. So the old 18:30 slot always skipped and the
  08:15 catch-up wrote the previous session; E14.2 moved the evening slot to 23:00
  (after the latest measured publish, 22:50). To re-measure, set
  `options_slow.publish_probe_minutes` (0-60, measurement only, not runtime-tunable):
  an evening run then re-probes once a minute and records `probe_wait_s`.
- **Terms:** Cboe market statistics are published for personal, non-commercial use.
  Arc stores them for its own decisions and shows them only on internal surfaces
  (Slack workspace, Tailscale-only Tower); no redistribution or republication.
- E13.15 removed the `put_call` job and kind (its d51 readers are gone). `vol_term`
  (VIX index closes) stays as `market_guard`'s VIX source.
- Check: `arc routines run options_daily --db <scratch> --now <date>T23:00-04:00
  --no-slack`, then `arc context show --db <scratch> --kind options_daily --latest`.

### 5.29 Options tape: `options_fast` (E13.6, D56; sources changed by E2.5c)

**E2.5c (2026-12-24):** Cboe's delayed-quote JSON (`/api/global/delayed_quotes/`) has
answered 403 since 2026-11-20. `chain_snapshot` now comes from Alpaca (whole chain:
quotes, IV, today's volume, on the shared Alpaca data budget) with Robinhood open interest
for its near-ATM strikes. `index_vols` is retired: no permitted source has the intraday
VIX complex, so the tape has no VIX line and is fresh when any ticker snapshot is.
`exchange_volume` still comes from Cboe. A part that writes nothing for a full session
raises the `source_parts` alert (§ Data source alerts).

One `options_fast` source (`feed: scalp`, every 30m 09:00-16:00 ET on trading days,
`lane: background`, `ttl: 20m`) with two isolated parts. Code:
`arc/ingest/cboe_fast.py` (seeded from the archived E4.13 `options_tape.py`);
fixtures: `arc/ingest/fixtures/cboe/` (`_VIX*.json`, `NVDA.json`, `symbol_data_opt.csv`,
captured 2026-10-06 ~10:50 ET). Context data only, never a gate input.

| Part | Endpoint (free, no key, D3; UA `Mozilla/5.0 (Project Arc)`) | Kind (subject) |
|---|---|---|
| Chain snapshot | Alpaca option chain + Robinhood `get_option_quotes` (OI), one ticker at a time, `pace_s` 0.2 | `chain_snapshot` (ticker): session call/put volume, P/C, nearest expiry in the entry DTE window, 3 strikes nearest spot (call + put top of book, sizes, IV, OI), ATM spread/OI |
| Exchange volume | `https://www.cboe.com/us/options/market_statistics/symbol_data/csv/?mkt=<opt\|cone\|ctwo\|exo>` (default `[opt]`) | `exchange_volume` (`market`): per-underlying volume / matched / routed on Cboe's own book, active names + top 10 others (max 60 rows) |

- **Scope:** active list (D51/D56) ∪ open underlyings, active first, capped at
  `max_tickers` (50; runtime-tunable 1-60, `arc config set
  sources.options_fast.max_tickers <n>`). Measured 2026-10-06 11:17 ET: 50 chains +
  6 quotes + the `opt` CSV in 45 s (~0.7 s per chain + 0.2 s pacing), in the background lane.
- **Skips per ticker** land in `metrics.tickers_skipped`: `spot_missing`,
  `no_expiry_in_window`, `fetch_error:<Exception>`. A part with no output is in
  `metrics.failed_parts`; the run is `ok` while at least one part wrote and fails only
  when both failed (0 chains, every CSV down).
- **Size guard:** `options_fast.max_csv_bytes` (20 MB; never tunable) caps one
  `symbol_data` download (the `opt` CSV was ~1.7 MB on 2026-10-06).
- **Freshness:** the Scalp's tape treats any part older than the `options_fast`
  category `max_age` (30m) as stale; nothing fresh → `Options tape: no fresh options
  tape (…)`, never a failure. The Scalp reads the tape only from E13.10.
- **Not called:** the BZX book (`/json/bzx/book/<T>`) and `futures/VX.json` answer
  403; depth is the per-contract top of book from the chain.
- **Terms:** Cboe delayed quotes and market statistics are for personal,
  non-commercial use. Arc stores them for its own decisions and shows them only on
  internal surfaces; no redistribution.
- `exchange_volume` is Tower/Ops visibility only: not a Scout input and not a
  discovery source (D56 owner decision 1). `vol_term` stays `market_guard`'s VIX source.
- Check: `arc routines run options_fast --db <scratch> --now <today>T15:30-04:00
  --no-slack`, `arc context show --db <scratch> --kind chain_snapshot --subject NVDA
  --latest`, then `python -m arc.ingest.cboe_fast --tape --db <scratch>` (read-only)
  prints the rendered tape.

### 5.30 Research inputs: idea pool + compact prompt (E13.8, D56/D53/D54)

    funnel: {research: {max_scout_only_ideas: 20}}

Always on since E13.15 (the `research_idea_pool` / `research_compact_prompt` switches
are gone). `arc journal replay` of a pre-cutover call still rebuilds the full prompt
byte for byte (`tests/test_research_prompt_compact.py` pins the E12.5 golden).

- **Idea pool:** one pool of Scalp + Scout candidates, one line per ticker, built by
  code (`arc/pipeline/research_pool.py`): feeds from the candidate's sources
  (`youtube:<slug>` = Scout), origins = distinct sources + channels, `agree` /
  `disagree` / `single` against the Scout read's call, confidence = max over feeds.
  Scout-only ideas past `max_scout_only_ideas` are journaled `over_scout_only_cap`.
  `not_a_candidate` drops only a ticker outside the pool. The Research card shows
  `Pool: n (scalp a · scout b · both c)`; the `shortlist` (v4) keeps `pool_counts`.
- **Compact prompt:** one line per pool ticker and per regime, the Scout read
  (≤ 2,500 chars), category counts with ≤ 3 headlines each, D30 data and notes as
  lines, today's E5.9 portfolio block; no raw candidate/story/brief JSON and no
  per-exclusion reasons. Budget: `research_prompt_max_chars` (80,000, settings only)
  minus 7,200 reserved for the E13.17 exit block. Over it: headlines go first, then
  the pool is cut to its top 40 by confidence (journaled `over_prompt_budget`); a
  prompt still over logs `research.prompt_over_budget`. On the 2026-10-06 snapshot the
  compact prompt was ~35k chars against 175k for the old full one.

### 5.31 Research-managed exits I: exit watchlist + exit cases (E13.17, D56)

Always on since E13.15 (the `personas.exit_path` switch is gone; `quant.exits`,
`risk.reallocate` and the `risk_swap` prompt were deleted).

- Each Research loop with open positions adds an "Open positions (exit watch)" block
  (one position line + one code-built facts line per structure, ≤ 600 chars each,
  `exit_block_max_chars_per_position`) and asks for an `exit_watchlist` instead of
  `thesis_checks`. Code drops unknown ids, keeps one item per structure, takes the ticker
  from the book and journals `exit:watch_hold` / `exit:watch_review` /
  `exit:watch_missing`. The reviews Research saw are written as `position_review`.
- `quant.exit` builds one `exit_case` per position with a trigger (Research `review`, a
  discretionary signal, or a D19 swap pairing) — never for stop / DTE exit / expiry or a
  pending exit (`exit:case_skipped`) — at most `quant_exit_max_cases` (8), ≤ 900 chars
  each, and asks Quant hold | close. A missing judgement or a failed call holds. The
  `🤺 [Quant] Exit cases` card lists ticker · trigger · remaining EV hold/managed ·
  close-now net, then `*Recommendation:*` and the rationale (E13.13). The close path is
  §5.32.

Check: `arc context show --kind exit_watchlist --latest` / `--kind exit_case`;
`arc journal show` (stage `exit`).

### 5.32 Research-managed exits II: Risk exit review + close path (E13.18, D56, D44)

Exits run **before** opens in the 10-min Research chain (`AUTO_CHAINS`, fixed since
E13.15):

    research → exits.mandatory → quant.exit → risk.exit → quant.open → risk.open → [quant.revise] → quant.propose → broker.execute
    positions.evaluate (:20/:50) → exits.mandatory → broker.execute     # marks + mandatory floor only

- **Mandatory floor (`exits.mandatory`, no LLM):** stop, DTE exit and expiry close
  deterministically through `propose_close` (gate `closing=True`, band, approval). One
  attempt per structure per ET day; nothing while an exit is pending or under a halt.
  The `loop.max_runtime` deadline never skips it. The market guard never stops the
  chain (it blocks opens, never exits). `MANDATORY_KINDS` is code.
- **`risk.exit`:** one Risk call on this chain's exit cases (≤ 500 chars each, plus the
  D53 portfolio block and the hold streaks) → `close | hold` + reason code
  (`thesis_broken`, `ev_exhausted`, `risk_event`, `capacity`, `concentration` /
  `thesis_intact`, `ev_remaining`, `costs_exceed_gain`, `await_eod_marks`). Writes
  `risk_exit_review` (subject `session`, 30 m). No cases → skipped, no LLM call. A
  missing verdict holds (`no verdict: held (fail closed)`); a failed call writes the
  review with `unavailable: true` (journal `exit:review_unavailable`).
- **`quant.propose` close branch:** Risk `close` → `propose_close` with the verdict on
  the proposal (`proposal.v3 exit_review`, context only, never hashed;
  `exit:research_review`, or the signal's own code when one fired). A `capacity` close
  on a D19 swap case opens the swap `closing`; the open leg follows the fill
  (`_advance_swaps`, every loop). Risk `hold` → `exit:hold_reviewed`, no action.
- **Hold limit:** a hold on a discretionary signal (profit target, time-adjusted
  target, EV floor) is honoured `exit_review_max_consecutive_holds` times (3, 1–10,
  `!arc config exit_review_max_consecutive_holds 4`); the next review closes
  (`exit:hold_limit_reached`). Streaks live in `routine_state`
  `exit_hold:<structure_id>:<kind>` and reset on a close or when the signal clears.
  Research-review-only cases have no limit.
- **Risk unavailable (D23 fallback):** a deterministic discretionary signal closes as
  today (`exit:review_unavailable`); a Research-review-only case holds.

Check: `arc routines tick --dry-run --now <today>T10:40-04:00` (Research chain) and
`T10:50` (positions chain); `arc context show --kind risk_exit_review --latest`;
`arc journal show` (stage `exit`).

### 5.33 Betas and the beta-weighted delta cap (E3.6, D62)

**Producer.** The `betas` routine (07:10 ET trading days, after the final active list, D90; `ttl` 2h, background lane,
`writes: []`) pulls ~400 calendar days of Alpaca daily closes (strictly before today)
for the active list, every open underlying, today's candidates and SPY/QQQ/IWM, and
stores one `betas` row per (ticker, day): the raw 1-year β vs SPY over the last 252
aligned daily log returns (`arc/features/beta.py`), `n_days`, `window`, `benchmark`,
`as_of`. Fewer than 120 aligned returns stores `beta = NULL`. Each request takes a slot
of the shared Alpaca data budget (`routine_state[alpaca_data:calls]`).

**One lookup.** `arc.betas.store.betas_used` is the only reader: the latest row with
`day ≤ today` at most 5 trading sessions old, floored at 1.0; missing, stale or NULL →
1.0 (`source: default`, logged `beta_default`). The gate inputs (`build_portfolio`,
`MarketSnapshot.underlying_beta`), `portfolio_context` (v4 `aggregates.beta_delta`,
`betas`, flag `beta_delta_near_cap`), the `monitor` heartbeat (`beta_dollar_delta`,
`beta_delta_cap`, `delta_by_underlying`) and the Tower all read through it. The gate
never fetches: a missing β is 1.0, never a rejection (`portfolio_beta_delta_cap`
rejects only over the cap; a missing spot still fails closed as `missing_spot`).

**By hand.**

    arc betas refresh [--tickers MU,GS] [--day 2026-10-08] [--db <scratch>]
    arc betas show [--tickers MU,GS] [--db <scratch>]

`show` prints the stored β, the β used today and its source. Override the cap with
`!arc config portfolio_beta_delta_cap_pct 1.5` (registry 0.25–4.00).

**Correlations (E28.4, D131).** The same run (same closes, no second pull; bars read
split/dividend-adjusted, `adjustment=all`) stores every pair's Pearson correlation of
the last 60 aligned daily log returns in `correlations` (migration 040:
`day, a, b, corr, n_obs, window, as_of`, `a < b`, that day's rows replaced on a re-run;
fewer than 40 returns → no row). Live 2026-10-18 on 53 names: 1,378 pairs in 0.04 s,
62 pairs > 0.7. Reader: `arc.betas.corr_store.corr_matrix` (latest day ≤ today, at most 5
sessions old, else empty) → `arc.betas.corr.cluster_peers(matrix, ticker, open, 0.7)`,
the E28.5 cluster cap's input; the sim builds the same matrix point in time from cached
closes (`arc.backtest.correlations.pit_matrix`, closes strictly before the session).
Arms sync the table as of the chain (D106). By hand:

    arc correlations show NVDA [--day 2026-10-18] [--top 25] [--threshold 0.7] [--db <scratch>]

### 5.34 Tape movers: `market_movers` (E14.3, D60, D44)

One `market_movers` source (`feed: scalp`, `category: options_fast`, every 30m
09:30-16:00 ET on trading days, `lane: background`, `ttl: 20m`) on the existing Alpaca
key. Code: `arc/ingest/market_movers.py`; handler `market_movers_source`.

**Paused since 2026-12-26 (E29.12, D143):** `enabled: false`, because its only reader,
`personas.scalp_movers_context`, is off. A paused job is never planned and raises no
missed-window or `coverage:` alert. Re-enable the job first, then the prompt block; both
are config only and apply at the next tick:

    !arc config set routines.market_movers.enabled on
    !arc config set personas.scalp_movers_context on

The switch on with the job paused still loads, but it warns: on the Slack card, in
`arc routines validate`, and as `routines.context_input_paused` in the log.

| Call | Endpoint | Used for |
|---|---|---|
| Movers | `GET data.alpaca.markets/v1beta1/screener/stocks/movers?top=20` | `gainers` / `losers`: price, % change |
| Most actives | `GET …/v1beta1/screener/stocks/most-actives?top=20` (by volume) | `most_actives`: volume, trade count |
| Snapshots | `GET …/v2/stocks/snapshots?symbols=<the most-actives>` | price + % vs the previous close for the most-actives (the screener gives neither) |

- **Kind:** `market_movers` (subject `market`, TTL 1h, supersede latest), rows
  `{symbol, price, pct, volume, trade_count, in_active}` plus `excluded` counts per
  reason. `in_active` = on the active list when written.
- **Dropped at write time:** `price_below_min` (price < `min_price`, $3),
  `no_price` (a most-active the snapshot did not price), `warrant_unit_right`
  (`.WS/.WT/.W/.U/.UN/.R/.RT` suffixes; 5-letter symbols ending W/U/R, e.g. DAAQW,
  ALISU), `leveraged` (symbol-master name matches the D58 trending ranker's
  leveraged/inverse test, e.g. SOXL, SOXS). A name missing from the symbol master
  passes the leveraged test (no name to read).
- **Failures:** no key → `skipped` (`no_api_key`); a screener 401/403/429/5xx →
  `failed`, nothing written; a failed snapshot call only drops the most-actives
  (`no_price`) and lands in `metrics.snapshot_error`.
- **Context only (D60):** never a `candidate`, `universe_tier` or discovery/trending
  input; D56 stands. Only `scalp` lists it in `reads` (D91 dropped `scalp.overnight`).
- **Scalp block (flag `personas.scalp_movers_context`, default `off`):** with it on,
  the stage-2 prompt gets a `## Tape movers (Alpaca screener, code-built)` section of
  at most `scalp_movers_context.max_lines` (10) lines, listing only active-list names
  and names a story in the batch mentions, one line per symbol:
  `INTC -5.7% $106.65 (active list) · most active #2 (61.4M sh, 567k trades)`. Nothing
  stored or older than the `options_fast` `max_age` (30m) → `Tape movers: no fresh
  info (age …)`. With the flag off the prompt is byte-identical to before E14.3
  (golden `tests/fixtures/scalp/stage2_prompt_flag_off.txt`). Each block shown is
  recorded in the run's input manifest (`tape_movers`).
- **Strategy:** flip with `arc config set personas.scalp_movers_context on` (confirm
  code). D86: the retired draft experiment is a lead in the Analyst idea seed
  (`hermes/analyst/idea_seed.yaml`); the Analyst decides whether it becomes a proposal.
- Measured 2026-10-08 13:08 ET (live key): 60 raw rows → 2 gainers, 1 loser, 6
  most-actives kept; 51 excluded (27 under $3, 17 warrants/units/rights, 7
  leveraged); INTC and NVDA on the active list; three HTTP calls, < 1 s.
- Check: `arc routines run market_movers --db <scratch> --no-slack`, then
  `arc context show --db <scratch> --kind market_movers --subject market --latest`.

### 7.1 Required status check: `check`

`.github/workflows/ci.yml` job `check` (job id and `name:` both `check`) is **the**
required status check on `main`. Since D134 it runs no tests itself: it waits on the
parallel jobs that together do what `make check` does and goes green only when every
one of them succeeded (`if: always()`, so a failed part gives a red `check`, never a
skipped one):

- `static`: `make lock-check lint fmt`
- `tests (1/4)` … `tests (4/4)`: `make test-rest` with `ARC_TEST_SHARD=<i>/4`. Each test
  lands in exactly one shard by a crc32 of its node id (`tests/ci_shard.py`).
- `gate`: `make test-gate` (100% branch coverage of `arc.gate`)
- `slow`: `make test-slow` (the seeded Monte Carlo tests marked `slow`)
- `audit`: `make audit` (pip-audit). Runs only when the dependencies change, and nightly
  (D145): a new advisory would otherwise turn every open PR red at once.
- `heavy (1/4)` … `heavy (4/4)`: `make test-heavy` (full-menu backtest runs marked
  `heavy`, D144). The `changes` job runs them only when the diff touches a path in
  `scripts/ci_heavy_paths.py`; an unknown diff counts as yes. `check` accepts a skipped
  `heavy` or `audit` only when `changes` succeeded and said it isn't needed.

The whole workflow also runs nightly on main (09:00 UTC) with the heavy tests on, so a
break from outside those paths shows up within a day. A backtest test that takes about
2 s or more gets `@pytest.mark.heavy`; if it depends on a new area, add that path to
`HEAVY_PATHS`. A new push to a PR cancels the PR's older run.

**Red main → Slack (D145).** The Hermes cron `arc-ci-watch` (hourly, no LLM;
`hermes/ci/install.sh`) posts to #project-arc when the newest finished run on main of `CI`
or `Future clock` is red (once per run), when it is green again, and when no nightly run
has started for 30 h.

Locally `make check` still runs all of it in one go (`ARC_TEST_SHARD` unset = no
sharding). Keep the `check` name stable: branch protection matches checks by name, so
renaming the job quietly removes the requirement. To add or remove shards, change
both `matrix.shard` and the `/<n>` in `ARC_TEST_SHARD`.

Merge rules:

- Never merge a PR whose head `check` job is not green.
- Never merge onto a red main. If main is red, the next PR to merge is the fix.
- A worker never merges its own PR (AGENTS.md).

**Owner-only step (one time).** Worker tokens cannot set branch protection
(`gh api repos/mohitgulla/Project-Arc/branches/main/protection` returns 403). In
GitHub: Settings → Rules → Rulesets → New branch ruleset → target `main` →
enable "Require status checks to pass" → add `check` (and "Require branches to be up
to date before merging") → Save. Check it with
`gh api repos/mohitgulla/Project-Arc/rules/branches/main`, which should list a
`required_status_checks` rule containing `check`.

### 7.2 Tests never read the wall clock

Tests inject a fixed `now` (a module-level `NOW`, a `now=` argument, or
`monkeypatch.setattr("<module>.now_et", lambda: NOW)` for code that reads the clock
itself). `tests/test_no_wall_clock_in_tests.py::test_no_wall_clock_reads_in_tests`
parses every file under `tests/` and fails on any `now_et()`, `datetime.now()`,
`datetime.utcnow()`, `datetime.today()` or `date.today()` call. It runs in `make test`,
so in `make check` and CI.

A live integration test that genuinely needs real time (live quotes, RTH checks, a
hook subprocess verifying real token expiry) marks the call with
`# wall-clock: <reason>` on the same line or in the comment block directly above it.
Everything else pins the clock.

**Dates about to expire (D145).** `.github/workflows/future-clock.yml` runs the suite every
night with the machine's clock 60 days ahead (`faketime`), so a test whose hard-coded date
is about to pass fails there about two months early. It is not a required check. Fix a
failure by pinning the date the code under test uses (`now=`, `as_of=`, `clock=`), not by
moving the expiry further out. Tests marked `serial` and live integration tests are left out.

### 5.35 Expiry guard and assignment/exercise (E11.4, D73)

The expiry guard runs inside `exits.mandatory` (the deterministic close step, every loop tick). Keys: `exits.positions.expiry_guard` in `config/exits.yaml` (D26 tunables `expiry_guard.*`).

| When | What Arc does |
|---|---|
| Session before `flat_by` → `flat_by` (Wed–Thu for a Fri expiry) | Up to 4 close proposals per structure per day, each a fresh mid + 6-step band through gate + approval (cards unless auto-exit/auto-approve is on). |
| From 15 min before the `flat_by` close (15:45 ET), still open | `exit:expiry_guard` journal, `NOT FLAT` alert, **opens-only halt** `arc:expiry`. Exits keep running. |
| Expiry day, from 15:15 ET (12:15 on an early close) | No more close proposals. Do-not-exercise sent for long legs within $0.50 of spot (paper only). One alert per leg with the expected Alpaca action. |
| Post-market reconcile, on and after expiry | Legs classified (OPEXP/OPEXC/OPASN, or the share footprint). Booked at intrinsic. Shares are recorded as expected in `assignment_shares`. An assignment/exercise raises the opens-only halt. Unclassified → total `arc:reconcile` halt (as before). |

**Assignment/exercise: what you do.**
1. Read the `[Ops]` reconcile notice: `<root>: <occ> assigned|exercised …; You: sell|buy N <root> at the broker, then !resume`.
2. Unwind the shares at the broker (Alpaca dashboard). Arc never trades shares.
3. The next reconcile attributes your fill to the `assignment_shares` row (`reconcile:resolved`, realised share P&L) instead of `fill_unknown`.
4. `!resume` clears the opens-only halt. Check with `arc halt-status` (it shows `scope=opens` while one is active).

Read-only checks: `arc reconcile --activities [--days 30]` prints the paper account's OPASN/OPEXC/OPEXP/OPTRD rows (no store is opened). Open share rows: `select * from assignment_shares where unwound_at is null`.

### 5.36 Regime v2: vol-scaled trend, vol state, rolling fit (E17.1, D77)

Every `regime` context entry (schema v3) is computed by `arc/features/regime.py`.
`regime.model: v2` is the default; `v1` (the old ±5 % 20-day return) is a rollback
switch only and serialises byte-identically to the pre-v2 entries.

- **Trend.** `z = r20 / (σ60 · √20)`: the 20-session return in units of the ticker's own
  60-session daily-return stdev. `bull` at `z ≥ +regime.trend_z` (1.0), `bear` at
  `z ≤ −1.0`, else `sideways`. A flat window gives `z = 0`.
- **Vol state.** rv20 (annualised 20-session realised vol) ranked inside the ticker's
  own last `regime.vol_rank_window` (252) rv20 values: `low` < p33.3 ≤ `mid` < p66.7 ≤
  `high`. A ticker without a full window uses the fixed 12 % / 20 % buckets
  (`vol_label_source: fixed`). The backtest's vol label is the same function.
- **Fit.** Trend and vol chains are fit on the last `regime.fit_window` (252) labels with
  Laplace `regime.alpha` (0.5).
- **Confirmation fields** (read by E17.2's transitional guard): `run_length` (sessions the
  trend label has held) and `margin_z` (distance from z to ±trend_z).
- Research sees `SPY · sideways z+0.6 (run 30d) · vol low (p17) · 5d … · close …`
  (code-rendered). The Tower trade page shows `Trend z / run · vol state`.
- The regime step fetches `regime_history_days` of bars per ticker (470 calendar days at
  the defaults; never below v1's 400). Fewer than 62 closes → no regime entry (warning).

Rollback: `arc config set regime.model v1 --actor <owner> --source cli` (then confirm).
Regime is context and a Research/backtest input only; it is never a gate input
(`lint-imports`).

### 5.37 Anti-chase entry filter (E16.3, D76; on per D78)

A deterministic drop between Research and Quant (`arc/pipeline/steps.py`
`_anti_chase_filter`; the rule is `arc.features.technicals.is_stretched`, pure). After
Research ranks and after the E5.9 portfolio drops, a **bullish/bearish idea that the
account profile can structure as long premium** (long call/put, debit vertical) is checked.
On `cash_debit` / `cash_long_only` a stretched idea is dropped; on `margin` (D128) it is kept
for its credit spreads only (journaled `stretched_debit_only`, `shortlist.credit_only`, still
put on the pullback watch). The rule:

- D78 rule (`anti_chase.combine: all`): `stretch_atr` = (close − SMA20) / ATR14 ≥ 2.5
  **and** RSI14 ≥ 75. Bears mirror it (≤ −2.5 and RSI ≤ 25). The inputs are the
  `technicals` on the ticker's `regime` entry (E16.2, daily bars ≤ the last close).
- `combine: any` is the D76 card rule (stretch ≥ the limit **or** RSI at the limit within
  `max_dist_high20_atr` of the 20-day high/low), kept as a variant.
- Optional VWAP part (`anti_chase.vwap: on`, default off): one 5-min bars request per
  checked idea (shared `alpaca_data:calls` budget); dropped also when
  (spot − session VWAP) / ATR14 ≥ `max_vwap_stretch_atr` (0.75; mirrored).
  Feed (E23.0a, D98): with `data.alpaca_history_feed: sip` (default) the VWAP is the
  consolidated tape up to now − 16 min (the free tier refuses newer SIP) and the spot is
  the live IEX quote (`market_spot`, one more budgeted call; the last SIP close if the
  quote fails). Before 09:51 ET, and with the rollback `iex`, it is IEX bars up to now
  and the last 5-min close. The verdict payload carries `vwap_feed`.

Stock data feeds (E23.0a, D98): live quotes (`underlying_quote`) stay on
`ARC_ALPACA_DATA_FEED` (iex; SIP live quotes need a paid plan). Volume-weighted history
reads go to SIP: the regime step's daily bars (`data.alpaca_history_feed`), the
anti-chase VWAP (above) and the universe ADV screen (`liquidity_screen.*.adv_feed: sip`
in `config/universe.yaml`, already so). IEX carries ~2–3% of consolidated volume (AAPL
20-day ADV 1.09M IEX vs 37.9M SIP). The adapter clamps a SIP request's end to now −
16 min and falls back to IEX once on a 403 "subscription does not permit querying
recent SIP data" (logged `feed_fallback`). Price-only reads (spot fallback, monitor,
reconcile, betas, IV backfill, exits CLI) keep the default feed.

Never filtered: neutral ideas, any stance the profile maps to a credit spread
(`margin`), exits. Missing technicals keep the idea (an optional filter, not a safety
rule). Journal codes on the `shortlist` stage: `stretched_entry` (rejected; payload
`anti_chase` holds the numbers and the rule), `technicals_missing` and `vwap_missing`
(noted). The research outcome's metrics count `stretched_entry`; the loop headline
says "move already stretched".

Knobs (runtime registry, `!arc config` / `arc config set`): `personas.anti_chase`
(on | off; **off is the rollback**: the pipeline is exactly the pre-E16.3 one),
`anti_chase.combine`, `.max_stretch_atr`, `.rsi_overbought`, `.rsi_oversold`,
`.max_dist_high20_atr`, `.vwap`, `.max_vwap_stretch_atr`. Variants are a lead in the
Analyst idea seed (`hermes/analyst/idea_seed.yaml`, D86): an experiment on them comes
from an owner-approved Analyst proposal, not a dev draft.

Backtest: `arc backtest rank ... --entry-filter anti_chase|anti_chase_vwap`
(`backtest.entry_filter` in `config/ranking.yaml`, default `none`). It needs
split-adjusted daily OHLC, cached in `<data-dir>/underlying_ohlc/` (fetched from Alpaca
unless `--offline`). The VWAP arm reads the daily bar's VWAP at the decision close.
Verdict and caveats: `docs/RESEARCH/anti-chase-backtest.md`.

The cache never refetches a date it already holds, so backtests see a stable series. To
replace a known-bad or revised range on purpose (E27.1a), dry-run first, then apply; the
write backs up `<SYM>.parquet` to `<SYM>.parquet.bak-pre-<tag>-<YYYYmmdd-HHMMSS>` (refused
when that file exists), logs each row before → after (`backtest.ohlc_refresh_row`), never
deletes a cached date the source no longer returns, and a second run reports 0 changes:

    .venv/bin/arc backtest ohlc refresh --tickers AMD --from 2026-10-05 --to 2026-10-09 --dry-run
    .venv/bin/arc backtest ohlc refresh --tickers AMD --from 2026-10-05 --to 2026-10-09 --backup-tag e27.1a

### 5.37a Breakeven in ATR terms + the realism filter (E16.5, D76; filter off)

`be_atr = |BE − spot| / (ATR14 × √DTE)`: how far a breakeven sits from spot in the
stock's own realised daily range, scaled to the days left (calendar DTE, the same
days the σ-distance uses). ATR14 is read from the ticker's `regime` entry
(`technicals.atr14`, E16.2); no new data call. Example: spot 100, BE 105, ATR 2,
25 DTE → 5 / (2 × 5) = 0.5.

- **Card / Tower (always, presentation):** every breakeven line gains it, e.g.
  `BE 412.30 (+3.1%, 0.8σ, 1.4 ATR√t)` (`ProposalAnalytics.breakevens[].atr_multiple`;
  the Tower trade detail shows it under Breakeven). Missing ATR14 → no field.
- **Filter `scanner.max_be_atr`** (`config/ranking.yaml`, `null` = off, bounds 0.5–5,
  registry key, strategy lane): drops a **debit** structure whose breakeven in the
  trade's direction (the highest for a call debit, the lowest for a put debit) is
  more than the limit, in Quant's menu **before** it is ranked and cut. Credit
  structures are never dropped. A ticker without ATR14 keeps everything (journaled
  `technicals_missing`, noted). Each ticker that lost structures gets one
  `be_unrealistic` record (stage `structure`, payload: the dropped legs and values).
  With the filter on, each menu row also carries `be_atr`; off, the menu is
  byte-identical to before.
- `arc chains … --db <store> [--max-be-atr X]` prints `BE 0.5 ATR√t` per debit row when
  the store's latest `regime` entry has ATR14, and applies the same filter.
- Backtest: `arc backtest rank … --max-be-atr X` (`backtest.max_be_atr`, default
  `null`); ATR14 from the cached split-adjusted daily OHLC ≤ the decision day,
  rescaled to raw chain prices. Report: `docs/RESEARCH/be-atr-backtest.md`.

### 5.38 Exit stats: hold-to-expiry shadow + max favourable excursion (E18.3, D78/D19)

Every closed position's latest `outcomes` row carries, next to MAE, the
**max favourable excursion** (`max_favourable_excursion`, $ ≥ 0, migration 036): the
best open P&L over the stored 30-min `position_review` marks and the exit fill. MAE now
runs over the same marks (before: the exit fill only).

`hold_to_expiry_shadow_pnl` (D19) was NULL on every early close: the ladder writes the
outcome when the close fills, before expiry, without a settlement price. The nightly
`broker.reconcile` now restates it after expiry: for each closed structure whose
expiration has passed and whose latest outcome lacks the shadow (or MFE), it appends a
superseding outcome priced with the underlying's settlement close (the same
`settle_from_market` the expiry settlement uses). Idempotent; a failure is logged
(`reconcile.exit_stats_failed`) and never fails the reconcile.

Manual / backfill (idempotent, one transaction):

    arc journal backfill-exit-stats [--dry-run] [--no-settle] [--json] [--db <path>]

Actions per structure: `written`, `would_write`, `complete`, `pending_expiry` (shadow
waits for the expiration), `no_settle` (expired but no settlement close), `skipped`.
`--no-settle` fills MFE only, without the Alpaca daily-bars call.

Exit policy v1 vs v2 report (report only): `scripts/exit_policy_report.py`, output and
keep/rollback verdict in `docs/RESEARCH/exit-policy-v2.md`.

### 5.39 Market health line (E16.4, D76, D44)

The `market_health` job (23:30 ET after the 23:00 `options_daily`, catch-up 08:30 after the 08:00 options_slow catch-ups (D96; was 23:15 / 08:20), only
when the evening slot did not write that session) writes one `market_health` entry
(subject `market`, ttl 1 session) for the session it reads. Pure math in
`arc/features/market_health.py`; fetch/store in `arc/ingest/market_health.py`. Context
only: never a gate input; `market_guard`'s VIX ≥ 35 / backwardation rule is unchanged.

- **VIX / VVIX:** Cboe's free `<INDEX>_History.csv` (the files `vol_term` reads), last
  300 closes stored as `index_history` (subject = index). `vix_sma50` = mean of the last
  50 closes (today included); `*_pct_1y` = share of the previous 252 closes strictly
  below today's (min 120 prior, else None).
- **Put/call:** `pc_history` (subject `market`) = our `options_daily` rows plus a one-off
  backfill (Cboe's historical put/call CSVs stop in Oct 2019; the dated daily JSON goes
  back to 2023). `pc_*_5d` = mean of the last 5 sessions; its percentile ranks today's
  5-day mean among the previous 252 five-day means.
- **Breadth:** share of today's active list whose `regime.technicals` (E16.2, no extra
  data calls) has close > SMA50 / > SMA200, plus the `squeeze_on` count. Names without
  technicals within `max_lag_sessions` are left out (`breadth_n` says how many counted).
- **Staleness:** an input whose last value is more than `market_health.max_lag_sessions`
  (2) sessions before `as_of` gives None for its fields and a line in `missing`; nothing
  is carried forward. The evening slot skips while Cboe's VIX CSV does not reach the
  session yet.
- **Labels** (thresholds in the `market_health:` block, runtime-tunable, labels only):
  `vix_stretched_high` (VIX ≥ 1.2 × SMA50 or pct ≥ 0.8), `vix_compressed` (pct ≤ 0.2),
  `pc_extreme_fear` / `pc_extreme_greed` (equity 5d pct ≥ 0.9 / ≤ 0.1), `breadth_weak`
  (< 0.4 above SMA50), `breadth_strong` (> 0.7).

Research sees one code-rendered line in its market block only with
`personas.market_health_context: on` (D83 ships it on without an experiment; `off` is the rollback):

    Market health (10-09): VIX 14.8 (-4% vs 50d, 1y p7, compressed) · VVIX 85 (p4) · P/C eq 5d 0.59 (p55)

Commands (rehearse on a scratch `--db`):

    arc market-health backfill-pc [--since D] [--until D] [--pace 0.5] [--db P]   # resumable, saves every 20 sessions
    arc market-health show [--json] [--db P]                                       # read-only
    arc routines run market_health --db P --no-slack

## E22.3 frequency levers (D97)

- **Research free slots.** The Research prompt carries a code-built line, e.g.
  `Free slots: short 3/5, swing 1/5 · settled cash $18,250 · per-name cap $2,500`
  (single window: `Free slots: 5/8 · …`), and asks Research to rank at least
  `min(research.min_ranked, free slots × 2, pool)` names. Ranking fewer is journaled
  `research_under_ranked` (Research says why in `session_notes`); it never forces a
  trade. `!arc config set research.min_ranked 0` is the rollback (prompt as before).
- **Cash-fit sizing.** On `cash_settled` profiles sizing caps contracts at
  `floor(settled cash left / cash per contract)`, where cash per contract is the
  gate's own count (worst band price × 100 + fees). Opens in one run share the cash
  in rank order. Journal `sizing:cash_capped` (fewer contracts) or `sizing:cash_zero`
  (not even one). The gate's settled-cash rule is unchanged and stays the final check.
- **Margin (D129).** On `margin` profiles the same fit runs against Alpaca's
  `options_buying_power` with the gate's `account_profile_buying_power` need per
  contract (band-worst max loss + fees); the sizing journal payload carries
  `fit_basis: options_buying_power`, and the free-slots line reads
  `… · buying power $20,065 · per-name cap …`. The gate rule needs
  `max loss + fees ≤ options buying power` and fails closed when the figure is
  unknown. Example on the live numbers: a 5-wide bull put × 2 for a 0.85 credit
  needs $415 × 2 + $0.20 = $830.20 of a $20,065 options buying power; a closed
  structure frees it (`rejected_for = buying_power`).
- **Loop.** See `loop.max_idle_with_free_slots` above (`loop_forced_free_slots`).


## E22.4 switch-on: DTE sleeves live on the cash profiles (D97)

`config/account_profiles.yaml` gives every shipped profile two entry-DTE sleeves instead
of one window (D97 on the cash profiles; D128 put them on `margin`, the default, too):

| Profile | Sleeve | Entry DTE | Slots | Exit policy |
|---|---|---|---|---|
| `margin`, `cash_debit`, `cash_long_only` | `short` | 10-35 (D118; was 10-29) | 5 | `config/exits.yaml` `sleeves.short` (debit kinds; credit kinds use the kind policy) |
| `margin`, `cash_debit`, `cash_long_only` | `swing` | 36-60 (D118; was 30-60) | 5 | the kind policy (D23/D78) |

DTE 36 belongs to `swing` (D118); a position's sleeve is fixed by its **entry** DTE. Short-sleeve
debit exits (`vertical_debit`, `long_call`, `long_put`): take profit 40% of the debit,
stop at 50% of the debit checked intraday on the 10-min marks, profit lock 0.30 → 0.10,
close at 3 DTE; `expiry_guard` (flat by DTE 1) and the fill-day guard still apply. Swing
keeps take profit 60%, a 75% EOD-only stop, lock 0.50 → 0.20 and close at 7 DTE.

Baked defaults: `max_open_positions` 10 (was 8) and `dedupe.executed_cooldown` 2
sessions (was 5). Rollback without a PR: `!arc config set
profiles.margin.sleeves.short.max_positions 0` (or `profiles.cash_debit...` on the cash
profile) closes the short sleeve to new opens
(held short-sleeve positions keep their exit block). The `sleeves.short` exit values
are not registry keys; changing them is a PR to `config/exits.yaml`.

## E23.0 levels: volume profile + options OI walls on regime technicals (D98)

**Producer.** The `levels` source (07:20 ET trading days, after the final active list and
the Scout/Trending catch-up; `ttl` 2h so a missed slot catches up by 09:20, before the
09:40 research loop; background lane; `reference: true`) covers the active list, open
underlyings, today's candidates and SPY/QQQ/IWM. Per ticker it makes:

- one `history_bars` request: the 20 completed sessions before today, 15-min bars on the
  history feed (`data.alpaca_history_feed`, SIP by default, E23.0a), regular hours only;
- one `option_chain` call over the swing sleeve's expiries (the active profile's sleeve
  named `swing`, else its longest one). It costs 3 slots of the shared Alpaca data budget.

It writes one `levels` context entry per ticker (`ttl: 1 session`, subject = ticker).
A ticker's failure is recorded and the rest continue. No new ticker starts after
`max_runtime_s` (900 s).

**Math** (`arc/features/volume_profile.py`, `arc/features/oi_walls.py`, pure):

- Each bar's volume is spread evenly over the bins its high–low touches.
- The bin width is `max($0.01, ATR14 × bin_atr)`, with ATR14 taken from the same sessions.
- POC is the heaviest bin. The value area grows from the POC toward the heavier neighbour until it holds 70% of the volume.
- HVNs and LVNs are the local maxima and minima of the 3-bin smoothed histogram, above or below `hvn_min_share`.
- OI walls:
  - call wall = the strike with the most call OI above spot;
  - put wall = the strike with the most put OI below spot;
  - max-OI strike = the strike with the most total OI.
  - OI is summed over the swing expiries, and a strike below `min_oi` (500) is never a wall.
  - Spot is the last RTH close of the profile window.

**Consumer.** The Research regime step merges today's `levels` entry into the `regime`
technicals (schema v5: `vp_poc/vah/val`, `vp_hvn_above/below`,
`vp_pos = (close − VAL)/(VAH − VAL)` unclipped, `dist_{poc,vah,val}_atr`,
`oi_call_wall/put_wall/max_strike`, `dist_{call,put}_wall_atr`). It makes no network
call. A regime row already written today gets the levels merged in place. The `tech`
segment then ends with, e.g., `vp POC 230.6 (-0.2 ATR) VA 221.0–239.6 pos 0.44 · OI walls
C245 / P200`, and the legend gains one line. This is context only, never a gate input.
E23.1–E23.3 read these fields.

**Switches** (`config/strategy.yaml`, registry): `volume_profile.enabled` and
`oi_walls.enabled` (both on), plus `volume_profile.sessions|bar|value_area|bin_atr|hvn_min_share`
and `oi_walls.min_oi`. Rollback: `!arc config set volume_profile.enabled off` and/or
`oi_walls.enabled off`. Off means no fields are merged and Research's prompt is
byte-identical. With both off the job skips without making any request.

Check: `arc routines run levels --db <scratch copy> --no-slack`, then
`arc context show --kind levels --latest`.

## E23.1 range-edge entry filter for sideways regimes (D98)

**What it does.** After Research ranks (and after anti-chase), each bullish/bearish idea
whose account profile can structure it as **long premium** (D128: on `margin`, whose credit
spreads already sell the range, the idea is kept and only its debit structures leave the
menu, journaled `mid_range_debit_only`) is checked when its `regime.current` is in
`range_edges.regimes` (default `[sideways]`). A bullish idea is kept only from the bottom
of its range (position ≤ `bull_max_pos` 0.35), a bearish one only from the top (≥
`bear_min_pos` 0.65). Anything else, the wrong edge included, is dropped as
`mid_range_entry` with the numbers on the journal payload; survivors are re-ranked 1..n.

**Which range.** `levels: value_area` (default) reads the E23.0 `vp_pos`
(`(close − VAL)/(VAH − VAL)`, unclipped, so a close below VAL counts as the low edge).
With no value area on the entry it falls back to the 20-session high/low and notes
`vp_missing`. `levels: high_low` reads `range_pos_20d = (close − low20)/(high20 − low20)`
(clipped to [0, 1], regime schema v6). Example: low20 210.96, high20 230.36, close 225.07
→ 0.73; bullish → dropped (keep ≤ 0.35).

**Kept without a decision.** Neutral ideas, non-sideways regimes, credit-capable profiles;
missing technicals (`technicals_missing`, never twice for one idea when anti-chase already
noted it); a range narrower than `min_range_atr` × ATR14 (1.5; `range_too_narrow`).

**Prompt.** With the switch on, Research's `tech` segment shows `rng 0.73` after the
20-day-high part, and the legend gains one line. Off = prompt and journal byte-identical
to before E23.1.

**Switches** (`config/strategy.yaml range_edges:`, registry): `personas.range_edges`
(on, D86/D98), `range_edges.levels`, `range_edges.bull_max_pos` (0.1–0.5),
`range_edges.bear_min_pos` (0.5–0.9), `range_edges.min_range_atr` (0.5–5). Rollback:
`!arc config set personas.range_edges off`. Deterministic, no network, never a gate input.

Check: `arc journal show --reason mid_range_entry` (or `decisions where
reason_code='mid_range_entry'`) after a Research run on a sideways day.

## E23.2 pullback watch for anti-chase drops (D98)

**What it does.** A bullish/bearish idea that anti-chase drops (`stretched_entry`) goes
on watch instead of being forgotten: one `pullback_watch` context entry per
`<TICKER>:<stance>` (supersede latest, journaled `pullback_watch_added`), carrying the
drop numbers (spot, SMA20, ATR14, stretch, RSI), Research's thesis and confidence, and
the last session it is watched (`ttl_sessions` 3 trading sessions after the drop
session). A live watch is never re-extended by a later drop of the same name.

**Each Research run** (also on runs with no new feed ideas) re-checks every live watch
with the pure rule `arc.pipeline.pullback.rearm_verdict` on today's regime technicals
and the reference spot:
- `expired` after its last session (`pullback_expired`);
- `invalidated` on a regime flip against the stance, or when the stance-signed
  (spot − SMA20)/ATR14 falls below `invalidate_below_sma20_atr` (−1.0)
  (`pullback_invalidated`);
- `ready` when the stretch has reset. `target: value` (default): spot within
  `rearm_level_atr` (0.5) ATR of the nearest volume-profile support on the stance side
  (bullish: POC, VAH or the HVN below, under the drop price; bearish: POC, VAL or the
  HVN above), or already past it;
  no levels → the SMA20 rule, noted `vp_missing`. `target: sma20`: stance-signed
  (spot − SMA20)/ATR14 ≤ `rearm_stretch_atr` (1.0). With `anti_chase.vwap` on the
  session VWAP stretch must also be ≤ `rearm_vwap_atr` (0.25); a failed VWAP read waits
  (`vwap_missing`). First ready → `pullback_rearmed` (once per watch);
- `waiting` otherwise; missing spot/technicals also wait.
A name with an open position or a pending approval request is closed `retired`
(`pullback_retired`).

**Re-surfacing.** A ready name that is not already a feed candidate today gets a
`candidates` row (source `pullback_watch:<drop session>`) and a `candidate` entry with
`origin: pullback_watch` (schema v4, older rows default `feed`), so the normal Research
→ anti-chase → range edges → Quant path applies to it unchanged. The prompt gains one
code-built line per ready name (`Pullback watch (ready): PLTR bullish · dropped Fri at
+2.9 ATR / RSI 64 · now 0.4 ATR above POC 178.00, +0.3 ATR vs SMA20 · thesis: …`, at most
`max_ready_in_prompt` 5, highest confidence first) and one `Pullback watch: N waiting`
count line. Both are digest facts, so a newly ready watch is a changed loop input.

**Switches** (`config/strategy.yaml pullback_watch:`, registry): `personas.pullback_watch`
(on, D86/D98), `pullback_watch.target`, `.ttl_sessions` (1–5), `.rearm_stretch_atr`
(0–2.5), `.rearm_level_atr` (0–2), `.rearm_vwap_atr` (0–1), `.invalidate_below_sma20_atr`
(−5–0), `.max_ready_in_prompt` (0–10). Rollback: `!arc config set personas.pullback_watch
off` (no watch writes, prompt and journal byte-identical to before E23.2). Context TTL
`pullback_watch: 8 sessions` (routines.yaml) outlives any watch so expiry is journaled.
Deterministic, never a gate input.

Check: `arc context show --kind pullback_watch --latest` and `decisions where reason_code
like 'pullback_%'` after a run following a `stretched_entry` drop.

### Strike vs level context (E23.3, D98)

Each Quant menu item carries `levels`, e.g. `BE beyond POC 186.1 (+0.5 ATR) · short strike
at call wall 190`: where the breakeven and the short strike (verticals) sit against the
E23.0 levels (POC, VAH, VAL, nearest HVNs, call/put wall) between spot and them in the
trade's direction. Credit verticals and condors read both sides (`upper BE`, `short call`).
`at` = within 0.1 ATR14 of a level; `beyond` = the move must push through at least one
level first (the first one met, distance in ATR14 past it); `before` = no level in between
(the next one past it, negative distance). No level on that side → no text.

The same text is the approval card's `Levels` fact and the Tower trade detail's
`levels_text`; the structured crossings are stored in `market_contexts` analytics
(`levels`). Context only: no filter, no ranking change, never a gate input.

**Switch** (`config/strategy.yaml strike_levels:`, registry): `strike_levels.enabled` (on,
D86/D98). Rollback: `!arc config set strike_levels off` (menu, card and stored analytics
byte-identical to before E23.3).

### Scanner liquidity inputs: Robinhood open interest + today-only volume (E2.5, E2.5c, D116)

The scanner's `low_open_interest` / `low_volume` filters (`scanner_min_open_interest`
100, `scanner_min_volume` 10) now read:

- **Open interest (E2.5c, owner 2026-12-24):** Robinhood's read-only `get_option_quotes`
  first, on paper too (`arc/data/oi.py`, `RobinhoodOpenInterestMarket` wraps the live
  provider in `PipelineEnv.live`, `arc chains` and the universe screen). Only two-sided
  contracts are asked (the screen: only its near-ATM strikes), 200 per quote call, cached
  for the run. It sits inside the experiment tape, so paired arms replay the merged
  chain. Portfolio marks and order re-pricing read quotes without OI, so they make no
  Robinhood call. No account number is sent.
- **Fallback:** Alpaca's contracts OI, only when its `open_interest_date` is on or after
  the previous session (Alpaca usually dates it two sessions back, so expect it to be too
  old). Otherwise OI is unknown and the filter fails it. After repeated Robinhood failures
  the run stops asking; `scanner.oi_source` logs the reason. A name Robinhood does not
  list is not counted as a failure.
- `oi_source` (`robinhood` | `alpaca`, omitted when unset) is on each contract;
  `LiquidityMetrics.oi_source` can also be `mixed` and is printed by `arc universe check`.
- **Paper now needs the Robinhood login.** If it lapses, screens and scans fail closed and
  the `oi_coverage` alert says so: check `arc robinhood status`, then `arc robinhood login`.
- **Volume** (`arc/data/volume.py`): before 10:00 ET (and on non-session days) the
  previous session's full-day bar against the full minimum (`volume_source
  prev_session`). From 10:00 ET today's `dailyBar` only (a bar dated any other day is
  0; `prevDailyBar` never stands in) against `ceil(min_volume × elapsed)`, floor 1,
  where elapsed = time since the open ÷ half the regular session (early closes from the
  exchange calendar), so the full minimum applies from midday. At 10:00 on a normal day
  the minimum is 2; at 11:15 it is 6.
- **Log:** `scanner.scan` adds `oi_robinhood`, `oi_alpaca`, `oi_unknown`, `volume_source`
  (counts), `min_volume_today` and `rejected`. `arc chains <T>` prints the same line
  (`open interest robinhood N · alpaca N · unknown N  volume today N …`).
- **Ops alert:** when Alpaca's modal `open_interest_date` in a Quant run is older than
  the previous session, one informational `data:alpaca_oi_stale:<date>` row is written
  to `ops_alerts` per day (recorded resolved; Robinhood is primary, nothing to do).
- No switch: shipped on (D116, D86). Rollback is a revert PR.

### Data source alerts (E2.5c)

Monitor checks (`arc/monitoring/checks.py`), each one `[Ops]` alert that opens once and
clears by itself; none halts anything:

| Key | Opens when | Clears when |
|---|---|---|
| `feed:part:<job>:<kind>` | an interval source ran `ok` in the last full session but wrote none of one declared kind | that kind is written |
| `feed:oi:screen` / `feed:oi:scan` | OI unknown for more than half the names of the last run | a run knows most of them |
| `feed:tier:trending` / `feed:tier:discovery` | the job's last two sessions admitted no new name (carried names do not count; halted runs are not judged) | a run admits a name |
| `feed:symbol_master` | the symbol list has 0 optionable names (failed) or runs on kept flags (degraded) | Alpaca's list is fetched |
| `feed:macro_dates:<what>:<kind>` | no CPI date in 60 days or Fed decision in 70 (failed), sources disagree on a close one, or the committed dates run out (degraded): §E32.3 | the dates are back, agree, or the file is extended |

**Symbol list:** when Alpaca's asset call fails or returns no optionable name,
`symbols` keeps the last good option flags (`broker_as_of` dates them) and refetches on its
next run. By hand: `arc universe refresh`.

### Liquidity-aware strike and expiry choice (E2.6, D116)

The delta bands (`scanner_*_delta_min/max`) and `scanner_debit_width` never move; inside
them the scanner now prefers tradeable strikes. Each contract that passed the filters gets
a score in [0, 1] relative to its expiry:
`w_oi × norm(log1p OI) + w_vol × norm(log1p volume) + w_spread × (1 − min(spread% /
scanner_spread_max_pct, 1))` (weights normalised by their sum; a flat chain scores the
OI / volume terms 1). Strikes sort by `|Δ − target| / band half-width − λ × score` (debit
verticals with a width: `|dist − width| / width − λ × score`), and a vertical scores by its
thinner leg (`min` of the two). Example: band 0.20–0.35, target 0.30, λ 0.5 — a 0.27Δ strike
with score 0.95 (key 0.40 − 0.475 = −0.075) beats the 0.30Δ strike with score 0.05
(0 − 0.025). When two or more expiries of one DTE sleeve produce candidates, each candidate's
scanner rank key gets `+ expiry_mu × that expiry's share of the sleeve's volume within 15%
of spot` (reorders only, never drops an expiry; an expiry alone in its sleeve gets 0).

Where to see it: the Quant menu's `liquidity` field (`score`, `min_leg_oi`,
`min_leg_volume`, `spread_pct`), `arc chains <T>` (`liq 0.83 (OI … vol … spr …% exp+…)`;
`--liquidity-rank on|off` forces it), the stored structure's `liquidity.score`.

**Switch** (`config/strategy.yaml scanner.liquidity_rank:`, registry, risk none):
`scanner.liquidity_rank.enabled` (on, D116/D86), `…weights.oi|volume|spread` (0.35 / 0.35 /
0.30), `…lambda` (0.5, 0–2), `…expiry_mu` (0.25, 0–1). Rollback:
`!arc config set scanner.liquidity_rank.enabled off` (selection, menus and proposal hashes
byte-identical to before E2.6).

## E3.9 daily-loss halt: opens only, 2-tick confirm (D122)

- `monitor` counts consecutive ticks at or over `daily_loss_halt_pct` (3%) in
  `routine_state` `daily_loss_breach:<session>` (`{session, count, last_at}`; a non-breach
  tick resets it to 0). The heartbeat/run metrics carry `daily_loss_ticks`.
- At `daily_loss_confirm_ticks` (default 2; registry 1–6, `!arc config set
  daily_loss_confirm_ticks 1` restores the single-tick trigger) it raises a `daily_loss`
  halt with scope **`opens`**: new opens stop for the session; exits (mandatory and
  Research-managed) keep running through the normal gate with `closing=True`.
  Once per session: an owner `!resume` is not undone the same day.
- The gate's per-snapshot `daily_loss` rule still refuses an open on any single breached
  mark; only the persisted halt is debounced.
- Under an opens-only halt the dispatcher runs `research` and `positions.evaluate` (they
  are not `halted (persona)`). Research skips its LLM ranking, journals
  `halt:opens_only` and writes an empty shortlist; the exit steps of the chain still run.
- Slack: `daily-loss halt (new opens only; exits keep running): day loss 3.01% >= 3.00%
  on 2 ticks`. Tower status strip: `Opens halted` (amber), with `at HH:MM ET · now <day %>`.
- Manual `!halt`, reconcile and book-invariant halts keep scope `all`.

### E3.9a: the daily-loss halt ends with its session (D137)

- A `daily_loss` halt stops opens for its own ET session only. The first live routines tick
  of the next trading session (Monday for a Friday halt, Tuesday after a holiday Monday;
  never on a weekend) clears it before reading the halt state: `cleared_by =
  arc:session-rollover`, `cleared_at` = the tick time. `monitor` does the same on a manual
  run. One line per cleared halt in today's #arc-investor day thread:
  `[Ops] daily-loss halt from Fri Oct 23 expired at session open; opens allowed`.
- Before that clear runs (weekend, overnight), the open path, `arc halt-status` and the
  Tower already treat a `daily_loss` row from an earlier ET day as inactive.
- Only `daily_loss` rolls over. Manual, reconcile, book-invariant, expiry-guard and
  account-changed halts still need `!resume`. Audit: `select id, session_date, cleared_at,
  cleared_by from halts where kind = 'daily_loss' order by at desc`.
- Arm stores: each arm's own tick clears its arm's stale `daily_loss` halt the same way
  (logged, no Slack line).

## E3.7 tiered per-underlying cap (D116)

The gate rule `per_underlying_limit` caps Σ max loss on one underlying (existing + new) at
the active tier × equity:

- `max_alloc_pct` **15%** while the book's deployed max loss is below
  `alloc_tier_threshold_pct` **60%** of equity;
- `max_alloc_pct_reduced` **10%** at or above it (the exact boundary is reduced), and back
  to 15% once deployed falls below 60% again.

Deployed = Σ max loss of open positions + Σ max loss reserved by in-flight opens
(`arc.store.execution.reserved_open_max_loss`: open proposals with a `pending`/`approved`
approval request, unexpired and not yet executing, at full size; `working`/`unconfirmed`
executions at their unfilled contracts and the band's worst price). It is measured before
the trade, so one trade can move the book from 59% to at most 74% deployed. A re-gate
excludes its own order. Missing or non-positive equity fails the rule (fail closed).

One pure helper (`arc/gate/caps.py`) drives the gate rule, Quant/positions sizing, the
Research/Risk prompt lines (`… 15% of equity max loss per underlying (15% tier, deployed
12% < 60%)`), `portfolio_context.thresholds` (`max_alloc_pct` = active tier,
`alloc_deployed_pct`, `alloc_tier_threshold_pct`, `alloc_tier_reduced`), the backtest and
the Tower Overview Greeks card ("Deployed N% of equity · Base Tier / Reduced Tier").
The reduced tier is never above the base tier: an older override that set
`max_alloc_pct` below 10% caps both tiers at it. All three keys are registry knobs
(`!arc config set max_alloc_pct_reduced 8%`, ceiling 20%; raising one is riskier and
needs a confirm code).

## E5.16 stale-pick cooldown (D116)

A `ticker|stance` Research ranked in `research.stale_pick.after_loops` **4** consecutive
full loops of the session without a tradeable structure is removed from the idea pool for
the next `suppress_loops` **10** `research` runs (any status: ok, failed, `no_change`;
~100 min at the 10-min cadence), then comes back with its streak reset.

- **Full loop:** a `research` run that completed its evaluation (journaled
  `market_read`). `no_change` skips, failed runs and guard/budget no-trade runs neither
  extend nor break a streak.
- **Tradeable:** in the run's chain, a proposal for the ticker that sized ≥ 1 contract
  (`sizing:*` payload `contracts`) and passed the gate (`gate:pass`). A gate fail or a
  0-contract sizing is not tradeable. A full loop that did not rank the key breaks its
  streak. Streaks never cross sessions (ET day).
- Computed from the store's own journal (`arc/pipeline/stale_pick.py`; no table, so it
  survives restarts and each experiment arm reads its own store). One
  `stale_pick_suppressed` row per suppression start (payload: stance, streak, trigger
  run, `back_at`).
- Research sees each suppressed pick under the dedupe heading, e.g. `- MU bullish —
  stale: ranked 4 loops, no tradeable structure (back 12:20 ET)`. The shortlist's
  `suppressed` list and the Slack Research card section **"Suppressed (n)"** (was
  "Suppressed by dedupe") carry both kinds, each line prefixed `dedupe: …` or `stale: …`.
  A suppression start/end is a loop-digest fact, so the loop runs in full when it changes.

Replay of 2026-10-14 (live store copy): CAKE / MU / XOM bullish suppressed after the 10:30
loop (back 12:20), CAKE / XOM again after 13:10 (back 15:00), MU after 14:00 (back 15:50).

**Switches** (`config/strategy.yaml research.stale_pick:`, registry): `stale_pick_after_loops`
(0–20; 0 = off, prompt byte-identical) and `stale_pick_suppress_loops` (1–40). Shipped on
(D86/D116). Rollback: `!arc config set stale_pick_after_loops 0`. Never a gate input.
Check: `select subject, reason_text, at from decisions where reason_code='stale_pick_suppressed'`.

## E32.4 Volatility inputs: timing, backup, gaps

| Input | Job | First source | Backup |
|---|---|---|---|
| VIX, VIX3M | `vol_term` 21:45 and 08:00 ET | Cboe history CSV | FRED `VIXCLS`, `VXVCLS` |
| SPY, QQQ, IWM 30-day IV | `iv.record` 15:50, 16:00, 16:10 ET | Alpaca chain | `iv.backfill` at 07:15 the next session, from option bars (source `alpaca_backfill`) |
| VIX, VIX3M history files | `vol_term` | Cboe | none needed: each run merges Cboe's full history |

- **Timing.** Cboe's VIX file gets the day's close about 21:21 ET and VIX3M about 17:31, so the
  old 18:30 slot never found VIX. Both are measured from the files' `Last-Modified`.
- **Dates.** A `vol_term` entry holds one day's closes (`as_of`), the source of each
  (`sources`) and the fetch time (`fetched_at`). VIX3M from another day is never paired with VIX.
- **Late data.** FRED is usually one session behind. An older close that is newer than the stored
  one is stored under its own date. It does not count as the session's: 21:45 is `skipped`,
  08:00 runs and `fails` (an `[Ops]` alert) if the close is still missing. The rules treat a VIX
  close older than the last completed session as stale, and the market guard ignores it.
- **VIX without VIX3M** is not stored at 21:45, because that entry would cancel the 08:00 slot.
- **FRED needs a contact User-Agent.** With a browser one it hangs until the timeout.
- **IV retries.** 16:00 and 16:10 ask only for names with no row since 15:50. If one of the three
  still has none at 16:10, the run fails and names it. No value is made up.
- **History files** are `market_index/VIX.parquet` and `VIX3M.parquet`, in the folder of the
  store. So a run on a scratch store never touches `data/`.

**Open interest stops on 2026-10-09** for SPY, QQQ and IWM. The ThetaData Value subscription
ended then. The free tier answers every open-interest request, old days included, with HTTP 403
"requiring a value subscription" (checked 2026-12-28), so nothing after that day can be
backfilled. Quotes have no gap. No rule reads open interest. Subscribing again fills the
missing days: set `history_topup.theta_tier: value` (§E7.13).

## E7.13 option-history top-up + `theta_backfill` IV (D84)

**After the paid month the cache stays current on the free tier, NBBO only.** ThetaData's
free tier serves the EOD report (closing NBBO, sizes, last trade) one year back at about
20 req/min, and **no open interest**. Every session fetched after the Value subscription
ends has quotes but no OI: OI-based liquidity scores (`d9_atm_oi`, `oi_near_atm`,
`liquidity_quarterly`) stop at the cancel date, and a backtest that needs OI after it falls
back to its quoted/volume rules. Re-subscribing and setting `history_topup.theta_tier:
value` fills OI from then on.

**Nightly job: `history.topup`** (20:30 ET, trading days, background lane, `ttl: 3h`).
Requires the Theta Terminal running on the Mac (`http://127.0.0.1:25503`).

- Names: the `history_topup.universe` checkpoint (`c500`) of the latest E7.7 pull list.
- Per name: the sessions after its last cached one, through the last session **before
  today (ET)** (`servable_session`), never before the tier's first servable day. The
  Terminal refuses current-day `expiration=*` requests (HTTP 400 "Cannot fetch
  current-day data without specifying an expiration", seen 2026-10-16 20:30 ET), so the
  20:30 run fetches through the previous session and today's lands the next night. One
  request covers a short run of sessions (E7.6 resumable download), so a normal night is
  one request per name (the card's ~25 min for 500 names assumed 3 s per request).
- Order: behind-first (the oldest cache end goes first), then pull-list priority. No new
  name starts after `max_runtime_s` (2400 s); the rest are `deferred` and go first next
  night. A missed night needs no catch-up logic: each name resumes from its own last
  session. Measured on the free tier 2026-10-15: one 3-session request took 9 s (AAPL)
  to 38 s (SPY), so a night may cover only part of the 500; since one request fetches
  up to 7 missing sessions, a name updated every other night costs the same per run and
  the cache still keeps up (check `deferred` in the run summary).
- Then: raw daily close + volume for the fetched names (Alpaca SIP, batched), and the new
  sessions' `theta_backfill` IV points for names whose series is already seeded.
- Terminal not listening: run `skipped` with `terminal_down`, and one `[Routines]` notice
  per day (`routine_state history_topup:terminal_down_notice`). Never a failure. Every
  fetched name erroring is a failure (the usual `[Ops]` alert).

Summary examples (a 2026-10-16 20:30 run): `500 names current through 2026-10-15`, `498/500 behind names topped
up through 2026-10-15, 498 sessions added · theta_backfill +498 IV rows`. Knobs: the
`history_topup:` block in `config/routines.yaml` (change by PR; not registry-tunable).

    .venv/bin/arc routines run history.topup --db <scratch> --no-slack   # rehearse

**IV source `theta_backfill`.** IV30 per ticker-day from the cached ThetaData quoted chains
(NBBO mids, 2020 → now), with the live cm30 method: the E7.16 `data/option_stats/daily`
value as-is, and sessions newer than that file computed with the same `ticker_stats`
code (method `theta_quoted_cm30` / `theta_quoted_cm30_topup`). A session with a close but
no quoted expiry in 7–75 DTE gets an `iv_skips` row; one whose close isn't cached yet is
retried. Rows are append-only and never rewritten.

Our series takes, per day, the first source of `iv_series_sources` that has a row:

    iv_series_sources: [alpaca_cm30, theta_backfill, alpaca_backfill]   # ArcSettings default

`optionstrategist` is never part of it. Change the order by PR; it is not
registry-tunable. The pre-market `iv.backfill` counts every series source, so a name
seeded by `theta_backfill` is no longer short and costs no Alpaca requests.

**Seed (owner-approved one-off on the live DB; rehearse on a copy first).** No network:

    sqlite3 data/arc.db ".backup <scratch>/arc-theta.db"
    .venv/bin/arc iv backfill --source theta --universe c125 --db <scratch>/arc-theta.db
    .venv/bin/arc iv backfill --source theta --universe c500     # live, after approval

Also `--tickers A,B|watch` or `--tickers-file F` (one per line, `#` comments), plus
`--since/--until` and `--data-dir`. The report prints rows per source before → after.
Run `arc history stats` (E7.16) first for any name whose `option_stats/daily` is missing;
the seed computes those sessions itself otherwise, which is slower.

## E26.3 nightly backtest study runner (D121)

**Routine `backtest.studies`** (21:30 ET slot on trading days, background lane, `ttl: 2h`,
`stuck_after: 60h`). It works the queue `approve BT-<n>` fills (`data/backtest/queue.json`,
E26.2) inside the study window: 21:30 → 08:30 ET, and a night followed by a weekend or
holiday runs to the next session's 08:30 (normally Mon 08:30). Such a night is the only run
until the next session, so with an empty queue it re-reads it every `idle_poll` (10 min)
instead of ending: a study approved on Saturday starts that night.

- **One study at a time**, oldest approval first. A queued study whose spec
  `config/backtest_studies/BT-<n>.yaml` is not on `origin/main` yet is passed over
  (`skipped: spec_unmerged`) and retried later. A committed spec whose hash differs from
  the queued one marks it `failed`.
- **Ladder:** `c125_dev` → `c500_dev` → `holdout` (on the spec's last ladder universe; a
  `[c125]`-only spec goes `c125_dev` → `holdout`). Each rung is `arc backtest study run`
  in a child (`nice 10`, `--workers 6`), its log appended to
  `data/backtest/runs/BT-<n>/runner.log`. The holdout needs no owner step; the E7.12 ledger
  refuses a second holdout of the same spec.
- **Clear dev fail:** every treatment × profile row of a dev rung is a non-switch with CI
  upper bound < `fail_rule.ci_hi_below` (0) and a worse primary metric → the study is
  `stopped`, the holdout is never spent.
- **Fit-or-defer:** a rung starts only if the time left covers its estimate: the median
  `runtime_s` of the ledger's rows for that phase × universe (this study's, else any) ×
  `runtime_margin` (1.2). No history → it starts and may be interrupted. For a spec with a
  `robustness` grid (E7.20) each row is rescaled by its measured walk-only cost
  (`grid.walk_s_per_cell`): its runtime minus its own extra-cell walks plus the cells this
  rung walks × that per-cell cost.
- **Window end:** SIGTERM to the child's process group, SIGKILL after `kill_grace` (120 s).
  `study run` exits 143 with **no ledger line** (the ledger line and the report are written
  together with SIGTERM held). The rung is recorded `interrupted` and reruns from the start
  next night; the menu cache it filled makes that faster.
- **`history.topup` still running** at the slot: waits up to `topup_wait` (30 min), then
  the night is `skipped`.
- **#arc-analyst:** one line per rung done, clear-fail stop, failure (last log line + log
  path) and holdout verdict. Interrupts, deferrals and owner stops post nothing (they are
  in the run summary).
- Summary example: `BT-8 c125_dev done; BT-8 holdout done; queue: queue empty`.

Knobs: the `backtest_studies:` block in `config/routines.yaml` (change by PR; not
registry-tunable).

    !arc config set routines.backtest.studies.enabled off   # pause the routine (owner)
    @hermes stop BT-<n> <why>     # #arc-analyst: stop one study (arc backtest study stop)
    .venv/bin/arc backtest study queue                      # status, rung, nights, ETA

A stop lands at the runner's next check (`poll`, 30 s): it terminates the running child and
marks the rung `stopped`. To work the queue by hand (e.g. after a pause), with the window
ending N minutes from now and the event lines printed instead of posted:

    .venv/bin/arc backtest study night --minutes 60 [--slack]


## E7.20 robust study protocol (D125)

A BT study may pre-register a **robustness grid** so a treatment has to win under the
unknowns live differs on (who sets the stance, what fills cost), not only under the sim's
own assumption set. Optional `robustness:` block in `config/backtest_studies/BT-<n>.yaml`
(`{}` = the defaults; the block is in the spec hash, a spec without it keeps its old hash
and today's verdict exactly):

    robustness:
      stance: [trend_v2, noisy_0.35, lagged_5, market_v2]   # must include trend_v2
      slippage_x: [0.0, 0.25, 0.5]                          # fill at mid ± x × spread
      min_cell_win_frac: 0.75
      max_cell_loss_ci: no_cell_ci_hi_below_0

- **Stance proxies** (`arc/backtest/stance.py`, pure and seeded; each maps (ticker, session)
  to bull / bear / sideways from data ≤ that session): `trend_v2` (the sim's own label, the
  control proxy), `noisy_0.2` / `noisy_0.35` (trend_v2 flipped once per (ticker, ISO week)
  with probability p, RNG seeded by (spec hash, ticker, week): a bull/bear flips, a sideways
  turns bull or bear), `lagged_5` (the label 5 sessions earlier), `market_v2` (SPY's label
  on every name; needs SPY closes), `both` (no stance filter: every direction competes).
  `live_llm` is reserved for E7.22 and refused.
- **One build per arm overlay serves every cell.** Each candidate is tagged with the
  stances it is a top pick under (the menu, ranking and filters for a stance are exactly the
  untagged build's for a session with that trend label) and carries its outcome at every
  grid x (exit timing is found once on mids and quoted spreads, only fills differ). The menu
  cache key is unchanged (golden test), so E7.18/E7.19 cached menus still resolve. A cell is
  then one walk: `stance_of` picks the proxy labels, `fill_x` the outcome.
- **Verdict** per profile × treatment: `switch` = the D25 rule says switch on the control
  cell (`trend_v2@<sim slippage_x>`) **and** treatment − control P&L diff > 0 in ≥
  `min_cell_win_frac` of the cells **and** no cell's bootstrap CI upper bound < 0;
  `fragile` = the control cell switches but the grid fails; else `keep`. For a robust spec
  the ledger's `verdicts.<p>.<t>.switch` is the robust call (old readers can't cite a
  fragile arm), plus `robust_call` and `grid`; the D25 fields (`pnl_diff`, CI, sub-periods)
  stay the control cell's.
- **Ladder:** the full grid runs on the first ladder rung (C125 dev). C500 dev and the
  holdout run the control cell plus the worst non-control cell per profile × treatment of
  the latest full-grid row of the same spec hash (no such row → the full grid).
- **Ledger:** `cells` = profile → treatment → `<proxy>@<x>` → `pnl_diff`, `ci_lo`, `ci_hi`,
  both arms' net P&L and trade counts; `grid` = `scope`, `control_cell`, `cells`,
  `build_s`, `walk_s`, `walk_s_per_cell`. Both keys are absent on a spec without a grid.
- **Report:** a `## Robustness grid (D125)` heat-table (▲ won, ▼ CI below 0) with the
  timing line, and one `robust: switch | fragile | keep` line per treatment.
- A grid with `backtest.direction_tilt > 0` is refused (tilted ranker keys follow the
  ticker's own label, not the proxy).
- The Analyst reads `fragile` and cites only `switch` holdouts as evidence (its BT-ref
  validator rejects a fragile holdout).

E7.18's spread-to-premium cap is available to studies as the backtest-only knob
`backtest.max_spread_premium` (`config/ranking.yaml`, default off): a candidate whose Σ leg
quoted spread / |net mid| exceeds it is dropped before ranking, so the next-ranked
candidate refills the slot.

## E7.22 live ↔ sim reconciliation (D125)

**Routine `backtest.recon`** (Sat 10:00 ET, background lane, `ttl: 2h`, `arm: all`): reads
the audit store **read-only** (`mode=ro`) plus every D69 arm store recorded under
`routine_state experiment_arm:*`, replays what live did through the sim on the ThetaData
EOD book (`HistoryView`, C500 data dir) and writes:

- `docs/RESEARCH/live-sim-recon.md`: the report (aggregates and our own fills only, no
  vendor rows, D84). Every estimate prints n and its 90 % seeded bootstrap CI;
  `insufficient` = n < 2 or CI half-width > 0.25 x. A `paper_bias` note states that paper
  fills are a lower bound on live slippage.
- `docs/RESEARCH/studies/reconciliation.json`: the Analyst's existing E7.14/E7.15 drift
  slot (`drift_lines`; kind × regime rows + a `summary` list). No second slot.
- `data/backtest/recon/recon.json` (every row) and `live_llm_stances.json` (the E7.20
  `live_llm` stance series), gitignored.

Sections (All / Stocks / ETFs each):

1. **Slippage** `x = (fill − mid) / spread`, pay convention (+ = cost), per kind / side /
   sleeve / time-of-day / ladder step / arm / pre-post D128 switch. NBBO sources: opens
   `market_contexts.payload.legs[].bid/ask` (`quotes_as_of` = submit time); D101 re-gated
   fills (`executions.detail` "re-priced") the `order:band_moved` decision's `mid` /
   `far_touch`; closes `proposals.structure_json.legs[].premium` (review mid) + the D24
   band (`2 × (band_hi − band_lo) / execution_band_reach`, an upper bound on x). `x_eod` =
   the same fill vs that session's EOD closing NBBO, which is what the sim's
   `slippage_x` stands for; the proposed `backtest.slippage_by_kind` comes from it.
   **Report only**: the owner flips the knob.
2. **Candidate overlap**: the E7.19 sim menu (`_sim_menu`, every sleeve window of the
   day's profile) for each live open proposal; `exact` / `same_expiry` / `nearest` /
   `kind_absent`, rank under each ranker within the menu of live's direction, the sim's top
   pick (trend_v2 stance, the day's menu measure). The profile per day comes from
   `run_manifests.payload.account_profile`; the menu measure from an applied
   `config_changes menu_measure` override, else `config/exits.yaml` at the manifest's
   `git_sha`.
3. **Exit timing**: each closed `open_structures` row re-entered at its legs' EOD fills and
   walked by the sim's own `arc.backtest.sim.exit_walk` (EOD and with the intraday range
   proxy). `err = live − sim` splits exactly into `pricing gap` (live − the sim's fills on
   live's own entry and exit days) and `timing gap` (live's exit day vs the sim's rules).
4. **Stance gap**: Research's `decisions.payload.stance` (persona research, stage
   shortlist, `shortlisted`, last per ET day) vs `trend_v2` (ticker), `market_v2` (SPY) and
   `m1_direction` (`unknown` until a live M1 shadow series exists).

Run by hand (any store, outputs anywhere):

    .venv/bin/arc backtest recon [--since 2026-10-19] [--arm control|all] \
        [--db data/arc.db] [--out DIR] [--report MD] [--reconciliation JSON]
    .venv/bin/arc routines run backtest.recon --no-slack   # the routine, as scheduled

`!arc config set routines.backtest.recon.enabled off` pauses it. It never changes a
config default and never writes the store; a run takes ~2 min on a week of live data.


## E27.1 ML feature store (D126)

One point-in-time feature library for the ML programme. `arc/ml/features/compute.py` holds
every formula (pure, no I/O); two adapters build the same inputs:

- `adapters/history.py`: `data/underlying_ohlc`, `data/option_stats/daily`,
  `option_stats/earnings_events.parquet`, the PIT universe membership and
  `config/backtest/macro_calendar_2020_2026.yaml`.
- `adapters/live.py`: `data/arc.db` read-only. Daily bars from `market_tape` (the loop's
  recorded `history_bars` 1Day payloads; per date a SIP-feed payload beats the feed-less
  spot reads on the IEX quote feed, E27.1a, then the newest wins), IV30 from `iv_daily` (`IvStore.series`), ATM
  spread and session volume from the last `chain_snapshot` of each ET session, the Finnhub
  calendar from `raw_docs` (`earn_src = 2`; reaction day = report day for bmo, next session
  otherwise), open structures for the portfolio group.

The registry (`registry.py`) lists every feature with its group, window, sources,
`available_live` and null policy. `FEATURE_SCHEMA_VERSION` hashes the registry and the bytes
of `compute.py`, so any formula or spec edit changes it; `require_schema()` refuses a
mismatch. Features with `available_live = False` (IV60, front IV, term slope, 25-delta skew
and wings, two-sided %, OI, PIT-universe breadth/dispersion/correlation) stay in research
panels but are dropped by `default_model_features()`. Free-tier OI days carry
`oi_missing = 1` and NaN OI, never a stale value. Credit/rates is not in v1: nothing live
stores HYG/TLT daily bars.

Every window is window-local (ATR14 = 14-session mean true range, drawdown vs the rolling
252-session high, flip age capped at 120), so a ~300-session live read and a 2019→ history
read give the same number.

    .venv/bin/arc ml features list [--json]
    .venv/bin/arc ml features build --universe c500 --from 2020-01-02 --to 2026-10-09
    .venv/bin/arc ml features parity --day 2026-10-09 --sessions 5 --tickers AAPL,MU,NVDA,SPY

`build` writes `data/ml/features/v<schema>/date=<d>.parquet` (one panel per session) plus
`manifest.json`; it is resumable (existing dates are skipped, writes are atomic) and a schema
change starts a new `v<schema>` directory. Run it outside 21:30–08:30 ET or with no
`data/backtest/queue.json`, under `nice -n 10`. `parity` exits 1 when a feature is over its
tolerance (`arc/ml/features/parity.py`: price/market/calendar features exact to 1e-9; IV
and chain-liquidity features carry a documented vendor tolerance).

`scripts/loss_anatomy_features.py` (E7.18) now imports its formulas from `compute.py`
("promote, don't copy"); `tests/test_ml_anatomy_golden.py` pins its output, regenerate only
for an intended formula change with `ARC_REGEN_GOLDEN=1`. ML deps: `uv sync --extra ml`
(scikit-learn, lightgbm; imported lazily).

## E27.2 Model M1: move & vol distribution forecast (D126)

`arc/ml/m1/` forecasts, per ticker and day, calibrated quantiles {5, 10, 25, 50, 75, 90,
95}% of the h-session log return and realised vol, h ∈ {5, 10, 21, 42}. Structure
agnostic; **never a gate input** (import-linter: `arc.gate` may not import `arc.ml`).

- `targets.py`: forward labels from OHLC cut at the dev end (`log_ret_h`, `rv_h`,
  `max_up_h`/`max_dn_h` in σ units, `move_vs_implied_h`).
- Baselines live in the feature store (`compute.m1_baseline_frame`): `har_rv_h{h}` (HAR
  per horizon), `hq_q{p}_h{h}` (trailing 252 standardised h-session returns × HAR vol) and
  `history_short`; plus HAR-IV and the IV lognormal (`baselines.py`).
- `train.py`: pooled LightGBM quantile models on a vol-standardised target, walk-forward
  test 2022 / test 2023 (purge h + 5-session embargo), cross-fitted CQR on the 252
  sessions before each test cut, and the pre-registered keep rule per target (both years,
  DM p < 0.05, coverage error ≤ 3 pts) — else that target ships its baseline.
- `predict.py` is pure (features → quantiles → the published `m1_*` features); the
  Student-t tail fit also feeds `path_params()` for the MC hook.

      nice -n 10 .venv/bin/arc ml m1 train --data data [--report docs/RESEARCH/ml-m1.md]
      .venv/bin/arc ml m1 report --model data/ml/models/m1/<version> [--card <path>]

Needs the `ml` extra (`uv sync --extra ml`; CI doesn't sync it, so the booster tests
skip there). On macOS lightgbm also needs OpenMP: `brew install libomp`. The shipped
artefact is diagnosed and pre-registered: change `FOLDS`, `LGB_PARAMS`, `NUM_ROUNDS`, the
keep rule or the CQR scheme only with a new pre-registration (it changes the version).

`train` reads dev only (2020-01 → 2023-12; `HoldoutReadError` past it) and writes
`data/ml/models/m1/<version>/`: LightGBM text dumps (`lgbm/*.txt`, sha256 in
`manifest.json`), the manifest (targets, CQR offsets, HAR-IV coefficients, windows,
config hashes, data digest, code sha), `features.json`, `FEATURE_SCHEMA_VERSION`,
`eval_*.csv`, `timings.json`, `model_card.md` and `oos_m1_features.parquet`
(out-of-sample m1 features for 2022–2023, for M2 and the backtest). The version hashes
the feature schema, data digest, params and protocol, so the same data rebuilds the same
directory byte-identically. Same resource etiquette as the feature build (no
`data/backtest/queue.json`, `nice -n 10`, 6 threads). `load_model()` refuses a stale
feature schema.

**MC hook.** `ExitModelConfig.path_vol = "m1"` moves the paths at `M1PathParams.sigma`
with Student-t(ν) shocks; `drift_source = "m1_median"` adds M1's median drift. Both apply
only when the caller passes `m1=` to `model_exits`; otherwise `m1` falls back to
`realized_forecast`. Defaults are unchanged (and `drift_source` is omitted from config
dumps at its default, so menu-cache and overlay hashes do not move). The backtest
selects it per arm (E27.5).

**Stance proxy.** `m1_direction` (+1 / −1 / 0 = sign of the h21 median when |median| >
0.25 × IQR) and `predict.m1_trend_labels()` (bull / bear / sideways) are the M1 proxy
for the E7.20 grid; `arc/backtest/stance.py` does not exist yet, so E7.20 registers it.

## E27.3 Model M2: calibrated candidate outcome model (D126, D133)

Per candidate × day (one E7.21 ledger row): `p_win`, `p_stop` (isotonic-calibrated),
`e_r` (Huber regressor on R = net P&L ÷ max loss, so credit and debit share a scale),
`r_q10/q50/q90` (sorted quantiles), `e_days`, plus `e_r_mix = p_win·E[r|win] +
(1−p_win)·E[r|loss]` as the cross-check. Research only: **never a gate input**
(import-linter), nothing live reads it until E27.4 (shadow) and E27.5 (arms).

- **Families.** One pooled LightGBM per family: `credit` = the `margin` ledger (credit
  verticals, condors and the margin profile's debits), `debit` = `cash_debit`. No ticker
  id; candidate features are scale-free (EV/premium/cost ÷ max loss), plus `kind`,
  sleeve, direction, regime, the D128 filter code, `credit_only` and the D131 verdicts.
  M1 outputs are not features (the registered M1 ships its baselines, which are already
  panel features).
- **Harness** (`arc/ml/validate.py`, numpy/pandas only, reused by E27.6): expanding
  walk-forward → test 2022, test 2023; purge rows whose `label_end_date` reaches the
  embargo; 10-session embargo; inner split = the last train year with the same purge;
  weights `1/(1+n_concurrent)` normalised per day × the subsample's inverse keep.
- **Selection** (pre-registered): grid leaves {15, 31, 63} × min_data {200, 1000},
  lr 0.03, feature/bagging 0.7, early stopping on the inner fold; log-loss for the
  classifiers, per-day IC for `e_r`; quantile/days/conditional regressors reuse the `r`
  point. Every config is in `eval_configs_tried.csv`.
- **Calibration** (`arc/ml/calibrate.py`): weighted PAV on the inner model's
  out-of-fold scores of the last train year, applied to the booster refit on the whole
  train window (shipping the inner booster instead scored worse in 3 of 4 dev
  fold-years). Per-kind map only when the
  kind's ECE > 2× the family's and above the binomial noise floor, shrunk by
  `n_eff/(n_eff+2000)`.
- **Promote rule `m2_promote`** (both dev test years): log-loss < logistic and <
  managed PoP; `e_r` IC > 0 with NW t > 2; `ml_er` replay beats the incumbent
  (`managed_net_ev`) on net **and** max DD. Pass → `shadow`, else `candidate`.
- **Replays** (`arc/ml/m2/replay.py`): research replays (D121) through the
  `run_sim(key_override=…)` hook on the E7.19 C500 sim; uses `ml_er` (rank by `e_r`),
  `ml_er_pos` (skip `e_r ≤ 0`), `ml_pstop` (skip `p_stop ≥ τ`, τ = 80th pct of
  train-window `p_stop`), against `incumbent` and the width rankers; scores are the
  fold's out-of-sample scores, coverage reported.

Commands (`ml` extra, `brew install libomp` on macOS; same etiquette as M1: no
`data/backtest/queue.json`, `nice`, 6 threads, ~45 min per replay year on 6 workers):

      .venv/bin/arc ml m2 train [--family credit,debit] [--overlay cfg.yaml] [--no-replay]
      .venv/bin/arc ml m2 report --version credit/<v> --version debit/<v>
      .venv/bin/arc ml registry list | verify <family> <version>
      .venv/bin/arc ml m2 holdout <family> <version> --reason "<why>"   # once; owner
      .venv/bin/arc ml promote <family> <version> --actor <owner id>     # owner only

**Registry** (`arc/ml/registry.py`, `data/ml/models/<family>/`): `models.json` (stdlib
JSON for the Tower), append-only `promotions.jsonl` and `holdout_reads.jsonl`; each
version dir carries `manifest.json` (sha256 per file, `verify` re-hashes), boosters,
`calibrators.json`, `features.json`, `feature_groups.json`, `vocab.json`, `eval_*.csv`,
`oos_scores.parquet` and `folds/<fold>/` (the fold models the replays use).
Candidate → shadow is automatic on the rule; shadow → champion is owner-only and needs
a logged holdout read of that version (D133: the holdout is read only at promotion). A
second holdout read of a family needs `--actor <owner> --ack "OWNER UPDATE: holdout
re-read ok"`. `--overlay` (D133 studies) overrides params, grid, features and
calibration; unknown keys and any `decision_rule` other than `m2_promote` are refused;
the overlay is in the config digest, so it changes the version id.

## E27.4 ML live shadow scoring, nightly refresh, monthly retrain (D126, D140)

Shadow only: nothing here is a gate, sizing, ranking or prompt input (import-linter
contract `arc.ml.* never imported by the decision path`). Every step fails open.

- **`ml.score` in `quant.open`** (`ARC_ML_SHADOW`, registry `ml.shadow`, default on):
  the menu is scored with the serving M2 bundle of the account profile's family
  (`margin` → `credit`, `cash_debit` → `debit`; champion, else the newest shadow) and
  an `ml_scores` context entry is written; journal rows carry `ml_scores_id`, outcomes
  copy `ml_p_win/ml_e_r/ml_p_stop/ml_model_version` at entry (migration 041). The
  approval card shows `ML (shadow): …` (`ml_card_line`, display only).
- **`ml.refresh`** (20:45 ET trading days, after `history.topup`; `arc/ml/refresh.py`):
  the day's live feature panel (`data/ml/live/features/v<schema>/`), the M1 next-day
  read (`data/ml/live/m1/`), feature drift (PSI of the last 20 live sessions vs the
  serving model's train window), score drift (live `ml_scores` vs the model's backtest
  `oos_scores` of the same calendar month, all and per kind), parity on the newest
  session both stores hold (the history store is first extended to the cache's last
  session; `atm_spread_pct` and option volume are known live ≠ EOD gaps, see the E27.1
  tolerances) and the `data/ml/health/<day>.json` record. A run that writes no health
  record fails; any other step error is listed in the summary and the record. A parity
  breach opens one informational ops alert per day, `ml:parity_breach:<day>`, naming
  the features over tolerance (recorded resolved; it never fails the run).
- **`ml_health` record, `schema` 2** (stdlib JSON; E27.8 Analyst ML LIVE and the E27.9
  Tower Model tab read it): `coverage` (+ `by_split.{all,stocks,etfs}`), `calibration.
  {all,stocks,etfs}.{p_win,p_stop,e_r}`, `feature_drift`, `parity` (+ `breached`),
  `score_drift.{all,by_split.{stocks,etfs},by_kind}`, `serving`, `refresh`,
  `last_retrain`. Stocks / ETFs split on `ETF_UNDERLYINGS`; every slice carries its n
  and says `insufficient` below 30.
- **`arc ml monitor [--db P] [--day D]`** renders coverage, live calibration (n and CI;
  `insufficient` below 30 closed trades), drift, parity and the last retrain from the
  nightly record (recomputing what the record lacks), each split All / Stocks / ETFs.
- **`ml.retrain`** (first Saturday 10:00 ET; `arc/ml/retrain.py`, D140):
  1. extends the E7.21 ledger to the history cache's last session (candidates through
     `data_end − 62 d`; clears the open year's `_done` markers once and resumes from
     `_extend.json`; stops at `stop_at` 21:00 ET before the E26.3 window). An unfinished
     extension posts one line and skips; the next run (or `arc routines run ml.retrain`)
     resumes it. ~106 s per ticker-year per worker, so a full C500 year is ~2.5 h on 6.
  2. plans the rolling window: gap = the longest settled label span (≥ 45 d), holdout =
     the last 6 completed months resolved before `data_end − gap`, train = 2020-01-01 →
     `holdout_start − gap` (`arc ml retrain --plan` prints it).
  3. retrains M1 and M2 per family on that window (`holdout_reason` lets the dataset
     guards pass 2024+ rows; nothing past the train end is read for training).
  4. scores the candidate and the serving incumbent on the holdout, gates pass/fail on
     the All slice (n ≥ 30), writes `rolling_holdout.json` in the version dir and a
     `kind: rolling` row in `holdout_reads.jsonl`, registers `candidate` only and posts
     one line to #arc-analyst.

  The training step runs as a child `arc ml retrain --json` (nice 10, `max_runtime_s`
  4 h) with `DYLD_LIBRARY_PATH` pointing at the `libomp` scikit-learn's wheel bundles,
  so it works on the Mac mini without Homebrew's `libomp` (lightgbm's rpaths only look
  in `/opt/homebrew` and `/opt/local`). An M1 failure is reported and M2 trains on the
  newest M1; every family failing fails the run. By hand on macOS without Homebrew's
  libomp, prefix the CLI with
  `DYLD_LIBRARY_PATH=.venv/lib/python3.12/site-packages/sklearn/.dylibs`.

  Commands (`ml` extra; no `data/backtest/queue.json`):

      .venv/bin/arc ml refresh --db data/arc.db [--day D] [--no-extend-store]
      .venv/bin/arc ml retrain --plan
      .venv/bin/arc ml retrain [--extend-ledger] [--families credit,debit] [--no-m1]
      .venv/bin/arc ml promote <family> <version> --actor <owner id>   # owner only

  A rolling-gate-passed candidate is promotable directly to champion; one whose newest
  rolling read failed is refused. The D84 one-time holdout read of the E27.3 versions
  is unaffected (`holdout_reads()` skips rolling rows).

## E27.6 Deep-learning challengers vs M2 (D126)

Research only (`arc/ml/dl/`, torch via the optional `ml-dl` extra, imported lazily;
nothing live imports it, and `tests/test_ml_dl.py` checks that the live scorer
modules load without `arc.ml.dl` or torch). Challengers per family, trained on the
**registered M2 version's own frame** (digest checked against its manifest) with the
E27.3 harness (walk-forward folds, purge, embargo, weights, inner split, isotonic
calibration, `eval_rows`, `ml_er`/`ml_pstop` replays):

- `mlp`: ResNet-MLP on the quantile-normalised M2 features (+ missing flags, category
  embeddings), 5 seeds averaged;
- `ft`: FT-Transformer on the same inputs, 3 seeds;
- `temporal`: ResNet-MLP + a dilated 1-D CNN over the ticker's last 60 sessions
  (ret, range, gap, RV20, IV30, term slope, 25Δ skew, volume / option-volume vs 20d,
  SPY ret + IV30, observed flag);
- `surface`: ResNet-MLP + a small CNN over that day's IV surface (7 Δ buckets × 6 DTE
  buckets 10–75, ln IV / shape vs ATM-30 / mask), built from the quoted marked chain;
  cache `data/ml/dl/surfaces/v1/` (aggregates only);
- `stack`: logistic/linear blend of M2 + the fold's best DL challenger (picked on the
  inner-validation IC), fitted strictly ex ante per test quarter.

All settings are pre-registered in `arc/ml/dl/config.py` (no search). Decision rule
`dl_promote`, per family, both dev test years: log-loss below M2, `e_r` IC above M2
with NW t > 2, and the `ml_er` replay beats M2's on net **and** max DD. A pass would
still need the absolute `m2_promote` rule before any shadow/holdout step. The surface
is also tested as an M1 input (`move_vs_implied_h21`, same net with/without it).

      .venv/bin/arc ml dl train [--family credit,debit] [--challenger mlp,ft,temporal,surface] \
          [--no-replay] [--no-m1] [--workers 6]          # data/ml/dl/dl-<hash>/, resumable
      .venv/bin/arc ml dl report data/ml/dl/dl-<hash>      # → docs/RESEARCH/ml-dl-challengers.md

Install: `uv sync --extra ml --extra ml-dl`. Same etiquette as M2 (no
`data/backtest/queue.json`, `nice -n 10`, ≤ 6 workers). CPU runs are byte-deterministic
(tested); MPS runs (`ft`, `temporal`, `surface` default to `auto`) are not, so the report
gives the seed spread instead.


## E29.1 Robinhood MCP client: login, status, tools (D142)

`arc/broker/robinhood/` talks to Robinhood's Agentic MCP
(`https://agent.robinhood.com/mcp/trading`) as JSON-RPC over streamable HTTP, from
deterministic code only. The MCP is never registered in a Hermes or Claude profile;
`hermes/hooks/arc-gate` keeps blocking every `*robinhood*` tool (E13.11).

- **Allow-list (v1, read + simulate):** `get_accounts`, `get_portfolio`,
  `get_equity_positions|orders|quotes|historicals`, `get_option_chains|instruments|
  quotes|historicals|positions|orders`, `get_trade_approvals`,
  `get_trade_approval_setting`, `review_option_order` (limit only, 1–4 legs). Any other
  name raises before a token is fetched. E29.4 promotes exactly three **gated
  writes**, sent only through `McpClient.call_write` (once, never retried):
  `place_option_order` (refused before `LIVE_ORDERS_NOT_BEFORE = 2027-01-04` ET, a
  code constant, and while `live.orders_enabled` is off), `cancel_option_order` and
  `decline_trade_approval` (Arc's own pending approvals only). Exercise, replace,
  equity/crypto orders and watchlist/alert/scan writes are never allowed.
- **Account pin:** `ARC_ROBINHOOD_ACCOUNT=<number>` in `~/.arc/live.env` (owner writes
  it; mode 0600). Injected into every call that takes `account_number`; a different
  caller-supplied number raises. Shown only as `••••1234`. From `get_accounts` only
  the pinned, `agentic_allowed` row is kept.
- **Tokens:** `~/.arc/robinhood/` (0700): `tokens.json`, `state.json` (0600, atomic
  writes), `refresh.lock`. Refresh tokens are single-use, so refresh is single-flight
  across processes (`flock`). A rejected refresh (4xx) sets `state.json` `auth:
  expired` and every call refuses until the next login; network/5xx failures leave the
  pair untouched. Tokens are never logged or printed.
- **Schema drift:** sha256 of the allow-listed tools' `inputSchema`, pinned in
  `arc/broker/robinhood/schema_lock.json` (from the hand-built
  `tests/fixtures/robinhood/tools_list.json` until E29.2 re-pins it from the live
  server).

Commands:

      .venv/bin/arc robinhood login [--no-browser]   # owner, once: browser sign-in
      .venv/bin/arc robinhood status [--offline] [--json]
          # token age/expiry, pin last-4, agentic_allowed, type, option level,
          # approvals on/off, schema hash vs lock; exit 0 only when all is well
      .venv/bin/arc robinhood tools [--snapshot <path>] [--write-lock]
          # server tools vs the allow-list; E29.2 snapshots the live tools/list


## E29.3 Robinhood market data: real-time option quotes (D142)

`arc/data/robinhood.py` (`RobinhoodMarketData`) serves option chains and quotes from
the Robinhood MCP behind the same `MarketDataProvider` protocol as Alpaca. The
switch is `options_quote_source` (`ARC_OPTIONS_QUOTE_SOURCE`, registry key of the
same name):

- `alpaca` (default, paper): the Alpaca provider behind the E2.5c OI merge
  (Robinhood open interest only; quotes stay Alpaca's). Off-vs-on is proven in-process in `tests/test_data_robinhood.py`.
- `robinhood`: chains, quotes, OI and volume from Robinhood; history bars stay on
  Alpaca (regime/VWAP keep their feed) and fall back to `get_equity_historicals`
  only when no Alpaca keys are set. `ARC_ENV=live` forces `robinhood` (a set
  `alpaca` is overridden with a warning), because the live venue prices on its own
  quotes. The scan (`arc/pipeline/env.py`) and the ladder's re-quote
  (`arc/broker/ladder_job.py`) both follow the switch.

How it reads:

- **Tools (allow_read, no account number):** `get_option_chains`,
  `get_option_instruments` (paged, 100 rows), `get_option_quotes` (≤ 20 UUIDs per
  call), `get_equity_quotes`, `get_equity_historicals` (`DATA_TOOLS` in
  `arc/broker/robinhood/data.py`). The data client is built with no account pin, so
  any account-bound tool is refused before the network. Only
  `arc.broker.robinhood.data.market_data_client` opens `~/.arc/robinhood/`.
- **OCC ↔ UUID map:** table `robinhood_instruments` (migration 042), filled by every
  chain listing and by single-leg lookups (one `get_option_instruments` call per
  unknown leg, then cached). No TTL: E29.2 saw no remap; a new UUID for an OCC
  replaces the old pairing. Kept across store resets (market reference data).
- **Provenance per field:** `quote_source="robinhood"`; `iv_source` /
  `greeks_source` = `robinhood`, or `arc` when Robinhood left them null and Arc
  solved BSM from the mid; `oi_source="robinhood"`. All three new fields are left
  out of dumps when unset, so Alpaca and recorded payloads are unchanged.
- **Freshness:** `updated_at` (ns ISO, UTC) → `quote_timestamp`; the shared rules
  in `arc/data/quality.py` (same as Alpaca) flag `zero_bid`, `missing_greeks` and
  `stale_timestamp` (> 900 s). An id Robinhood omits from `results` (new listing
  off-hours) becomes a contract with no quote, flagged `stale_timestamp` +
  `missing_greeks`; the scanner skips it and `price_structure` refuses it.
- **Volume:** Robinhood's `volume` is the current session's, labelled `today` once
  the session opened; before the open it is unlabelled, so the scanner applies the
  full `min_volume`.
- **Rate guard:** `robinhood_calls_per_minute` (default 600, a sliding-minute cap per
  provider; not runtime-tunable). E29.2 measured no limit at 2,349 calls/min; a scan
  of 20 names needs about 60–100 calls (chain + instrument pages + quote batches).

Side-by-side check (read-only; `--db` only stores the instrument map):

      .venv/bin/arc data quotes --tickers SPY,AAPL,MSFT --source both [--dte 35] \
          [--strikes 2] [--db <scratch.db>] [--json]
          # per OCC: bid/ask, spread, quote age, IV (+ source), delta for each source


## E30.6 Index spread log (D146)

Job `index.spreads` (background, quiet, no LLM, runs while halted, paper store only)
logs quotes for $5-wide SPY, QQQ and IWM spreads at about 14, 30 and 45 DTE: puts short
at 16 and 30 delta, and a call debit long at 50 delta. It never sends an order.

- **When:** every 10 minutes, 09:30-15:50 ET, two samples 5 minutes apart. The contracts
  are re-picked each sample from Alpaca's indicative deltas, so delta stays the same
  through the day. Robinhood is read for the same legs right after.
- **Where:** `data/index_spreads/<day>.jsonl`, one line per spread per sample (gitignored).
- **Stale quotes:** a leg older than the shared 900 s limit (`arc/data/quality.py`) drops
  that source's prices; the row stays with status `stale` so it is counted.
- **Outage:** a run with no usable Robinhood quote is skipped, with one notice per day.
- **XSP (E38.1):** read right after each sample, on the expiries SPY used, into
  `data/index_spreads/xsp/`. The SPY report never reads that folder and ignores other
  tickers. An XSP failure is a miss in its own file and does not change the job's result.
- **Report:** needs 10 full sessions (each ticker quoted in 90% of the 5-minute slots).

      .venv/bin/arc data spread-report                # tables on stdout
      .venv/bin/arc data spread-report --out docs/RESEARCH/index-spread-cost.md
      .venv/bin/arc data spread-report --tickers XSP --dir data/index_spreads/xsp


## E29.11 Earnings-date cross-check: Robinhood next to Finnhub (D143)

Job `earnings.robinhood` (06:20 ET, trading days; a missed slot runs until 09:20) asks
Robinhood for the next 30 days of reports for the active list, core tier and open
underlyings (ETFs left out) in one `get_earnings_calendar` call. It writes one
`earnings_dates` context entry per run: per stock both dates, Robinhood's before-open /
after-close time and verified flag, and `agree` / `differ` / `robinhood_only` /
`finnhub_only`. Old entries are superseded, not deleted. Nothing goes to `raw_docs`,
because `next_earnings()` reads every `earnings` row there.

- **Posts (#project-arc):** at most one `[Ops] Earnings dates disagree` line a day, only
  for a new or changed disagreement. After 20 logged sessions, one summary: which source
  matched the 8-K Item 2.02 filing date, and which short-premium opens Robinhood's date
  would have blocked.
- **Gate switch:** `earnings_robinhood_gate`, default off (Finnhub alone). On,
  `earnings_blackout` uses the earlier of the two dates. It can only block more: a stock
  Finnhub has no date for stays unknown and blocked. Turn it on with
  `!arc set earnings_robinhood_gate on`. It covers propose, the ladder re-gate, swap
  opens and the ML shadow menu. Risk's prompt facts and the held-position display still
  show Finnhub's date; neither decides the blackout. Backtests have no Robinhood history.
- **Source alert `feed:earnings_robinhood`:** opens while the last run failed or the
  newest entry (TTL 2 sessions) has expired. Check `arc robinhood status`; an expired
  login needs `arc robinhood login`.
- **Tool list:** `DATA_READS` in `arc/broker/robinhood/data_reads.py`, pinned in
  `data_schema_lock.json`, apart from the live allow-list and `schema_lock.json`. Drift
  stops this job only. After reviewing a change:
  `arc robinhood tools --write-data-lock`.

      .venv/bin/arc routines run earnings.robinhood --db <scratch.db> --no-slack


## E29.4 Robinhood broker adapter: review, shadow, place (D142)

`arc/broker/robinhood/broker.py` (`RobinhoodBroker`, registry key
`robinhood/live/mcp`) is the live venue's `BrokerAdapter`. It is built only with
`ARC_ENV=live` (the live store `data/arc-live.db`, D70) and the account pin from
`~/.arc/live.env`; every other process gets `BrokerNotAvailable`. Orders still
reach it only through `arc.execution.submit()` (gate token + approval), and
`submit()` waives its `not_paper` refusal for this adapter alone.

- **Review before place, always.** Each ladder attempt runs `review_option_order`
  first (limit, `regular_hours`, one net `price` + `direction`, all legs in one
  order, `position_effect` open/close). The answer is stored on the attempt
  (`AttemptRecord.review`) and on its intent row. A non-empty `order_checks`, an
  off-tick limit (per-instrument `min_ticks`, coarsest leg wins) or an error answer
  refuses the order (`order:venue_refused`); a multi-leg refusal raises
  `MultiLegUnavailable` and is never legged in.
- **Shadow until go-live.** Placing needs both the code date lock
  (`arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE = 2027-01-04`, ET, NEVER_TUNABLE) and
  the owner switch `live.orders_enabled` (store-only, default off, confirm code to
  turn on; an env var is forced off). Until both pass, the review is the whole
  attempt: intent `shadow`, journal `order:shadow`, execution stored `cancelled`
  with detail `shadow: …`. `McpClient.call_write` re-checks both before the place.
- **Idempotency.** `robinhood_order_intents` (migration 043) gets a row keyed by
  the attempt's client order id (sent as `ref_id`) before the review. An id already
  there is never sent again. The row is committed as `placing` (migration 044) right
  before the place is sent. Only an explicit tool / JSON-RPC error, or a refusal
  raised before any I/O, is `refused`; after a lost, truncated or unreadable answer
  the place is never retried: the adapter lists orders (by `ref_id`) and
  Arc-matching pending approvals once and adopts the single match; otherwise the
  intent is `unknown`, the ladder journals `order:ambiguous`, stops as
  `unconfirmed` and halts opens (scope `opens`). The account number is never stored.
- **Unresolved place (E29.4a).** A row in `placing` (the process died mid-place),
  `ambiguous` or `unknown` may have a real order. Re-attach and reconcile look it
  up at Robinhood again: one match is adopted; otherwise opens are halted
  (`arc:robinhood`, once per session per order) and the local order stays open as a
  reconcile mismatch (`arc:reconcile` halt). It is never cancelled locally on "not
  found". Check the order and pending approvals in the Robinhood app before
  `!resume`; there is no command yet to settle an `unknown` row by hand, so it is
  reported again at every reconcile.
- **Trade approvals.** A place answered with an `approval_id` gets the broker id
  `approval:<id>` and status `pending_approval`, which counts as open in the order
  budget, the ladder and reconcile. Approved resolves to the order whose
  `ref_id == approval_id`; declined → `cancelled`, expired → `expired`. Cancelling a
  pending approval declines it, and only one bound to an Arc intent row.
- **Waiting for the owner (E29.4b).** While an order is `pending_approval` the ladder
  only waits: it polls every 10 s or slower and sends no other step. The 60 s step
  clock starts when the approval becomes an order, so approving late still gives the
  order its full step. The wait ends at `live.approval_wait_seconds` (900 s) after the
  send or at the proposal's expiry (20 min TTL), whichever is first; Arc then declines
  the approval once. That, a decline in the app or an expiry there ends the execution:
  journal `order:approval_expired`, card `expired`, `executions.status` stored as
  `cancelled` with the reason in `detail`. Nothing is requested again. If the approved
  order does not fill in its step, the next price step asks for a **new** approval as
  long as Trade approvals are on; all waits together end at the proposal's expiry.
  Every live ladder, entry or exit, runs in its own Broker process (E29.4c), so a wait
  never holds the live tick: exits, monitor and kill switches keep their cadence.
- **Costs.** `config/costs.yaml` `venues.robinhood` overlays the base model
  (`load_cost_model(venue="robinhood")`): no commission or OCC fee, ORF only.

Intents are listed read-only from `robinhood_order_intents` on `data/arc-live.db`
(`ref_id, mode, state, detail`).

## E31.1 Entry/exit rules: `config/rules.yaml` (D146)

One evaluator (`arc.rules.evaluate.decide`) serves the backtest (`BacktestRules`) and the
live engine (`LiveRules`). Nothing calls it for trading yet; `rules:` ships empty.

**Add a rule**: edit `config/rules.yaml` only. The file's header lists the fields and
inputs. A typo, an unknown input or a non-numeric comparison fails at load. A new *input*
needs code: one entry in `INPUTS` (`arc/rules/inputs.py`).

| situation | entry rule | exit rule |
|---|---|---|
| conditions hold, all inputs usable | fires | fires |
| conditions hold, but another input is missing or stale | unknown, never fires | fires, journaled and alerted |
| a missing or stale input leaves the result open | unknown, never fires | unknown, journaled and alerted |
| conditions hold, cooldown or session limit reached | `no_fire`, `held_by` set | same |

- An input dated after the evaluation time counts as unusable, which blocks look-ahead in
  a backtest. Daily series are cut to sessions that have closed.
- FOMC / CPI inputs become unknown after the last date in the calendar the caller passes.
  `config/backtest/macro_calendar_2020_2026.yaml` ends 2026-12-09 (FOMC) and 2026-10-14
  (CPI), so a live caller must read the daily `macro_calendar` context instead. That one
  looks 90 days ahead: with no event in the window the input is unknown and entries wait.
- `daily_rule_intraday` flags a rule with `validated_on: daily_close` evaluated during the
  session. `not_validated` flags a rule with no study. Flags do not change the result.
- The alert (`exit_rule_input:<rule>:<structure>`, journal code `exit:rule_input`) is
  raised once when the problem starts and closed when the inputs are readable again.

## E31.2 Trigger watcher (D146)

`arc watch run` holds one Alpaca stream open during market hours and evaluates the rules in
`config/rules.yaml` as data arrives. **It only logs.** It never proposes or orders; an
import-linter contract keeps the broker, execution, approvals, gate, pipeline and LLM
clients out of `arc/watcher/`.

| what wakes it | what it evaluates |
|---|---|
| each new 1-minute bar (SPY, QQQ, IWM; IEX) | every entry rule for that symbol |
| leg quotes, every 30s, while a structure is open | every exit rule for each open structure |

Bars are only the wake-up. The rule inputs are the last completed daily closes (Alpaca SIP),
VIX/VIX3M (`vol_term`), 30-day IV (`iv_daily`), the `macro_calendar` context and leg quotes.
Leg quotes come from the indicative feed: enough to log a trigger, never to price an order.

**Install (owner, once, after merge):** `hermes/watcher/install.sh`. It loads the LaunchAgent
`com.projectarc.watcher`, which starts the runner every 2 minutes. Outside market hours, or
when a watcher already holds the `trigger-watcher` lock, the runner exits at once. In a
session it runs from 10 minutes before the open to the close, so a crash costs about 2
minutes. Re-run the installer after merging a change to `arc/watcher`, `arc/rules` or their
config. To remove it, use `--uninstall` and set `monitoring.watcher.enabled: false`.

**Read a session:** `arc watch log [--day YYYY-MM-DD] [--json]`. It shows bars received,
duplicates, late bars, bar delay, leg quote age and every rule event. The process log is
`data/logs/watcher.jsonl`; start-up failures go to `data/logs/watcher.launchd.log`.

**Records (`rule_events`):** one row when a rule's state changes for a symbol or structure,
and one per would-be trigger, with inputs, data time, arrival time and detection time. Fire
times are read back from this table, so a restart does not fire twice. A rule with neither
`cooldown` nor `max_fires_per_session` triggers once each time its conditions turn true.

**Probes** in `config/watcher.yaml` exercise the service while `rules:` is empty. They are not
strategies, raise no alerts and must never be wired to an order.

| problem | what happens |
|---|---|
| disconnect or refused connection | reconnect after 1s, doubling to 30s; subscribe again |
| connected but no bar for 150s | drop the connection and reconnect |
| a symbol's newest bar is older than `freshness.minute_1` | its entry rules read unknown; one `watcher_bars` alert, one post when bars return |
| an entry rule's input is missing or stale | one `watcher_input:<input>:<symbol or market>` alert |
| an exit rule's input is missing or stale | E31.1's `exit_rule_input` alert |
| no heartbeat for 5 minutes in market hours | `arc health check` raises `watcher_stale` |

**Connection limit (checked 2026-12-26 on the test account):** one connection per endpoint
and account. A second one to `v2/iex` got error 406 `connection limit exceeded`; the option
stream is a separate endpoint and connected alongside it. No other Arc code opens an Alpaca
stream, so nothing competes today. Do not run a second watcher on the production keys.

**First live session (2026-12-28, scratch store, test-account keys):** one connection from
09:21 to 16:00 ET, no errors, 396 heartbeats, 3,432 evaluations.

| | SPY | QQQ | IWM |
|---|---|---|---|
| market-hours bars Alpaca has for IEX, of 390 minutes | 389 | 370 | 388 |
| of those, received by the watcher | 388 | 369 | 388 |
| delay after the minute ended, p95 / max (s) | 0.29 / 1.59 | 0.29 / 0.88 | 0.29 / 1.59 |

- **Minutes without a bar are normal.** Alpaca builds a bar only from trades of a full round
  lot. In all 23 empty minutes IEX had only odd lots or no trade; every other minute had a
  round lot and a bar. The consolidated feed (SIP) had all 390 for each symbol.
- **The bar that ends at 16:00 can be missed.** It arrives after the close, when the watcher
  is stopping. SPY and QQQ missed it, IWM did not. No rule is evaluated at the close.
- **`freshness.minute_1` is 185s.** QQQ had no bar for 11:14 and 11:15. At the old limit of 3
  minutes that read as stale 0.01s before the next bar came in, and raised a false alert.
  Three empty minutes in a row still read as stale. This rests on one quiet holiday-week
  session; check it again once more sessions are logged.
- **`freshness.quote` (1m) is still a guess.** No structure was open, so leg quote age was not
  measured, and the exit-rule path has not run on live quotes.

**Known input gaps:** `iv_daily` had no IWM row from 2026-10-10 until E32.2 merged: `iv.record`
followed the stock active list, which holds no ETF. `iv.backfill` rebuilds those days (§E32.4).
`sessions_to_cpi` was unknown until E32.3 read the BLS CPI page (§E32.3).

## E29.5 Live runbook: ARC_ENV=live on Robinhood (D142)

> Robinhood: "You are ultimately responsible for the trades your AI agent places."
> Real orders stay locked until 2027-01-04 **and** the owner's `live.orders_enabled`;
> until then every live order is a `review_option_order` shadow.

`ARC_ENV=live` runs the same pipeline on the pinned Robinhood account and the live
store `data/arc-live.db` (D70: a live process refuses the paper store and vice
versa). Live forces `broker_venue/transport = robinhood/mcp`; an experiment arm store
never trades live. Every Slack post from a live process starts with `🔴 LIVE`.

**Live caps** (`config/live.yaml`, loaded only in live; owner 2026-12-24, option B).
Each is a registry key `live.<key>` (`!arc set live.max_opens_per_day 1`), bounded by
the code ceilings in `arc/live_limits.py:HARD_LIMITS` (an edit past them fails to load).

| key | value | where it bites |
|---|---|---|
| `per_trade_max_loss` | $500 | sizing drops contracts to fit; one contract over → no trade (`live_loss_cap`); gate `live_per_trade_max_loss` |
| `max_open_positions` | 4 | gate `max_open_positions` uses the smaller of this and the paper knob |
| `max_opens_per_day` | 2 | every open execution started this ET day counts (filled or not); gate `live_max_opens_per_day`, re-checked by the ladder right before the order is claimed |
| `max_contracts` | 1 | sizing clamp + gate `live_max_contracts` (the D70 cap also applies until the live gate) |
| `daily_loss_halt_pct` | 10% | live daily-loss halt (`>=`); paper keeps `daily_loss_halt_pct` |
| `equity_floor` | $2,000 | below it: gate `live_equity_floor` blocks opens + kill switch; closes never blocked |
| `expect_trade_approvals` | on | the Robinhood setting this stage expects (E29.9 changes it) |
| `approval_wait_seconds` | 900 | how long the ladder waits for the owner's in-app approval before it declines it (E29.4b; 60–1200) |

**Start-of-day equity.** Robinhood has no previous close, so the broker records its
own reading per ET day in `routine_state` `live_sod_equity:<date>` (baseline source
`venue_sod`): the first reading before 09:30 ET, or while flat with no Arc order
intent today. A reading with positions on during the session is never used; with no
baseline the gate's daily-loss rule refuses every open (fail closed). A deposit is
seen as a rise of `pending_deposits` and netted out; a withdrawal reads as a loss
(false halt, never a hidden loss).

**Kill switches** (every live `monitor` tick, read-only). Each raises an opens-only
halt once per ET session (actor `arc:live-kill`) and posts `[Ops] LIVE kill switch: …`:
schema-hash drift (re-pin with `arc robinhood tools --write-lock` after review), auth
expired / refresh failed (`arc robinhood login`), account pin mismatch, an intent in
state `unknown`, equity under the floor, and the trade-approval setting differing
from `expect_trade_approvals` (or unreadable). Reconcile mismatches halt opens through
the reconciler as on paper. Two more look for another AI agent (E29.5b):

- **Foreign order.** An option or equity order changed in the last 7 days, or a pending
  trade approval, that Arc did not place and that is not marked `agent_initiated: false`.
  A missing flag or a failed read also trips. The owner's own manual orders never trip.
  Check the app's connected agents, disconnect the unknown one, then `!resume`. The same
  order trips again each session until 7 days after its last change.
- **Foreign client.** Another AI client on this Mac has `agent.robinhood.com` in an MCP
  server entry (Claude Code, Claude Desktop, Codex, Cursor, any Hermes profile), or its
  config cannot be read. The alert names the client and the file, never the contents.
  Remove the entry (or fix the file), then `!resume`.

The scan cannot see cloud connectors (claude.ai, ChatGPT, Grok), other machines, a config
folder moved by `CLAUDE_CONFIG_DIR` / `CODEX_HOME`, servers passed on a command line, or
packaged `.mcpb` bundles. An order from any of those still trips the foreign-order check
after the fact. Robinhood has no tool that lists connected agents, so look at that list
in the app before enabling orders.

**Redaction.** The MCP client masks the pinned account number in every string it
returns (approval URLs carry `accountNumber=<number>`), in error text, and before
anything is stored, logged, posted or served; only the exact `account_number` field
reaches the pin check, which then drops it.

Commands:

      # read-only evidence: real account (masked), equity, zero orders
      ARC_ENV=live .venv/bin/arc routines run monitor --db <scratch>/live.db --no-slack
      # halt: from Slack `!halt <reason>` (both stores once data/arc-live.db exists)
      ARC_ENV=live .venv/bin/arc halt --actor <owner id> --reason "<why>"
          # live: also cancels Arc's working Robinhood orders (ref_id in the intents)
          # and declines its pending approvals; the owner's own app orders are untouched
      ARC_ENV=live .venv/bin/arc resume --actor <owner id>   # owner, after checking the app
      ARC_ENV=live .venv/bin/arc halt-status

**Start.** `arc robinhood status` must exit 0 (token, pin, approvals, schema), then run
the live routines (E29.6 soak) with `ARC_ENV=live`; `auto_approve.live` stays off.

**Live inputs and scheduler (E29.6b).** Each live tick first copies market data from
`data/arc.db` (read-only) into the live store, then runs live's own personas and loop.
`config/live_inputs.yaml` lists every job (`copy`, `fill`, `run`, `never`) and context
kind; a new job or kind must be added there or the test fails.

- **Fill jobs** run twice on live (after paper's pre-market slots, and 10:10 after the
  Scout rescreen) and fetch only names the copy lacks. If any name lacks a beta, the
  betas job re-reads closes for every name (one Alpaca call each), because the new name's
  correlations need them. A name still without a current beta is dropped (`no_beta_live`).
- **Stale paper data** (checked on trading days from 09:20 to the close): one opens-only
  halt by `arc:live-inputs` and one `[Ops]` notice per day. It clears itself on the next
  healthy tick; do not `!resume` it, fix the paper job it names. Exits, monitor and
  reconcile keep running.
- **Side by side with paper:** job locks are in `data/locks/live/` (only the local-LLM
  lock is shared); logs are `data/logs/arc-live.jsonl` and `routines-tick-live.log`;
  live has its own `#arc-investor` day thread, labelled `🔴 LIVE`. Live's vendor budgets
  (`rate_limits`) are small so that paper plus live stay under the key's limits.
- `arc health check` watches the paper store only, so a paused or missing live cron job
  raises no alert.

      # by hand, on a scratch store
      ARC_ENV=live .venv/bin/arc live-inputs sync --db <scratch>/live.db
      ARC_ENV=live .venv/bin/arc routines tick --dry-run --db <scratch>/live.db

**Owner session only** (never a worker). `ARC_ENV=live` creates `data/arc-live.db` on the
first tick; from then on `!halt` / `!resume` act on both books. Orders stay off:
`live.orders_enabled` is not touched.

      hermes/routines/install_live.sh          # install (also refreshes both tick scripts)
      hermes cron list                         # id of arc-routines-tick-live
      hermes cron pause <id>                   # pause; `resume <id>` to continue
      hermes cron remove <id>                  # remove; the store and logs stay

No gateway restart is needed: the scheduler re-reads its job list on every scan and runs
the script as a new process. Pausing stops live exits, monitor and reconcile too, so
check the book is flat first.

**Approve / Reject on live cards (E29.6a).** The owner clicks every live card. Its buttons
carry their own action ids (`arc_approve_live`, `arc_reject_live`), and the
`arc-approvals` gateway plugin runs `arc approve decide|reason` for them with
`ARC_ENV=live` and no `ARC_DB_PATH`, so the click lands in `data/arc-live.db`. Paper
buttons keep the gateway's env. A click that fails in one store is never tried in the
other. The reject-reason modal remembers its store the same way. Until go-live an
approved live card still ends as a shadow review.

> **Owner-session step, once, after the E29.6a merge and before the soak starts** (never
> done by a worker). The new buttons do nothing until the gateway has registered them:
>
>       cp -r hermes/plugins/arc-approvals ~/.hermes/plugins/
>       # then restart the gateway, when no kanban worker is running
>
> Check with the first live card: the click rewrites the card with its outcome, and
> `ARC_ENV=live .venv/bin/arc approve list --day <YYYY-MM-DD>` shows it decided. If
> nothing happens, look for `arc-approvals: [live]` lines in the gateway log. An
> undecided card expires at its TTL and counts as rejected.

**Revoke in the Robinhood app** (any doubt): MCP account tab → Agent Settings →
Safety Controls → turn **Trade approvals** ON (every order then waits for the owner),
or disconnect the agent there to revoke its tokens. Decline any pending approval in
the app. Then `!halt` and check the next `monitor` tick shows the kill switch.

## E32.2 Paused jobs (SPY rebuild)

28 jobs that cannot affect a SPY, QQQ or IWM trade have `enabled: false` in
`config/routines.yaml`, each with its reason. Their code goes in E37.

- **Still running:** `vol_term`, `macro_calendar`, `iv.record`, `iv.backfill`, `ex_dividend`,
  `index.spreads`, `symbols`, `history.topup`, `monitor`, `positions.evaluate`, `broker`,
  `broker.reattach`, `broker.reconcile`, `reconcile.intraday`, `scorecard`.
- **ETF inputs:** `iv.record`, `iv.backfill` and `ex_dividend` carry
  `tickers: [SPY, QQQ, IWM]`. `iv.record` and `ex_dividend` add open underlyings.
- **Alerts:** a paused job is never planned and raises no missed-slot, coverage, open-interest
  or stuck-run alert. An alert it already had open resolves at the next check.
- **What goes stale:** `betas` and `correlations`. On paper a beta older than its limit counts
  as 1.0, so the beta-weighted delta cap no longer scales QQQ up (its beta is about 1.4). The
  SPY `regime` entry also stops, so with `regime_gate_enabled` on the gate refuses the
  short-premium kinds it covers. Neither matters while the old loop is off; the rebuild must
  bring its own inputs before it opens trades.
- **Live store:** `config/live_inputs.yaml` still lists every job once. `arc-routines-tick-live`
  must stay paused: its freshness check would stop new opens on the inputs that no longer arrive.
- **Weekly scorecard:** written to `data/scorecards/`, so the main checkout stays clean.

To resume one job: `!arc config set routines.<job>.enabled on`.

## E32.3 CPI and Fed dates

`sessions_to_cpi` and `sessions_to_fomc` come from the `macro_calendar` job (05:45 weekdays).

| date | first | then | last |
|---|---|---|---|
| CPI release | BLS CPI page (`bls.gov/schedule/news_release/cpi.htm`) | BLS `.ics` | `config/calendar/us_macro_dates.yaml` |
| Fed decision | Fed calendar page | - | `config/calendar/us_macro_dates.yaml` |

Every source is read on every run. Each stored event carries its `source` and `fetched_at`. A
page whose layout changed counts as failed, and the next source fills in.

- **Two sources disagree on a date in the next 45 days** (`conflict_days`): the earlier date
  counts and `dispute` lists what every source said. The other date still counts after the
  earlier one passes. Dates from different sources within 14 days of each other are the same
  event. Further out, the official page wins and nothing is raised yet.
- **Fed strategy meetings** (October 26-27, 2027) have no rate decision, so they are not Fed
  dates. The page labels them and the reader skips them.
- **Unknown date:** entry rules never fire. Exit rules still do (§E31.1).

`arc health check` raises these in `#project-arc`; each clears by itself once fixed:

| alert | means | do |
|---|---|---|
| `feed:macro_dates:none:<cpi or fomc>` | no CPI date in the next 60 days (Fed: 70), or the job has not run for 7 days | `arc routines run macro_calendar`, then read its summary for `unavailable` sources |
| `feed:macro_dates:dispute:<cpi or fomc>` | sources disagree on a close date | open the official page; correct the committed file if it is wrong |
| `feed:macro_dates:file:<cpi or fomc>` | the committed list has less than 90 days left | add the next year from both pages and update `checked` |

The limits are `monitoring.macro_dates` in `config/routines.yaml`. The committed 2027 lists end
2027-11-17 (Fed) and 2027-12-10 (CPI), so the first reminder comes on 2027-08-20.

**Limit:** one failed page raises no alert while another source has the date. It shows as
`<source> unavailable` in the job's summary and `<source>_status` in its metrics.

## E32.5 Off-machine alert, health levels, nightly backup

**Off-machine alert.** After every health check (5 min) the launchd wrapper pings
`ARC_HEARTBEAT_URL` from `~/.hermes/.env`: the address itself when the check exits 0, `/fail`
on anything else (a `failed` finding, a crash, a timeout, no `arc`). The outside service alerts
the owner's phone on `/fail` and **on silence**, which is all it hears when this Mac is off,
asleep, logged out or offline. The address is a secret: only its state (`set`, `missing`,
`invalid`) reaches `arc` or a log. Each report in `data/logs/health-check.log` ends with a
`ping:` line. A failed ping changes nothing else.

- **No address:** the check still runs, with a `heartbeat_url` warning in `#project-arc`.
- **Service side:** period 5 min, grace 15 min or more. A shorter grace alerts on one slow check.
- **Planned downtime:** pause the check in the service first.
- **After a reboot** nothing here runs until someone unlocks the disk and logs in: the health
  check, Hermes (ticks, Slack) and the Tower are all per-user agents. The phone alert is how the
  owner learns of it.

**Levels** (`arc/monitoring/levels.py`). Both levels post once in `#project-arc`; only `failed`
reaches the phone. An unlisted finding keeps the level its check gave it, so a new check is loud.

| level | findings |
|---|---|
| failed | `tick_stale`, `gateway`, `watcher_stale`, `stranded:*`, `approvals_unposted`, `backup`, `remote_exposed`, `stuck:*` with a live process, `coverage:` of `monitor`, `positions.evaluate` and `broker.reattach` |
| degraded | `missed:*`, `tick_slow`, every other `coverage:*`, `feed:*` (sources, open interest, tiers, symbol list, earnings and macro dates), `iv_crosscheck`, `remote_hermes`, `remote_tower`, `disk_low`, `heartbeat_url`, `stuck:*` whose process is gone |

**Nightly backup.** The `store.backup` job runs every day at 16:40 ET, after the closing
reconcile. It copies the files in `monitoring.backup.databases` with SQLite's backup API to
`~/arc-archive/nightly/<date>/`, runs `integrity_check` on each copy, then keeps the newest 7
days plus the last copy of each of the 4 weeks before them. To add a database, add one line to
that list. A missed night is made up on the first tick within 23 h, whatever the time.

- **Nothing is removed until the new copies pass.** A missing file, a bad copy or less than
  `min_free_gb` (30) left on the disk fails the job and keeps every older copy.
- **Alerts:** `backup` (failed) when the last run failed or the newest copy is over 30 h old;
  `disk_low` below 30 GB free.
- **By hand:** `arc store backup` makes one now, `arc store backup --list` shows what is kept.
- **Restore:** stop everything that writes the store, copy `<date>/arc.db` over `data/arc.db`,
  delete `data/arc.db-wal` and `-shm`, then check it with `arc store identity`.
- **Limit:** the copies are on the same disk as the originals. They cover a bad write or a
  deleted file, not a lost disk.
