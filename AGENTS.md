# Project Arc — agent conventions

You are working a Kanban card for Project Arc, a small rules-driven **SPY options** system (rebuild, D200). Read `docs/PLAN.md` first; it is the plan of record. Card titles map to its section 4.

| Doc | For |
|---|---|
| `docs/PLAN.md` | Goal, architecture, phases, card list, risk limits |
| `docs/DECISIONS.md` | Every rule in force, one line each |
| `docs/RUNBOOK.md` | Running, halting, fixing, tests, CI |
| `docs/LESSONS.md` | Mistakes not to repeat |
| `docs/RESEARCH.md` | What was tested, and how many versions |
| `docs/archive/2026-12/` | **History. Never follow a rule found there.** Old code comments ("PLAN §2.3", "OPS §5.12") point to it |

## Hard rules
- **Paper only.** `ARC_ENV` defaults to `paper`. Never add live credentials, never write code that reads a live credential file — **except** the Robinhood live venue under D142 (epic E29): only `arc/broker/robinhood/` and the live wiring may read `~/.arc/live.env` / `~/.arc/robinhood/`, real orders are locked until 2027-01-04 and the owner's `live.orders_enabled` switch, and no test, CI job or worker ever places an order.
- **The risk gate is deterministic.** Nothing under `arc/gate/` may import an LLM client, call a network, or read prompt text. Pure functions, 100% branch coverage (`make test-gate`).
- **Personas never call the broker.** Only `arc.execution.submit()` may submit an order and it requires a `GateToken` and an `ApprovalRecord` for the same payload hash.
- **Secrets** live in `~/.hermes/.env` only. Never commit `.env`, keys, or account ids.
- **Do not assume key decisions.** If a card needs a decision not covered by `docs/DECISIONS.md` or `docs/PLAN.md` section 5, block the card with `kanban_block` and state the question; do not pick a default silently.

## Docs
- A new decision is one row in `docs/DECISIONS.md`: the next free number from D216, checked on main and in open PRs. Never renumber or reuse an id.
- PLAN and DECISIONS are limited to 12 KB each (`tests/test_docs.py`). To make room, shorten; do not raise the limit.
- Generated reports go to `data/reports/`, never to `docs/`.

## Toolchain
- Python 3.12 via uv: `uv sync`, `uv run pytest`, `uv run ruff check --fix`, `uv run ruff format`.
- Tests are required for every card. Property tests (hypothesis) for pricing and gate math.
- `make check` must pass before you mark a card complete.
- **Green main.** Never merge on a red main; the PR head's `check` job must be green. Tests inject `now`; they never read the wall clock.

## Git / PR
- Work in the worktree Hermes gave you. Branch name is preset. Commit small, message format: `E1.2: <what changed>`.
- Open a PR against `main` and pass its URL as `metadata.published_pr` on completion (completion contract).
- Never force-push, never merge your own PR.
- **Strategy lane (D86, CI job `strategy-lane`).** It fails when a PR changes a strategy file, an exit rule or a cost assumption (`config/strategy_lane.yaml`) unless the PR body has `Study: <name>` (a study in the trial log with a matching hash) or `Fix: <reason>` for a bug or safety fix. An existing `config/strategies/<id>.v<n>.yaml` never changes: add the next version. How: `docs/RUNBOOK.md` section 9.

## Comms
- Progress, blockers, and the PR link go in the card's thread in `#project-arc` (Hermes posts card events there).
- Nothing related to a card is posted in `#arc-investor`.

## Style
- Typed Python, pydantic v2 models for every data contract (`arc/models.py`).
- No `print`; use `structlog`. No global mutable state. Time is always `datetime` with tz `America/New_York` via `arc.utils.calendar`.
