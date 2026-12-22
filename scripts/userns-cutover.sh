#!/usr/bin/env bash
# Move the production Docker daemon to userns-remap, or back (ADR-0013, #534).
#
#   sudo bash scripts/userns-cutover.sh check      read-only; nothing stops
#   sudo bash scripts/userns-cutover.sh switch     check, ask, then cut over
#   sudo bash scripts/userns-cutover.sh rollback   ask, then go back
#   sudo bash scripts/userns-cutover.sh finish     after the reboot either one asks for
#
# OWNER-RUN ONLY. Nothing installs, schedules or calls it. Haven is offline
# from switch or rollback until finish. Each runs as the transient unit haven-cutover,
# so a dropped SSH session does not interrupt it: journalctl -fu haven-cutover.
#
# switch: stop everything, give the data its mapped owners and turn the remap on.
# rollback is the exact inverse, works after a switch that stopped at any step,
# and can be repeated. The other daemon does not know the networks of the first,
# so their bridges and firewall rules stay behind and Canvas refuses to start
# on them; only a reboot clears them. finish then runs the same
# render/start/verify step as a deploy. The remapped daemon has its own empty
# image store, so images are pulled and built again; the old store is kept,
# untouched, for rollback.
set -Eeuo pipefail
export LC_ALL=C
umask 077

die() { printf 'userns-cutover: %s\n' "$*" >&2; exit 1; }
say() { printf '\n==> %s\n' "$*"; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"

BASE=196608
REMAP_USER=haven-remap
MIN_FREE_GB=40
data="$HAVEN_DATA_DIR"
declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
base_file="${HAVEN_USERNS_BASE_FILE:-/etc/haven/userns-base}"
# Test seams; production uses the defaults.
daemon_json="${HAVEN_CUTOVER_DAEMON_JSON:-/etc/docker/daemon.json}"
subid_dir="${HAVEN_CUTOVER_SUBID_DIR:-/etc}"
state="${HAVEN_CUTOVER_STATE:-/root/haven-cutover}"
restore_result="${HAVEN_CUTOVER_RESTORE_RESULT:-/var/lib/haven-backup/restore-test-result}"
timers=(haven-backup-capture.timer haven-backup-check.timer haven-backup-restore-test.timer)
locks="${HAVEN_CUTOVER_LOCKS:-/run/lock}"
boot_id="${HAVEN_CUTOVER_BOOT_ID:-/proc/sys/kernel/random/boot_id}"
backup_jobs=(haven-backup-capture haven-backup-upload haven-backup-check haven-backup-restore-test haven-backup-forget)

(( EUID == 0 )) || die "run as root."
(( $# == 1 )) || die "usage: userns-cutover.sh check|switch|rollback|finish"

# --- the data ---------------------------------------------------------------
root_trees=() id_trees=()
find_trees() {
  local dir file
  root_trees=() id_trees=()
  for dir in "$data/ollama_data" "$data/webui_data" "$data/caddy"; do
    [[ ! -d "$dir" ]] || root_trees+=("$dir")
  done
  # Hermes runs as HAVEN_UID, or as container root when that is unset.
  if [[ -d "$data/hermes_data" ]]; then
    case "$(stat -c '%u' -- "$data/hermes_data")" in
      0|"$BASE") root_trees+=("$data/hermes_data") ;;
      *) id_trees+=("$data/hermes_data") ;;
    esac
  fi
  for dir in "$data/canvas_data/persona" "$data/canvas_data/projects" "$data/persona-archive"; do
    [[ ! -d "$dir" ]] || id_trees+=("$dir")
  done
  for file in "$declarations"/*.env; do
    [[ -f "$file" ]] || continue
    file="${file##*/}"
    while IFS= read -r -d '' dir; do id_trees+=("$dir"); done \
      < <(find "$data/${file%.env}_data" -mindepth 1 -maxdepth 1 -type d -print0)
  done
}

reown() {  # DIRECTION LEDGER_DIR [--dry-run]
  local direction="$1" ledgers="$2"; shift 2
  (( ${#root_trees[@]} == 0 )) ||
    python3 -IB "$script_dir/persona-reown.py" apply-root "${root_trees[@]}" --data-dir "$data" \
      --base "$BASE" --direction "$direction" --ledger "$ledgers/root" "$@" || return 1
  (( ${#id_trees[@]} == 0 )) ||
    python3 -IB "$script_dir/persona-reown.py" apply "${id_trees[@]}" \
      --base "$BASE" --direction "$direction" --ledger "$ledgers/ids" "$@" || return 1
}

# --- check ------------------------------------------------------------------
problems=0
ok() { printf '  OK    %s\n' "$*"; }
bad() { printf '  STOP  %s\n' "$*"; problems=$(( problems + 1 )); }

remap_on() { [[ "$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null)" == *name=userns* ]]; }

check_ids() {
  local file name start count used
  for file in "$subid_dir/subuid" "$subid_dir/subgid"; do
    [[ -e "$file" ]] || continue
    while IFS=: read -r name start count; do
      [[ "$start" =~ ^[0-9]+$ && "$count" =~ ^[0-9]+$ ]] || continue
      if [[ "$name" == "$REMAP_USER" ]]; then
        [[ "$start:$count" == "$BASE:65536" ]] || { bad "$file has another range for $REMAP_USER"; return; }
      elif (( start < BASE + 65536 && start + count > BASE )); then
        bad "$file: the range of $name overlaps $BASE"; return
      fi
    done < "$file"
  done
  used="$( { getent passwd; getent group; } | awk -F: -v b="$BASE" '$3 >= b && $3 < b + 65536 { print $1 }')"
  [[ -z "$used" ]] || { bad "an account already uses an id in the range: ${used//$'\n'/ }"; return; }
  ok "id range $BASE-$(( BASE + 65535 )) is free"
}

check_backup() {
  local unit stamp age
  for unit in haven-backup-capture haven-backup-upload; do
    stamp="$(systemctl show "$unit.service" -p ExecMainExitTimestamp --value)"
    if [[ -z "$stamp" || "$(systemctl show "$unit.service" -p Result --value)" != success ]]; then
      bad "$unit: no successful run. Run: sudo systemctl start haven-backup-capture.service"; continue
    fi
    age=$(( ( $(date +%s) - $(date -d "$stamp" +%s) ) / 3600 ))
    if (( age < 24 )); then ok "$unit succeeded ${age}h ago"
    else bad "$unit last ran ${age}h ago. Run: sudo systemctl start haven-backup-capture.service"; fi
  done
  if grep -q 'status=success' "$restore_result" 2>/dev/null; then ok "last restore test succeeded"
  else bad "no successful restore test. Run: sudo systemctl start haven-backup-restore-test.service"; fi
  for unit in "${backup_jobs[@]}"; do
    case "$(systemctl is-active "$unit.service" 2>/dev/null || true)" in
      active|activating|deactivating) bad "$unit is running; wait for it to finish" ;;
    esac
  done
}

run_check() {
  local free tree out try saved_root saved_ids scratch
  say "Settings"
  if ! docker info >/dev/null 2>&1; then bad "Docker does not answer"
  elif remap_on; then bad "userns-remap is already on"
  else ok "Docker runs without userns-remap"; fi
  if [[ "$(haven_userns_base --file 2>/dev/null || echo invalid)" == 0 ]]; then ok "no offset is set"
  else bad "$base_file already exists"; fi
  if [[ ! -e "$daemon_json" ]] || python3 -I -c '
import json, sys
c = json.load(open(sys.argv[1]))
sys.exit(not isinstance(c, dict) or "userns-remap" in c)' "$daemon_json" 2>/dev/null; then
    ok "$daemon_json can be extended"
  else bad "$daemon_json is not a plain JSON object without userns-remap"; fi
  check_ids
  free="$(df --output=avail -B1G -- "$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)" 2>/dev/null |
    tail -n 1 | tr -d ' ')" || free=0
  if (( ${free:-0} >= MIN_FREE_GB )); then ok "${free} GB free for the second image store"
  else bad "only ${free:-0} GB free, need $MIN_FREE_GB"; fi
  say "Backups"
  check_backup
  say "Data owners (dry run)"
  find_trees
  scratch="$(mktemp -d)"
  saved_root=("${root_trees[@]}") saved_ids=("${id_trees[@]}")
  # One tree at a time, so one refusal does not hide the next.
  for tree in "${saved_root[@]}" "${saved_ids[@]}"; do
    root_trees=() id_trees=("$tree")
    if [[ " ${saved_root[*]} " == *" $tree "* ]]; then root_trees=("$tree") id_trees=(); fi
    # A live app may delete a file mid-scan; that is not a finding.
    for try in 1 2 3; do
      out="$(reown to-mapped "$scratch" --dry-run 2>&1)" && try=ok && break
      [[ "$out" == *'No such file'* ]] || break
    done
    if [[ "$try" == ok ]]; then ok "${tree#"$data"/}: ${out##*would change }"
    else bad "${tree#"$data"/}: ${out##*REFUSED: }"; fi
  done
  rmdir -- "$scratch"
  root_trees=("${saved_root[@]}") id_trees=("${saved_ids[@]}")
  if (( problems )); then
    printf '\nRESULT: NOT READY (%s to fix). Nothing was changed.\n' "$problems"
    return 1
  fi
  printf '\nRESULT: READY. Nothing was changed.\n'
}

# --- steps ------------------------------------------------------------------
stop_units() {
  local unit
  systemctl stop "${timers[@]}"
  # The deploy step starts these again. Docker pulls Canvas in on every start,
  # so it is disabled until then too.
  if systemctl cat haven-canvas.service >/dev/null 2>&1; then
    systemctl disable --now haven-canvas.service
  fi
  for unit in haven-admin-agent.service haven-persona-start.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then systemctl stop "$unit"; fi
  done
}

stop_all() {
  local ids
  say "Stopping Haven"
  stop_units
  ids="$(docker ps -q)"
  # shellcheck disable=SC2086 # one container id per word
  [[ -z "$ids" ]] || docker stop $ids >/dev/null
  [[ -z "$(docker ps -q)" ]] || { printf 'A container is still running.\n' >&2; return 1; }
  # The status page never removes its socket when it is stopped, and refuses to
  # start on one with another owner. It holds no data.
  rm -f -- "$data/status-verifier/backup.sock"
}

ask_reboot() {
  cat -- "$boot_id" > "$state/finish-after-boot"
  printf '\nRESULT: %s. Haven stays offline until you reboot and finish:\n' "$1"
  printf '  1. sudo reboot\n  2. sudo bash %s/userns-cutover.sh finish\n' "$script_dir"
}

start_all() {
  local sha
  say "Starting Haven (pulls and builds images; this is the long part)"
  # doctor, inside the deploy step, fails while the backup timer is stopped.
  systemctl start "${timers[@]}"
  cd -- "$HAVEN_APP_DIR"
  sha="$(git rev-parse HEAD)"
  bash scripts/deploy-remote.sh "$sha"
  if systemctl cat haven-persona-start.service >/dev/null 2>&1; then
    systemctl start haven-persona-start.service
  fi
}

hold_deploys() {  # a merge must not deploy in the middle; same locks as deploy-host.py
  local name fd
  for name in hybrid-ai-deploy.lock haven-deploy.lock; do
    exec {fd}>"$locks/$name"
    flock -n "$fd" || die "a deploy is running; try again when it has finished."
  done
}

new_ledgers() { mkdir -p -- "$state"; mktemp -d -- "$state/$1.XXXXXXXX"; }

do_switch() {
  local ledgers file
  hold_deploys
  run_check || die "not ready."
  trap 'printf "\nSWITCH FAILED. Go back with: sudo bash %s/userns-cutover.sh rollback\n" "$script_dir" >&2' ERR
  ledgers="$(new_ledgers switch)"
  rm -f -- "$state/daemon.json.before" "$state/finish-after-boot"
  [[ ! -e "$daemon_json" ]] || cp -a -- "$daemon_json" "$state/daemon.json.before"
  : > "$state/switched"
  stop_all
  say "Giving the data its mapped owners"
  reown to-mapped "$ledgers"
  say "Turning userns-remap on"
  getent passwd "$REMAP_USER" >/dev/null ||
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$REMAP_USER"
  for file in "$subid_dir/subuid" "$subid_dir/subgid"; do
    grep -qs "^$REMAP_USER:" "$file" || ( umask 022; printf '%s:%s:65536\n' "$REMAP_USER" "$BASE" >> "$file" )
  done
  python3 -I - "$daemon_json" "$REMAP_USER" <<'PY'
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
  printf '%s\n' "$BASE" > "$base_file.new"
  chmod 0644 -- "$base_file.new"
  mv -fT -- "$base_file.new" "$base_file"
  systemctl restart docker
  remap_on || { printf 'Docker did not turn the remap on.\n' >&2; false; }
  ask_reboot SWITCHED
}

do_rollback() {
  local ledgers
  [[ -e "$state/switched" ]] || die "no switch was started on this host; nothing to roll back."
  hold_deploys
  trap 'printf "\nROLLBACK FAILED. Fix the cause above, then run it again.\n" >&2' ERR
  ledgers="$(new_ledgers rollback)"
  rm -f -- "$state/finish-after-boot"
  # A daemon.json Docker cannot start from must not block the way back.
  if docker info >/dev/null 2>&1; then stop_all
  else stop_units; fi
  say "Turning userns-remap off"
  if [[ -e "$state/daemon.json.before" ]]; then cp -a -- "$state/daemon.json.before" "$daemon_json"
  else rm -f -- "$daemon_json"; fi
  rm -f -- "$base_file"
  systemctl reset-failed docker 2>/dev/null || true
  systemctl restart docker
  ! remap_on || { printf 'Docker still runs with the remap.\n' >&2; false; }
  stop_all
  say "Giving the data its original owners"
  find_trees
  reown to-unmapped "$ledgers"
  rm -f -- "$state/switched"
  ask_reboot 'ROLLED BACK'
}

check_finish() {
  [[ -e "$state/finish-after-boot" ]] || die "nothing to finish."
  [[ "$(<"$state/finish-after-boot")" != "$(<"$boot_id")" ]] || die "reboot first: sudo reboot"
}

do_finish() {
  check_finish
  hold_deploys
  trap 'printf "\nFINISH FAILED. Fix the cause above, then run it again.\n" >&2' ERR
  start_all
  rm -f -- "$state/finish-after-boot"
  printf '\nRESULT: FINISHED.\n'
}

launch() {  # WORD STEP
  local answer follow rc=0
  if [[ -n "$1" ]]; then
    read -r -p "Haven goes offline now. Type $1 to continue: " answer
    [[ "$answer" == "$1" ]] || die "cancelled; nothing was changed."
  fi
  journalctl -f -n 0 -o cat -u haven-cutover.service & follow=$!
  systemd-run --unit=haven-cutover --collect --wait --quiet \
    --property=WorkingDirectory="$HAVEN_APP_DIR" --setenv=HOME=/root \
    --setenv=HAVEN_ENV_FILE="${HAVEN_ENV_FILE:-/etc/haven/haven.env}" \
    /bin/bash "$script_dir/userns-cutover.sh" "$2" || rc=$?
  sleep 1
  kill "$follow" 2>/dev/null || true
  exit "$rc"
}

case "$1" in
  check) run_check ;;
  switch) run_check || exit 1; launch SWITCH run-switch ;;
  rollback) launch ROLLBACK run-rollback ;;
  finish) check_finish; launch '' run-finish ;;
  run-switch) do_switch ;;      # internal: inside the haven-cutover unit
  run-rollback) do_rollback ;;  # internal
  run-finish) do_finish ;;      # internal
  *) die "usage: userns-cutover.sh check|switch|rollback|finish" ;;
esac
