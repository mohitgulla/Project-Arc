#!/usr/bin/env bash
# OWNER SESSION ONLY (D142, docs/RUNBOOK.md §11): install the live store's scheduler.
#
#   hermes/routines/install_live.sh [REPO_DIR]
#
# Creates the Hermes cron job `arc-routines-tick-live` (*/10, --no-agent), which runs
# `arc routines tick` with ARC_ENV=live against data/arc-live.db. The first tick creates
# that store; from then on `!halt` / `!resume` act on both books. Order switches are
# untouched: live.orders_enabled stays off (shadow).
# Idempotent. Remove: `hermes cron remove <id>` (id from `hermes cron list`).
set -euo pipefail

NAME="arc-routines-tick-live"
SCHEDULE="*/10 * * * *"   # D52: on the clock; `every 10m` drifts (next = finish + 10m)
DELIVER="slack:C0C4KBPN7T5"   # #project-arc
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${1:-$HOME/GitHub/Project-Arc}"
REPO="$(cd "$REPO" && pwd)"
SCRIPTS="${HERMES_HOME:-$HOME/.hermes}/scripts"

[[ -x "$REPO/.venv/bin/arc" ]] || { echo "error: $REPO/.venv/bin/arc missing (run: uv sync)" >&2; exit 1; }
[[ -f "$HOME/.arc/live.env" ]] || { echo "error: ~/.arc/live.env missing" >&2; exit 1; }
ARC_ENV=live "$REPO/.venv/bin/arc" routines validate --config "$REPO/config/routines.yaml"

mkdir -p "$SCRIPTS"
install -m 0755 "$HERE/arc_routines_tick.py" "$SCRIPTS/arc_routines_tick.py"
install -m 0755 "$HERE/arc_routines_tick_live.py" "$SCRIPTS/arc_routines_tick_live.py"

existing="$(hermes cron list 2>/dev/null | awk -v n="$NAME" '
  /^  [0-9a-f]+ \[/ {id=$1} $1=="Name:" && $2==n {print id}')"
for id in $existing; do
  hermes cron remove "$id" >/dev/null
  echo "removed previous $NAME job $id"
done

hermes cron create "$SCHEDULE" \
  --name "$NAME" \
  --script arc_routines_tick_live.py \
  --no-agent \
  --workdir "$REPO" \
  --deliver "$DELIVER"

hermes cron list | awk -v n="$NAME" '/^  [0-9a-f]+ \[/ {blk=$0; show=0; next}
  $1=="Name:" && $2==n {print blk; show=1} show {print}'
