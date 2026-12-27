#!/usr/bin/env bash
# Make agentdeck.service's MemoryLow=2G work (#6320). Run once per host, as the deck's own user;
# it asks for the sudo password. Running it again is harmless.
#
# Linux limits a group's memory protection by the same setting on every group above it. app.slice
# belongs to the user's systemd and gets a drop-in. The three above it are rewritten at each login
# by uresourced (Fedora desktops) from /etc/uresourced.conf, so a drop-in there would be undone and
# that file is changed instead. Its [SessionSlice] copies [ActiveUser] unless told otherwise, which
# would hand the desktop a share of the deck's protection, so it is set to 0.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONF="${AGENTDECK_URESOURCED_CONF:-/etc/uresourced.conf}"
CGROUPS="${AGENTDECK_CGROUP_ROOT:-/sys/fs/cgroup}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
WANT=$((2 * 1024 * 1024 * 1024))
USER_ID="$(id -u)"
(( USER_ID )) || { echo "Run this as the deck's own user, not as root" >&2; exit 1; }

mkdir -p "$UNIT_DIR/app.slice.d"
ln -sfn "$REPO/systemd/app.slice.d/50-agentdeck-memory.conf" \
  "$UNIT_DIR/app.slice.d/50-agentdeck-memory.conf"
systemctl --user daemon-reload
echo "app.slice: done"

if [[ -f "$CONF" ]]; then
  # shellcheck disable=SC2016 -- $1 is for the root shell
  sudo sh -c '
    set -e
    [ -e "$1.before-agentdeck" ] || cp -p "$1" "$1.before-agentdeck"
    sed -i -E \
      -e "/^\[Global\]/,/^\[/ s/^#?MaxMemoryLow=.*/MaxMemoryLow=2G/" \
      -e "/^\[ActiveUser\]/,/^\[/ s/^#?MemoryLow=.*/MemoryLow=2G/" \
      -e "/^\[SessionSlice\]/,/^\[/ s/^#?MemoryLow=.*/MemoryLow=0M/" "$1"
    systemctl restart uresourced.service
  ' sh "$CONF" || { echo "The groups above app.slice still need root: run this again with sudo rights" >&2; exit 1; }
else
  echo "No $CONF: set MemoryLow=2G on the groups named below yourself, with systemctl set-property" >&2
fi

# uresourced answers systemctl before it has set the values.
for _ in 1 2 3 4 5 6 7 8 9 10; do
  low=()
  group="user.slice"
  for part in "" "/user-$USER_ID.slice" "/user@$USER_ID.service" "/app.slice"; do
    group+="$part"
    value="$(cat "$CGROUPS/$group/memory.low" 2>/dev/null || echo 0)"
    [[ "$value" == max ]] || (( value >= WANT )) || low+=("$group")
  done
  (( ${#low[@]} )) || { echo "All groups above the deck keep 2 GB for it"; exit 0; }
  sleep "${AGENTDECK_SETTLE_S:-1}"
done
printf 'Still under 2 GB: %s\n' "${low[@]}" >&2
exit 1
