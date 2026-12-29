#!/usr/bin/env bash
# Install (or re-install) the trigger watcher LaunchAgent (E31.2, D146). Log only, no orders.
#
#   hermes/watcher/install.sh [REPO_DIR]          install + load
#   hermes/watcher/install.sh --print [REPO_DIR]  print the plist only
#   hermes/watcher/install.sh --uninstall         also set monitoring.watcher.enabled: false
#
# launchd starts the runner every 2 minutes and never twice at once. Outside market hours
# it exits at once; in a session it runs until the close. After merging a change to
# arc/watcher, arc/rules or their config, re-run this to restart it.
set -euo pipefail

LABEL="com.projectarc.watcher"
INTERVAL=120
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

mode="install"
case "${1:-}" in
  --print) mode="print"; shift ;;
  --uninstall) mode="uninstall"; shift ;;
esac

if [[ "$mode" == "uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "uninstalled $LABEL"
  exit 0
fi

REPO="${1:-$HOME/GitHub/Project-Arc}"
REPO="$(cd "$REPO" && pwd)"

plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$REPO/.venv/bin/python</string>
    <string>$REPO/hermes/watcher/arc_watcher.py</string>
  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin</string>
  </dict>
  <key>StartInterval</key><integer>$INTERVAL</integer>
  <key>RunAtLoad</key><true/>
  <key>ExitTimeOut</key><integer>30</integer>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>$REPO/data/logs/watcher.launchd.log</string>
</dict>
</plist>
EOF
}

if [[ "$mode" == "print" ]]; then
  plist
  exit 0
fi

[[ -x "$REPO/.venv/bin/arc" ]] || { echo "error: $REPO/.venv/bin/arc missing (run: uv sync)" >&2; exit 1; }
mkdir -p "$REPO/data/logs" "$(dirname "$PLIST")"
plist > "$PLIST"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed $LABEL (every ${INTERVAL}s) -> $PLIST"
launchctl print "gui/$(id -u)/$LABEL" | grep -E "state|last exit" || true
