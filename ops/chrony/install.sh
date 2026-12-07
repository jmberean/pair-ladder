#!/bin/bash
# Run with: sudo bash install.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p /opt/homebrew/var/lib/chrony
cp "$here/chrony.conf" /opt/homebrew/etc/chrony.conf
cp "$here/org.chrony.chronyd.plist" /Library/LaunchDaemons/org.chrony.chronyd.plist
chown root:wheel /Library/LaunchDaemons/org.chrony.chronyd.plist
chmod 644 /Library/LaunchDaemons/org.chrony.chronyd.plist
# macOS's own time sync would fight chronyd
systemsetup -setusingnetworktime off || echo "turn off 'Set time and date automatically' in System Settings > General > Date & Time"
launchctl bootout system/org.chrony.chronyd 2>/dev/null || true
launchctl bootstrap system /Library/LaunchDaemons/org.chrony.chronyd.plist
sleep 15
/opt/homebrew/opt/chrony/bin/chronyc tracking
/opt/homebrew/opt/chrony/bin/chronyc sources
