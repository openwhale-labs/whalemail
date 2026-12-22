#!/usr/bin/env bash
# Install whalemail's Plan B Feishu -> Gmail reconciliation launchd job (every 5 minutes):
#   com.openwhale.whalemail.feishu-reconcile
#
# Usage (from the repository):
#   bash scripts/install-reconcile-launchd.sh             # install / reload
#   bash scripts/install-reconcile-launchd.sh --uninstall # remove
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$REPO/.venv/bin/python"
DOMAIN="gui/$(id -u)"
LA="$HOME/Library/LaunchAgents"
LABEL="com.openwhale.whalemail.feishu-reconcile"
PLIST="$LA/${LABEL}.plist"
LOG="$REPO/data/runtime/feishu-reconcile.log"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "removed $LABEL"
  exit 0
fi

[[ -x "$PY" ]] || { echo "missing interpreter: $PY" >&2; exit 1; }
mkdir -p "$REPO/data/runtime" "$LA"

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${HOME}/.local/share/mise/shims:${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
    <key>WHALEMAIL_LARK_CLI</key>
    <string>${HOME}/.local/share/mise/shims/lark-cli</string>
  </dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProcessType</key>
  <string>Background</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PY}</string>
    <string>${REPO}/scripts/reconcile_feishu.py</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardErrorPath</key>
  <string>${LOG}</string>
  <key>StandardOutPath</key>
  <string>${LOG}</string>
  <key>StartInterval</key>
  <integer>300</integer>
  <key>WorkingDirectory</key>
  <string>${REPO}</string>
</dict>
</plist>
PLIST

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
launchctl enable "$DOMAIN/$LABEL"
echo "installed $LABEL (every 300s)"
echo "log: $LOG"
