#!/usr/bin/env bash
# Keep every deck process on this host from opening a desktop password box (#4340).
#
# The KDE session puts SSH_ASKPASS and SUDO_ASKPASS (/usr/bin/ksshaskpass) into the
# systemd user manager, so every unit and every `systemd-run` it starts inherits
# them. Git runs SSH_ASKPASS before it looks at GIT_TERMINAL_PROMPT, so a background
# git call that needs a password opened a box nobody saw and hung until its timeout
# (#4337: a design review held its lock for 300 s). This script holds one rule for
# the whole host, and is safe to run every tick:
#
#   1. removes the askpass variables from the user manager, which hands them to
#      transient units and to anything started before a unit's own unset applies;
#   2. sets git's global credential.interactive=false and an empty core.askPass,
#      which stops git from falling back to SSH_ASKPASS whatever the environment;
#   3. writes a Plasma env script that unsets them at login, so a reboot does not
#      bring them back (Plasma sources the user's scripts after the system's), and
#      a ~/.bashrc.d script that unsets them in every bash shell, login shells
#      (`bash -lc`, the deck's command launcher) included: /etc/profile.d's
#      kde-openssh-askpass.sh exports SSH_ASKPASS again in each, and git's config
#      does not stop a direct ssh call from running it;
#   4. installs a drop-in that unsets them for every agentdeck and host-janitor
#      service, whatever its unit file says: a staging checkout on an older commit,
#      or a rendered poller unit from before, gets the same policy as live;
#   5. reads every process of every active agentdeck and host-janitor unit, scopes
#      and jobs that are still starting included. A long-running service whose main
#      process can still open a box restarts, so no old environment outlives the fix;
#      when only a child can, a restart would bring the same child back, so it is named
#      instead. Only the owner of live work may cut it, so: a runtime (agentdeck*-codex)
#      is never restarted here, and the next deploy that changes the runtime's code
#      replaces it (#5624); a unit a deck process started itself (a Codex
#      app-server backend) is replaced by that process once its threads are idle; and nothing else is interrupted: a
#      oneshot job still running (nightly tests, an upgrade, a poller cycle, this
#      deploy), a chat's or job's scope, and the unit this script runs inside keep
#      their processes until they end. Git cannot prompt there either (step 2);
#   6. warns about each of those until it ends, and about an open ksshaskpass box,
#      once a day at most, and says when the host has been clean for a day.
#
# It prints one line per change or new warning and nothing when the host is already
# right, so deploy-live.sh can log its output on every tick without noise.
#
# Overrides (tests): AGENTDECK_DEPLOY_STATE, AGENTDECK_PROC, AGENTDECK_CGROUP_ROOT,
# AGENTDECK_SELF_CGROUP, XDG_CONFIG_HOME.
set -uo pipefail

STATE_DIR="${AGENTDECK_DEPLOY_STATE:-${XDG_DATA_HOME:-$HOME/.local/share}/agentdeck/deploy}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
PROC="${AGENTDECK_PROC:-/proc}"
CGROUP_ROOT="${AGENTDECK_CGROUP_ROOT:-/sys/fs/cgroup}"
SELF_CGROUP="${AGENTDECK_SELF_CGROUP:-/proc/self/cgroup}"
VARS=(SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS)
PLASMA_ENV="$CONFIG_HOME/plasma-workspace/env/zz-agentdeck-no-askpass.sh"
SHELL_ENV="$HOME/.bashrc.d/zz-agentdeck-no-askpass.sh"
UNIT_DIR="$CONFIG_HOME/systemd/user"
# `agentdeck-.service.d` applies to every service named agentdeck-*, templates and
# staging included; the bare `agentdeck.service` needs its own.
DROPIN_DIRS=(agentdeck.service.d agentdeck-.service.d host-janitor-.service.d)
DROPIN_NAME=zz-no-askpass.conf
WARNINGS_FILE="$STATE_DIR/askpass_warnings"

# 1. The user manager.
manager_env="$(systemctl --user show-environment 2>/dev/null || true)"
present=()
for var in "${VARS[@]}"; do
  grep -q "^$var=" <<<"$manager_env" && present+=("$var")
done
if ((${#present[@]})); then
  if systemctl --user unset-environment "${present[@]}"; then
    echo "removed ${present[*]} from the systemd user manager"
  else
    echo "could not remove ${present[*]} from the systemd user manager"
  fi
fi

if ! grep -qx 'SSH_ASKPASS_REQUIRE=never' <<<"$manager_env"; then
  # With DISPLAY set, ssh runs its built-in askpass even with SSH_ASKPASS unset.
  if systemctl --user set-environment SSH_ASKPASS_REQUIRE=never; then
    echo "set SSH_ASKPASS_REQUIRE=never in the systemd user manager"
  else
    echo "could not set SSH_ASKPASS_REQUIRE=never in the systemd user manager"
  fi
fi

# 2. Git's global config. An empty core.askPass is what stops the SSH_ASKPASS
# fallback (checked on git 2.56). Any other value is a helper that can prompt, and
# nothing on this host may, so it is replaced too.
if [[ "$(git config --global --get credential.interactive 2>/dev/null)" != "false" ]]; then
  git config --global credential.interactive false \
    && echo "set git config --global credential.interactive false"
fi
if ! askpass="$(git config --global --get-all core.askPass 2>/dev/null)" || [[ -n "$askpass" ]]; then
  if git config --global --replace-all core.askPass ""; then
    echo "set git config --global core.askPass to empty${askpass:+ (was '$askpass')}"
  else
    echo "could not set git config --global core.askPass to empty"
  fi
fi

# 3. The next login.
plasma_body='# Written by AgentDeck scripts/host_no_askpass.sh (#4340): this host runs deck
# processes only, and a background git or ssh call must never open a password box.
# Plasma sources this after /etc/xdg/plasma-workspace/env/ksshaskpass.sh, so the
# session, and the systemd user manager it fills, starts without them. With DISPLAY
# set, ssh runs its built-in askpass even then, unless told never to.
unset SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS
export SSH_ASKPASS_REQUIRE=never'
if [[ "$(cat "$PLASMA_ENV" 2>/dev/null)" != "$plasma_body" ]]; then
  if mkdir -p "$(dirname "$PLASMA_ENV")" && printf '%s\n' "$plasma_body" >"$PLASMA_ENV"; then
    echo "wrote $PLASMA_ENV"
  else
    echo "could not write $PLASMA_ENV"
  fi
fi

# Every bash shell. /etc/profile runs /etc/profile.d before ~/.bash_profile, and
# Fedora's ~/.bashrc (which ~/.bash_profile sources) runs ~/.bashrc.d last, so
# this unset comes after the export; /etc/bashrc does the same for a shell that
# is not a login shell.
shell_body='# Written by AgentDeck scripts/host_no_askpass.sh (#4340): /etc/profile.d exports
# SSH_ASKPASS in every login shell, so a deck command run with `bash -lc` would
# get it back and a background ssh or git call could open a password box.
unset SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS
export SSH_ASKPASS_REQUIRE=never'
if [[ "$(cat "$SHELL_ENV" 2>/dev/null)" != "$shell_body" ]]; then
  if mkdir -p "$(dirname "$SHELL_ENV")" && printf '%s\n' "$shell_body" >"$SHELL_ENV"; then
    echo "wrote $SHELL_ENV"
  else
    echo "could not write $SHELL_ENV"
  fi
fi

# 4. One policy for every deck service, loaded before anything is restarted.
dropin_body='# Written by AgentDeck scripts/host_no_askpass.sh (#4340): no deck process may
# open a desktop password box, whatever commit its unit file comes from.
[Service]
UnsetEnvironment=SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS
Environment=GIT_TERMINAL_PROMPT=0 SSH_ASKPASS_REQUIRE=never'
written=()
for dir in "${DROPIN_DIRS[@]}"; do
  file="$UNIT_DIR/$dir/$DROPIN_NAME"
  [[ "$(cat "$file" 2>/dev/null)" == "$dropin_body" ]] && continue
  if mkdir -p "$UNIT_DIR/$dir" && printf '%s\n' "$dropin_body" >"$file"; then
    written+=("$file")
  else
    echo "could not write $file"
  fi
done
if ((${#written[@]})); then
  if systemctl --user daemon-reload; then
    echo "installed ${written[*]}"
  else
    echo "installed ${written[*]}, but systemctl --user daemon-reload failed"
  fi
fi

# 5. Every process of every active deck unit. A unit's processes are its whole
# control group, so a oneshot job's children and a scope's chat are read too; the
# main PID is the fallback when the group cannot be read.
pids_of() {
  local group pids=""
  group="$(systemctl --user show "$1" --property ControlGroup --value 2>/dev/null || true)"
  if [[ -n "$group" && -d "$CGROUP_ROOT$group" ]]; then
    pids="$(find "$CGROUP_ROOT$group" -name cgroup.procs -exec cat {} + 2>/dev/null)"
  fi
  if [[ -z "$pids" ]]; then
    pids="$(systemctl --user show "$1" --property MainPID --value 2>/dev/null || true)"
  fi
  grep -E '^[1-9][0-9]*$' <<<"$pids"
}

# What lets process $1 open a password box, left in FOUND; empty when nothing does: an
# askpass variable (git and sudo run it), or ssh's own box, which needs a display or a
# SSH_ASKPASS_REQUIRE that is not "never" (with DISPLAY set, ssh runs its built-in
# /usr/libexec/openssh/ssh-askpass even with SSH_ASKPASS unset). Codex starts its tool
# servers with a small environment that has neither, so those can open nothing and do not
# count: counting them restarted the runtime up to 81 times a day, and the new one had
# the same children (#5624). False when the environ cannot be read (gone, or a kernel
# thread).
FOUND=""
askpass_of() {
  local var names="" require="" display=""
  local -a vars=()
  FOUND=""
  { mapfile -d '' -t vars <"$PROC/$1/environ"; } 2>/dev/null || return 1
  ((${#vars[@]})) || return 1
  for var in "${vars[@]}"; do
    case "$var" in
      SSH_ASKPASS=* | SUDO_ASKPASS=* | GIT_ASKPASS=*) names+="${names:+ }${var%%=*}" ;;
      SSH_ASKPASS_REQUIRE=*) require="${var#*=}" ;;
      DISPLAY=?* | WAYLAND_DISPLAY=?*) display=1 ;;
    esac
  done
  FOUND="$names"
  if [[ "$require" != never && -n "$names$require$display" ]]; then
    FOUND="${names:+$names, }no SSH_ASKPASS_REQUIRE=never"
  fi
}

# Process $1 by name, never by anything in its environment. No process number, so a
# warning about the same trouble reads the same on the next tick.
comm_of() {
  local name=""
  { read -r name <"$PROC/$1/comm"; } 2>/dev/null
  name="${name//[^[:print:]]/}"
  echo "${name:-an unnamed process}"
}

process_name() {
  local key value parent=0
  while read -r key value; do
    if [[ "$key" == PPid: ]]; then parent="$value"; break; fi
  done 2>/dev/null <"$PROC/$1/status"
  echo "$(comm_of "$1") (started by $(comm_of "$parent"))"
}

main_pid() {
  local pid
  pid="$(systemctl --user show "$unit" --property MainPID --value 2>/dev/null)" &&
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] && echo "$pid" || echo 0
}

warnings=()
scopes=()
while read -r unit _ _ sub _; do
  [[ "$unit" == *.service || "$unit" == *.scope ]] || continue
  main="$(main_pid)"
  main_found=""
  if askpass_of "$main" && [[ -n "$FOUND" ]]; then main_found="$FOUND in $(process_name "$main")"; fi
  found="$(
    while read -r pid; do
      if [[ "$pid" != "$main" ]] && askpass_of "$pid" && [[ -n "$FOUND" ]]; then
        echo "$FOUND in $(process_name "$pid")"
      fi
    done < <(pids_of "$unit") | sort -u | paste -sd ';' | sed 's/;/; /g'
  )"
  found="$main_found${main_found:+${found:+; }}$found"
  [[ -n "$found" ]] || continue
  if [[ "$unit" == *.scope ]]; then
    # A chat's or job's processes: never cut, and many, so one line for all.
    scopes+=("$unit")
    continue
  fi
  if [[ "$(systemctl --user show "$unit" --property Transient --value 2>/dev/null)" == yes ]]; then
    # Started by a deck process with systemd-run (a Codex app-server backend):
    # only that owner knows whether a turn runs in it, and it replaces the unit
    # itself once idle, so the guard never restarts one.
    warnings+=("$unit still has $found: started by a deck process, which replaces it once idle")
    continue
  fi
  if grep -qF "/$unit" "$SELF_CGROUP" 2>/dev/null; then
    warnings+=("$unit still has $found: it runs this check, and ends on its own")
    continue
  fi
  if [[ "$sub" != running ]]; then
    # A oneshot job still starting (sub-state start), or one stopping: restarting
    # it would cut the job, and its next run starts clean.
    warnings+=("$unit still has $found: a job started before the fix, left to end on its own")
    continue
  fi
  if ! systemctl --user show "$unit" --property UnsetEnvironment --value 2>/dev/null \
      | grep -qw SSH_ASKPASS \
    || ! systemctl --user show "$unit" --property Environment --value 2>/dev/null \
      | grep -qw 'SSH_ASKPASS_REQUIRE=never'; then
    # Restarting would bring the variable straight back.
    warnings+=("$unit still has $found: systemd has not loaded the unset for it")
    continue
  fi
  if [[ -z "$main_found" ]]; then
    # Its children were started without the setting, so new ones would be too.
    warnings+=("$unit still has $found: a restart would not help, its main process does not have it")
    continue
  fi
  if [[ "$unit" == *codex.service ]]; then
    # Nothing can stop a review from starting between an idle answer and a restart, so
    # this check never restarts a runtime (#5624).
    warnings+=("$unit still has $found: the next deploy that changes the runtime's code replaces it")
    continue
  fi
  # Only the process that was read: one systemd replaced meanwhile started clean.
  if [[ "$(main_pid)" != "$main" ]] || ! askpass_of "$main" || [[ -z "$FOUND" ]]; then continue; fi
  if ! systemctl --user restart "$unit"; then
    warnings+=("$unit still has $found: its restart failed")
    continue
  fi
  echo "restarted $unit, which had $main_found"
  main="$(main_pid)"
  if askpass_of "$main" && [[ -n "$FOUND" ]]; then
    warnings+=("$unit still has $FOUND in $(process_name "$main") after a restart")
  fi
done < <(systemctl --user list-units 'agentdeck*' 'host-janitor-*' --type=service,scope \
  --state=active,activating,deactivating,reloading --no-legend --plain 2>/dev/null)
if ((${#scopes[@]})); then
  # No count: it changes all day, and each change read as a new warning (#6844).
  warnings+=("chat or job scopes started before the fix can still open a password box, left to end on their own")
fi

# What is still wrong. Said when it is new, not every tick.
if ! grep -qs 'bashrc\.d' "$HOME/.bashrc"; then
  warnings+=("~/.bashrc does not read ~/.bashrc.d, so a login shell keeps SSH_ASKPASS from /etc/profile.d")
fi
if boxes="$(pgrep -x 'ksshaskpass|ssh-askpass' 2>/dev/null)"; then
  warnings+=("a password box is open (pid $(tr '\n' ' ' <<<"$boxes" | sed 's/ $//')): something still prompts")
fi
# WARNINGS_FILE holds "<when last seen> <warning>". One that went away and came back within
# a day is the same trouble, so it is not said again; "clean" is said once all are that old.
now="$(date +%s)"
declare -A seen=()
while read -r at text; do
  if [[ "$at" =~ ^[0-9]+$ ]] && ((now - at < 86400)); then seen["$text"]="$at"; fi
done < <(cat "$WARNINGS_FILE" 2>/dev/null)
for warning in ${warnings[@]+"${warnings[@]}"}; do
  [[ -v "seen[$warning]" ]] || printf 'warning: %s\n' "$warning"
  seen["$warning"]="$now"
done
if ((${#seen[@]})); then
  mkdir -p "$STATE_DIR" 2>/dev/null
  for warning in "${!seen[@]}"; do echo "${seen[$warning]} $warning"; done >"$WARNINGS_FILE"
elif [[ -s "$WARNINGS_FILE" ]]; then
  echo "no deck process can open a password box, and none is open"
  : >"$WARNINGS_FILE"
fi
exit 0
