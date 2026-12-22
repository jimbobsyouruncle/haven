#!/usr/bin/env bash
# ADR-0013 option B (#554). Source it; do not run it.
#
# The ONE implementation of the host steps that turn Docker userns-remap on:
# the haven-remap account, its subordinate id range, the "userns-remap" key in
# daemon.json and the /etc/haven/userns-base file. scripts/userns-cutover.sh
# (existing hosts, owner-run) and install.sh / scripts/userns-init.sh (new hosts)
# both call these. Every path is an argument, so tests use a scratch tree. The
# commands (docker, getent, useradd, systemctl) come from PATH.
#
# Nothing here stops containers, moves data or re-owns files.

USERNS_DEFAULT_BASE=196608
USERNS_REMAP_USER=haven-remap
USERNS_NEW_BASE=   # set by userns_fresh_setup for its caller

userns_remap_on() { [[ "$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null)" == *name=userns* ]]; }

# userns_check_ids SUBID_DIR BASE USER: the range BASE..BASE+65535 is free.
# Prints the reason on stderr and returns 1 when it is not.
userns_check_ids() {
  local dir="$1" base="$2" user="$3" file name start count used
  for file in "$dir/subuid" "$dir/subgid"; do
    [[ -e "$file" ]] || continue
    while IFS=: read -r name start count; do
      [[ "$start" =~ ^[0-9]+$ && "$count" =~ ^[0-9]+$ ]] || continue
      if [[ "$name" == "$user" ]]; then
        [[ "$start:$count" == "$base:65536" ]] || { echo "$file has another range for $user"; return 1; }
      elif (( start < base + 65536 && start + count > base )); then
        echo "$file: the range of $name overlaps $base"; return 1
      fi
    done < "$file"
  done >&2
  used="$( { getent passwd; getent group; } | awk -F: -v b="$base" '$3 >= b && $3 < b + 65536 { print $1 }')"
  [[ -z "$used" ]] || { echo "an account already uses an id in the range: ${used//$'\n'/ }" >&2; return 1; }
}

# userns_check_daemon_json FILE: absent, or a readable plain JSON object that
# does not set userns-remap. Returns 1 otherwise.
userns_check_daemon_json() {
  [[ ! -e "$1" ]] && return 0
  python3 -I -c '
import json, sys
c = json.load(open(sys.argv[1]))
sys.exit(not isinstance(c, dict) or "userns-remap" in c)' "$1" 2>/dev/null
}

# userns_enable DAEMON_JSON SUBID_DIR BASE USER: account, id range, daemon.json.
# The caller has run both checks and restarts Docker.
userns_enable() {
  local daemon_json="$1" dir="$2" base="$3" user="$4" file
  getent passwd "$user" >/dev/null ||
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
  for file in "$dir/subuid" "$dir/subgid"; do
    grep -qs "^$user:" "$file" || ( umask 022; printf '%s:%s:65536\n' "$user" "$base" >> "$file" )
  done
  python3 -I - "$daemon_json" "$user" <<'PY'
import json, os, sys
path, user = sys.argv[1:]
conf = json.load(open(path)) if os.path.exists(path) else {}
conf["userns-remap"] = user
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path + ".new", "w") as fh:
    json.dump(conf, fh, indent=2)
    fh.write("\n")
os.chmod(path + ".new", 0o644)
os.replace(path + ".new", path)
PY
}

# userns_write_base FILE BASE: the owner-set offset file, mode 0644.
userns_write_base() {
  mkdir -p -- "$(dirname -- "$1")"
  printf '%s\n' "$2" > "$1.new"
  chmod 0644 -- "$1.new"
  mv -fT -- "$1.new" "$1"
}

# userns_host_fresh DATA_DIR: no Haven data and no Docker containers, images or
# volumes. Prints what was found on stderr and returns 1 otherwise.
userns_host_fresh() {
  local data="$1" found=0
  if [[ -L "$data" ]] || { [[ -e "$data" ]] && { [[ ! -d "$data" ]] || [[ -n "$(find "$data" -mindepth 1 -print -quit 2>/dev/null)" ]]; }; }; then
    echo "$data already holds Haven data" >&2; found=1
  fi
  [[ -z "$(docker ps -aq 2>/dev/null)" ]] || { echo "Docker has containers" >&2; found=1; }
  [[ -z "$(docker images -q 2>/dev/null)" ]] || { echo "Docker has images" >&2; found=1; }
  [[ -z "$(docker volume ls -q 2>/dev/null)" ]] || { echo "Docker has volumes" >&2; found=1; }
  return "$found"
}

# userns_fresh_setup DATA_DIR DAEMON_JSON SUBID_DIR BASE_FILE
# New hosts only. Returns:
#   0  nothing to do: already remapped, or the host is not fresh (left as it is)
#   10 remap turned on by this call (USERNS_NEW_BASE is set)
#   11 a new host, but not root: nothing was changed (the caller decides)
#   1  stopped: id range overlap or unreadable daemon.json, or Docker
#      would not start; the reason is on stderr and nothing is left changed
userns_fresh_setup() {
  local data="$1" daemon_json="$2" dir="$3" base_file="$4" base="$USERNS_DEFAULT_BASE" user="$USERNS_REMAP_USER" why saved=""
  USERNS_NEW_BASE=""
  if userns_remap_on; then return 0; fi
  if ! why="$(userns_host_fresh "$data" 2>&1)"; then
    printf 'This host is not new (%s); its runtime is left unchanged.\n' "${why//$'\n'/; }"
    printf 'To move an existing host to userns-remap: sudo bash scripts/userns-cutover.sh check\n'
    return 0
  fi
  (( EUID == 0 )) || { echo "A new host is set up with userns-remap (ADR-0013) and that needs root: re-run with sudo." >&2; return 11; }
  userns_check_daemon_json "$daemon_json" ||
    { echo "$daemon_json cannot be read as a JSON object without userns-remap; fix it by hand, then re-run." >&2; return 1; }
  why="$(userns_check_ids "$dir" "$base" "$user" 2>&1)" ||
    { printf 'Cannot use the id range %s-%s: %s\n' "$base" "$(( base + 65535 ))" "${why//$'\n'/; }" >&2; return 1; }
  [[ ! -e "$daemon_json" ]] || { saved="$(mktemp)"; cp -p -- "$daemon_json" "$saved"; }
  userns_enable "$daemon_json" "$dir" "$base" "$user"
  if systemctl restart docker && userns_remap_on; then
    userns_write_base "$base_file" "$base"
    # shellcheck disable=SC2034 # read by the caller
    USERNS_NEW_BASE="$base"
    [[ -z "$saved" ]] || rm -f -- "$saved"
    return 10
  fi
  # Put the old daemon.json back so Docker starts as it did.
  if [[ -n "$saved" ]]; then cp -p -- "$saved" "$daemon_json"; rm -f -- "$saved"; else rm -f -- "$daemon_json"; fi
  systemctl restart docker || true
  echo "Docker did not start with userns-remap; daemon.json was put back. The $user account and its id range were left in place." >&2
  return 1
}

# userns_mkdir_mapped DIR UID GID BASE FRESH_REMAP: create DIR for a container
# that runs as UID:GID. Under a remap (BASE != 0) a directory this call creates
# is chowned to BASE+UID:BASE+GID. One that already exists is never re-owned,
# except an EMPTY one when FRESH_REMAP is 1 (this run just turned the remap on,
# so nothing can have written to it yet; scripts/bootstrap.sh pre-creates one).
userns_mkdir_mapped() {
  local dir="$1" uid="$2" gid="$3" base="$4" fresh_remap="$5" created=0 empty=0
  [[ -e "$dir" ]] || created=1
  (( created )) || [[ -n "$(find "$dir" -mindepth 1 -print -quit 2>/dev/null)" ]] || empty=1
  mkdir -p "$dir"
  (( base != 0 )) || return 0
  (( created || (empty && fresh_remap) )) || return 0
  chown "$(( uid + base )):$(( gid + base ))" "$dir" ||
    echo "Could not give ${dir} its mapped owner (run the installer as root)." >&2
  return 0
}
