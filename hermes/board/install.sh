#!/usr/bin/env bash
# Install (or re-install) the two host scripts that Arc's board and skill updates depend on.
#
#   hermes/board/install.sh [--scripts-only]
#
# - arc_board_gatekeeper.py: Hermes cron `arc-board-gatekeeper` (every 2 min, --no-agent). One Slack
#   thread per card, the D17 merge-order gate, and the check mark on closed cards.
# - skills_upstream_sync.py (from hermes/shared-skills/, D42): no cron. The Sentinel's pre-run gate
#   calls it with --check and the sync card's worker with --apply.
#
# --scripts-only: copy both scripts and leave the cron job as it is (use after editing a script).
# Idempotent: a job with the same name is replaced. State in ~/.hermes/scripts/state/ is never touched.
set -euo pipefail

NAME="arc-board-gatekeeper"
SCHEDULE="every 2m"
DELIVER="slack:C0C4KBPN7T5"   # #project-arc
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS="${HERMES_HOME:-$HOME/.hermes}/scripts"

mkdir -p "$SCRIPTS"
install -m 0644 "$HERE/arc_board_gatekeeper.py" "$SCRIPTS/arc_board_gatekeeper.py"
install -m 0644 "$HERE/../shared-skills/skills_upstream_sync.py" "$SCRIPTS/skills_upstream_sync.py"
echo "installed scripts into $SCRIPTS"
[[ "${1:-}" == "--scripts-only" ]] && exit 0

existing="$(hermes cron list 2>/dev/null | awk -v n="$NAME" '
  /^  [0-9a-f]+ \[/ {id=$1} $1=="Name:" && $2==n {print id}')"
for id in $existing; do
  hermes cron remove "$id" >/dev/null
  echo "removed previous $NAME job $id"
done

hermes cron create "$SCHEDULE" --name "$NAME" --script arc_board_gatekeeper.py --no-agent \
  --no-wrap-response --deliver "$DELIVER"
