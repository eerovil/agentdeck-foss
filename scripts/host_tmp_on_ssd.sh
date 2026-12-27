#!/usr/bin/env bash
# Keep /tmp on the SSD instead of in memory (#6324). As root, from a checkout:
#   host_tmp_on_ssd.sh install     try it out beside /tmp, then use it from the next restart on
#   host_tmp_on_ssd.sh uninstall   back to memory from the next restart on
#
# At each start a service makes a new, empty file system of at most SIZE in one file on the SSD
# and mounts it over the /tmp in memory, before anything uses /tmp. So /tmp still empties itself at
# a restart. If any step fails, or the SSD is missing, /tmp stays in memory. The file grows with /tmp:
# if other programs fill the SSD, writes to /tmp fail, so host-janitor.py clears /tmp early then.
set -euo pipefail

SSD="${AGENTDECK_TMP_SSD:-/var/mnt/ssd}"
SIZE=24G
IMAGE="$SSD/system-tmp.img"
RUN="${AGENTDECK_TMP_RUN:-/run}"
SCRIPT=/usr/local/bin/agentdeck-tmp-on-ssd
UNIT=agentdeck-tmp-on-ssd.service

unit_text() {
  cat <<UNIT
[Unit]
Description=Put /tmp on the SSD (AgentDeck #6324)
DefaultDependencies=no
ConditionPathIsMountPoint=$SSD
RequiresMountsFor=/usr/local/bin
After=tmp.mount $(systemd-escape --path --suffix=mount "$SSD") systemd-tmpfiles-setup-dev.service
Before=local-fs.target systemd-tmpfiles-setup.service umount.target
Conflicts=umount.target
# Started by hand it would hide the files that running programs have in /tmp.
RefuseManualStart=yes
RefuseManualStop=yes

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$SCRIPT mount
TimeoutStartSec=60

[Install]
WantedBy=local-fs.target
UNIT
}

# Only while the computer starts: later it would hide the files that running programs have in /tmp.
starting_up() {
  [[ "$(systemctl show -P ActiveState local-fs.target)" == inactive ]] \
    || { echo "The computer is already running: /tmp stays as it is until a restart" >&2; return 1; }
}

# A new file system in file $1, mounted on folder $2. Folder $2 changes only in the last step.
mount_new() {
  local image="$1" target="$2" loop=""
  mountpoint -q "$SSD" || { echo "$SSD is not mounted" >&2; return 1; }
  stage="$(mktemp -d "$RUN/tmp-on-ssd.XXXXXX")"
  trap 'umount "$stage" 2>/dev/null || true; rmdir "$stage" 2>/dev/null || true' EXIT
  rm -f "$image"
  # The image grows as /tmp fills, so all of SIZE must fit now. A later full SSD is a known limit.
  (( $(df --output=avail -B1G "$SSD" | tail -n 1) > ${SIZE%G} )) \
    || { echo "Less than $SIZE free on $SSD" >&2; return 1; }
  (umask 077; truncate -s "$SIZE" "$image")
  # No journal: nothing here outlives a restart, so there is nothing to repair.
  mkfs.ext4 -q -F -m 0 -O ^has_journal -E nodiscard "$image"
  # direct-io: otherwise memory holds each file twice, once for /tmp and once for the image.
  loop="$(losetup --find --show --direct-io=on "$image")"
  # strictatime: host-janitor.py reads from it which files are still used. discard: a file
  # deleted from /tmp gives its room back to the SSD.
  mount -o nosuid,nodev,strictatime,lazytime,discard "$loop" "$stage" || { losetup -d "$loop"; return 1; }
  losetup -d "$loop"  # in use, so the kernel lets it go at the unmount
  rmdir "$stage/lost+found"
  chcon system_u:object_r:tmp_t:s0 "$stage"
  chmod 1777 "$stage"
  mount --bind "$stage" "$target"
}

trial() {
  local target="$RUN/tmp-on-ssd-trial" image="$IMAGE.trial" seen full empty
  mkdir -p "$target"
  mount_new "$image" "$target"
  seen="$(stat -c '%a %C' "$target") $(findmnt -no FSTYPE,OPTIONS "$target")"
  # Deleting a file must give its room back to the SSD.
  dd if=/dev/urandom of="$target/room" bs=1M count=200 conv=fsync status=none
  full="$(du -m "$image" | cut -f1)"
  rm "$target/room"
  sync -f "$target"
  empty="$(du -m "$image" | cut -f1)"
  umount "$target"
  rmdir "$target"
  rm -f "$image"
  echo "Trial mount: $seen; image $full MB with a 200 MB file, $empty MB after deleting it"
  (( full - empty > 150 )) || return 1
  [[ "$seen" == "1777 system_u:object_r:tmp_t:s0 ext4 "*nosuid*nodev* && "$seen" != *relatime* ]]
}

case "${1:-}" in
  mount)
    starting_up
    mount_new "$IMAGE" /tmp
    ;;
  trial) trial ;;
  unit) unit_text ;;
  install)
    install -m 755 "${BASH_SOURCE[0]}" "$SCRIPT"
    restorecon "$SCRIPT"
    # Through systemd, so it runs with the same rights as at a start.
    systemd-run --quiet --wait --pipe --collect "$SCRIPT" trial \
      || { echo "The trial failed. Nothing changes at the next restart." >&2; exit 1; }
    unit_text > "/etc/systemd/system/$UNIT"
    systemctl daemon-reload
    systemctl enable "$UNIT"
    echo "Ready: /tmp is on the SSD after the next restart. Until then nothing changes."
    ;;
  uninstall)
    systemctl disable "$UNIT"
    rm -f "/etc/systemd/system/$UNIT" "$SCRIPT" "$IMAGE"
    systemctl daemon-reload
    echo "Ready: /tmp is in memory after the next restart."
    ;;
  *) echo "Usage: sudo $0 install|uninstall" >&2; exit 2 ;;
esac
