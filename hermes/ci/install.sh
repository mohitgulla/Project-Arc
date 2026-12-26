#!/usr/bin/env bash
# Install (or re-install) the Hermes cron job that reports a red main CI to #project-arc (D145).
#
#   hermes/ci/install.sh
#
# Copies arc_ci_watch.py to ~/.hermes/scripts/ and creates `arc-ci-watch` (hourly at :20,
# --no-agent). Needs `gh` logged in. Idempotent: a job with the same name is replaced.
# Remove: `hermes cron remove <id>`.
set -euo pipefail

NAME="arc-ci-watch"
SCHEDULE="20 * * * *"
DELIVER="slack:C0C4KBPN7T5"   # #project-arc
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS="${HERMES_HOME:-$HOME/.hermes}/scripts"

mkdir -p "$SCRIPTS"
install -m 0755 "$HERE/arc_ci_watch.py" "$SCRIPTS/arc_ci_watch.py"

existing="$(hermes cron list 2>/dev/null | awk -v n="$NAME" '
  /^  [0-9a-f]+ \[/ {id=$1} $1=="Name:" && $2==n {print id}')"
for id in $existing; do
  hermes cron remove "$id" >/dev/null
  echo "removed previous $NAME job $id"
done

hermes cron create "$SCHEDULE" --name "$NAME" --script arc_ci_watch.py --no-agent \
  --deliver "$DELIVER"
