#!/usr/bin/env bash
# ADR-0013 option B, stage 1 (#535): rehearse Docker userns-remap on a SECOND,
# ISOLATED dockerd. Owner-run, root, on the Jarvis host. See
# docs/haven/rehearsal-userns.md for the design, the exact commands and the
# ADR-0013 results template.
#
#   sudo bash scripts/rehearsal-userns.sh preflight --i-am-the-owner
#   sudo bash scripts/rehearsal-userns.sh run       --i-am-the-owner [--base DIR] [--report FILE]
#                                                   [--busybox FILE] [--python-image-tar FILE --python-image-ref REF]
#                                                   [--real-images-tar FILE [--real-image-timeout SECS]]
#   sudo bash scripts/rehearsal-userns.sh teardown  --i-am-the-owner [--base DIR]
#
# SAFETY MODEL (each item is enforced below, not just described):
#  * The production daemon, its containers, networks, iptables chains, data and
#    secrets are never modified. The only production access is a read-only
#    listing (`ps -a`, `network ls`; anything else is refused in code) plus
#    iptables-save / ip link reads, taken before, during and after for R1.
#  * Two dockerd instances in ONE network namespace would both program
#    DOCKER, DOCKER-USER, FORWARD and NAT, and a starting dockerd rebuilds its
#    chains. That cannot be isolated, so the second dockerd runs INSIDE its own
#    network namespace: it owns private iptables tables, bridges and routes
#    there, with Haven's real persona firewall policy applied to them. The
#    namespace has no route to the host, the LAN or the internet (its default
#    route points at a black-hole dummy link). If isolation cannot be proved,
#    the harness stops, tears down and reports that; it never falls back to the
#    host namespace.
#  * No production secret is used: no device key, no key store, no R2, no
#    ledger, no persona account. The fscrypt directory uses a random key held
#    in a rehearsal-only file. provision-persona.sh is NOT run, because it
#    writes the production reservation ledger and host accounts.
#  * Everything the harness creates is named haven-rehearsal* or lives under
#    its own directories, and is removed by teardown (also run on any exit).
#
#  * OPTIONAL real-image check (#545): only when the owner passes
#    --real-images-tar (a `docker save` of the stack's own pinned images). The
#    tar is loaded into the SECOND daemon only; the containers run with
#    --network none and publish nothing, so no egress and no registry pull is
#    possible or offered. Without the flag the run is exactly the offline run.
#
# Result lines are sanitized: fixed words, counts and synthetic numeric IDs only.
set -Eeuo pipefail
export LC_ALL=C
umask 077

PROGRAM=rehearsal-userns
die() { printf '%s: %s\n' "$PROGRAM" "$*" >&2; exit 1; }
note() { printf '%s: %s\n' "$PROGRAM" "$*" >&2; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd -- "$script_dir/.." && pwd)"

# ---- gate: explicit, root, owner ------------------------------------------
mode="${1:-}"
[[ "$mode" =~ ^(preflight|run|teardown)$ ]] || {
  printf 'Usage: sudo bash scripts/rehearsal-userns.sh {preflight|run|teardown} --i-am-the-owner [options]\n' >&2
  exit 2
}
shift
owner_flag='' base_arg='' report='' busybox_arg='' py_tar='' py_ref='' real_tar='' real_timeout=600
while (( $# )); do
  case "$1" in
    --i-am-the-owner) owner_flag=1 ;;
    --base) base_arg="${2:?--base needs a directory}"; shift ;;
    --report) report="${2:?--report needs a file}"; shift ;;
    --busybox) busybox_arg="${2:?--busybox needs a file}"; shift ;;
    --python-image-tar) py_tar="${2:?needs a file}"; shift ;;
    --python-image-ref) py_ref="${2:?needs an image reference}"; shift ;;
    --real-images-tar) real_tar="${2:?--real-images-tar needs a file}"; shift ;;
    --real-image-timeout) real_timeout="${2:?--real-image-timeout needs seconds}"; shift ;;
    *) die "Unknown option: $1" ;;
  esac
  shift
done
[[ -n "$owner_flag" ]] || die "Refusing to run: pass --i-am-the-owner to confirm this is an explicit, owner-run rehearsal (it creates a second Docker daemon on this host)."
[[ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ]] || die "Refusing to run with DOCKER_HOST or DOCKER_CONTEXT set; the harness picks every daemon explicitly."

# Fixtures may relocate host paths ONLY with the test flag and a root directory;
# production runs have R empty. The root check below is skipped only there.
R=''
if [[ "${HAVEN_REHEARSAL_TEST:-}" == 1 ]]; then
  R="${HAVEN_REHEARSAL_ROOT:?test mode needs HAVEN_REHEARSAL_ROOT}"
  [[ -d "$R" ]] || die "HAVEN_REHEARSAL_ROOT is not a directory."
else
  (( EUID == 0 )) || die "Refusing to run: root is required (run it with sudo, as the host owner)."
fi

# ---- constants -------------------------------------------------------------
# Optional real images (#545): each service's pinned image tag from docker-compose.yml,
# digest removed (`docker save` keeps tags).
declare -A PIN=()
if [[ -n "$real_tar" ]]; then
  while read -r _svc _ref; do PIN[$_svc]="$_ref"; done < <(python3 -I - "$repo_dir/docker-compose.yml" <<'PY'
import re, sys
inside = None
for line in open(sys.argv[1], encoding="utf-8").read().splitlines():
    if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
        inside = line.strip()[:-1]
        continue
    match = inside and re.match(r"^    image:\s*(\S+)", line)
    if match:
        ref = match.group(1)
        default = re.fullmatch(r"\$\{[A-Z_]+:-(.+)\}", ref)
        print(inside, (default.group(1) if default else ref).split("@", 1)[0])
        inside = None
PY
  )
fi
NS=haven-rehearsal            # the second daemon's network namespace
NSC=haven-rehearsal-c         # a throwaway client namespace (R4)
REMAP_USER=haven-rehearsal
REMAP_COMMENT='haven-rehearsal ADR-0013 harness account (removed by teardown)'
IMG=haven-rehearsal/synthetic:1
PROXY_STANDIN=haven-rehearsal-proxy
# Address plan, all inside 10.238.0.0/15 (production uses 10.231.x, 172.28.x):
BIP=10.238.0.1/24                 # the second daemon's docker0 equivalent
POOL_BASE=10.238.128.0/17         # its default pool for unpinned networks
FILES_IN_SUBNET=10.239.32.0/24    # analogue of haven-files-in (proxy 10.239.32.2)
SRV_HOST=10.239.250.1             # published-port address inside the namespace
CLIENT_TRUSTED=10.239.250.10      # inside trusted_only (10.0.0.0/8)
CLIENT_UNTRUSTED=198.51.100.10    # documentation range, outside trusted_only
UPLINK_GW=10.239.255.2            # black-hole next hop on a dummy link
OVERLAP_NET=10.238.0.0/15
PA=rehearsal-a PB=rehearsal-b UA=998 UB=997   # synthetic personas, synthetic IDs
RUN="$R/run/haven-rehearsal"
BASE_DEFAULT="$R/var/lib/haven-rehearsal"
PROD_SOCK="$R/var/run/docker.sock"
SNAPS="$R/run/haven-rehearsal-snap"   # R1 baselines; outlive teardown, removed last
SOCK="$RUN/docker.sock"
PIDFILE="$RUN/dockerd.pid"
EXEC_ROOT="$RUN/exec"
CFG="$RUN/daemon.json"
PROC="$R/proc"
LOCK="$R/run/haven-rehearsal.lock"
FW_HELPER="${HAVEN_REHEARSAL_FW_HELPER:-$script_dir/lib/rehearsal-firewall.py}"
FS_HELPER="${HAVEN_REHEARSAL_FS_HELPER:-$script_dir/lib/rehearsal-fscrypt.py}"
[[ "${HAVEN_REHEARSAL_TEST:-}" == 1 ]] || { FW_HELPER="$script_dir/lib/rehearsal-firewall.py"; FS_HELPER="$script_dir/lib/rehearsal-fscrypt.py"; }

if [[ -n "$base_arg" ]]; then
  BASE="$base_arg"
elif [[ -f "$RUN/base" ]]; then
  BASE="$(<"$RUN/base")"
else
  BASE="$BASE_DEFAULT"
fi
[[ "$BASE" == /* && "$BASE" != / && "$BASE" =~ ^/[A-Za-z0-9_./-]+$ && "$BASE" != *..* ]] ||
  die "--base must be a plain absolute path."
[[ "$BASE" == *haven-rehearsal* ]] || die "--base must contain 'haven-rehearsal' so teardown can only ever remove rehearsal data."
DATA="$BASE/data"
DATA_ROOT="$BASE/docker"

# ---- results ---------------------------------------------------------------
declare -A RES=() DET=()
ORDER=(R1 R2 R3 R4 R5 R6 R7 R8 R9 R10 R11 R12)
REAL_SERVICES=(caddy ollama open-webui)
if [[ -n "$real_tar" ]]; then for _s in "${REAL_SERVICES[@]}"; do ORDER+=("IMG-$_s"); done; fi
clean() { LC_ALL=C tr -cd 'A-Za-z0-9 _.:;=/+,()<>%-' <<< "$1" | cut -c1-400; }
result() { # ID PASS|FAIL|SKIP detail
  RES[$1]="$2"; DET[$1]="$(clean "$3")"
  note "$1 $2 ${DET[$1]}"
}

# ---- command wrappers ------------------------------------------------------
RDC=(env -u DOCKER_HOST -u DOCKER_CONTEXT "DOCKER_CONFIG=$RUN/dc" docker --host "unix://$SOCK")
rd() { "${RDC[@]}" "$@"; } # the rehearsal daemon, always by explicit socket
pd() { # the production daemon: read-only listings only
  case "${1:-} ${2:-}" in
    "ps -a" | "network ls") ;;
    *) die "internal error: refused production daemon command" ;;
  esac
  env -u DOCKER_HOST -u DOCKER_CONTEXT docker --host "unix://$PROD_SOCK" "$@"
}
nsx() { ip netns exec "$NS" "$@"; }
nsc() { ip netns exec "$NSC" "$@"; }
BB=/bin/busybox   # inside the synthetic image

# ---- address and ID planning -----------------------------------------------
plan_base() { # first free subuid/subgid start, clear of every account and range
  python3 -I - "$R/etc/subuid" "$R/etc/subgid" "$R/etc/passwd" "$R/etc/group" <<'PY'
import sys
top = 1_000_000
for path in sys.argv[1:3]:
    try:
        for line in open(path):
            parts = line.strip().split(":")
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                top = max(top, int(parts[1]) + int(parts[2]))
    except FileNotFoundError:
        pass
for path, column in ((sys.argv[3], 2), (sys.argv[4], 2)):
    try:
        for line in open(path):
            parts = line.split(":")
            if len(parts) > column and parts[column].isdigit():
                top = max(top, int(parts[column]) + 1)
    except FileNotFoundError:
        pass
print(-(-top // 65536) * 65536)
PY
}

overlap_check() { # refuse if anything on the host already uses the rehearsal ranges
  local routes
  routes="$({ ip -o -4 addr show; ip -o -4 route show table all; } 2>/dev/null || true)"
  python3 -I -c '
import ipaddress, re, sys
net = ipaddress.ip_network(sys.argv[1])
hits = 0
for token in re.findall(r"\d+\.\d+\.\d+\.\d+(?:/\d+)?", sys.stdin.read()):
    try:
        if ipaddress.ip_network(token, strict=False).overlaps(net):
            hits += 1
    except ValueError:
        pass
sys.exit(1 if hits else 0)' "$OVERLAP_NET" <<<"$routes"
}

# ---- production snapshots (R1) ---------------------------------------------
snapshot_production() { # LABEL: read-only
  local d="$SNAPS/$1"
  mkdir -p "$d"
  { iptables-save 2>/dev/null || true; } | sed -e '/^#/d' -e 's/ *\[[0-9]*:[0-9]*\]$//' > "$d/v4"
  { ip6tables-save 2>/dev/null || true; } | sed -e '/^#/d' -e 's/ *\[[0-9]*:[0-9]*\]$//' > "$d/v6"
  # Host links by name (no addresses), minus nothing: a new host bridge or veth shows up.
  { ip -o link show | awk -F': ' '{print $2}' | sed 's/@.*//' | sort; } > "$d/links"
  pd ps -a --no-trunc --format '{{.ID}} {{.Names}}' | sort > "$d/containers"
  pd network ls --no-trunc --format '{{.ID}} {{.Name}} {{.Driver}}' | sort > "$d/networks"
}
compare_production() { # A B -> prints differing categories, returns 1 on any change
  local c changed=()
  for c in v4 v6 links containers networks; do
    cmp -s "$SNAPS/$1/$c" "$SNAPS/$2/$c" || changed+=("$c")
  done
  (( ${#changed[@]} == 0 )) || { printf '%s' "${changed[*]}"; return 1; }
}

# ---- lifecycle -------------------------------------------------------------
STARTED=''
CGROUP="$R/sys/fs/cgroup/haven-rehearsal"
ours() { # PID: one of the daemon-side processes this harness started?
  local cmd
  [[ -r "$PROC/$1/cmdline" ]] || return 1
  cmd="$(tr '\0' ' ' < "$PROC/$1/cmdline")"
  [[ "$cmd" == *"$RUN/"* || "$cmd" == *"$BASE/"* ]] || return 1
  case "$(basename -- "${cmd%% *}")" in
    dockerd | containerd | containerd-shim* | runc | docker-proxy | busybox) return 0 ;;
  esac
  return 1
}
our_pids() {
  local d pid
  for d in "$PROC"/[0-9]*; do
    pid="${d##*/}"
    [[ "$pid" != "$$" ]] || continue
    if ours "$pid"; then printf '%s\n' "$pid"; fi
  done
}

teardown() {
  set +e
  local pid p
  if [[ -S "$SOCK" ]] && command -v docker >/dev/null; then
    # Workloads first (Docker refuses to remove a network in use), then the
    # persona firewall state, while the namespace still exists.
    local personas containers
    containers="$(rd ps -aq 2>/dev/null)"
    # shellcheck disable=SC2086 # one word per container id
    [[ -z "$containers" ]] || rd rm -f $containers >/dev/null 2>&1
    personas="$(rd network ls --format '{{.Name}}' 2>/dev/null | grep -E '^haven-persona-rehearsal-' || true)"
    for p in $personas; do nsx python3 -IB "$FW_HELPER" "$SOCK" --remove "$p" >/dev/null 2>&1; done
  fi
  if [[ -r "$RUN/listeners" ]]; then
    while read -r pid; do
      if ours "$pid"; then kill "$pid" 2>/dev/null; fi
    done < "$RUN/listeners"
  fi
  # fscrypt: drop the synthetic key before the directories go away.
  for p in "$PA" "$PB"; do
    if [[ -d "$DATA/${p}_data" ]]; then python3 -IB "$FS_HELPER" drop "$DATA/${p}_data" >/dev/null 2>&1; fi
  done
  # Stop the second dockerd by pidfile, only after confirming it is ours.
  pid="$(cat "$PIDFILE" 2>/dev/null)"
  if [[ "$pid" =~ ^[0-9]+$ ]] && ours "$pid"; then
    kill -TERM "$pid" 2>/dev/null
    for _ in $(seq 1 60); do [[ -r "$PROC/$pid/cmdline" ]] || break; sleep 0.5; done
  fi
  for pid in $(our_pids); do kill -KILL "$pid" 2>/dev/null; done
  # Anything still in the rehearsal cgroup (a container whose shim died).
  if [[ -d "$CGROUP" ]]; then
    [[ ! -w "$CGROUP/cgroup.kill" ]] || echo 1 > "$CGROUP/cgroup.kill"
    sleep 1
    find "$CGROUP" -depth -type d -exec rmdir {} + 2>/dev/null
  fi
  # Mounts live in the daemon's private mount namespace and vanish with it; undo
  # any that leaked into this one, but only under our own directories.
  if [[ -r "$R/proc/self/mounts" ]]; then
    while read -r _ mnt _; do
      case "$mnt" in "$BASE"/* | "$RUN"/*) umount -l "$mnt" 2>/dev/null ;; esac
    done < <(sort -r "$R/proc/self/mounts")
  fi
  ip netns del "$NS" 2>/dev/null
  ip netns del "$NSC" 2>/dev/null
  rm -rf -- "$DATA" "$DATA_ROOT" "$BASE/.haven-rehearsal-owned" 2>/dev/null
  rmdir "$BASE" 2>/dev/null
  rm -rf -- "$RUN" 2>/dev/null
  # The remap account and its subordinate ranges, only if this harness made them.
  if getent passwd "$REMAP_USER" >/dev/null 2>&1; then
    if [[ "$(getent passwd "$REMAP_USER" | cut -d: -f5)" == "$REMAP_COMMENT" ]]; then
      local range
      range="$(awk -F: -v u="$REMAP_USER" '$1 == u {printf "%d-%d", $2, $2 + $3 - 1}' "$R/etc/subuid" 2>/dev/null)"
      [[ -z "$range" ]] || usermod --del-subuids "$range" --del-subgids "$range" "$REMAP_USER" 2>/dev/null
      userdel "$REMAP_USER" 2>/dev/null
    else
      note "NOT removing existing account $REMAP_USER: it was not created by this harness."
    fi
  fi
  set -e
  return 0
}

leftovers() { # prints what remains; returns 1 when anything does (R12)
  local found=()
  [[ ! -e "$SOCK" ]] || found+=(socket)
  [[ ! -e "$PIDFILE" ]] || found+=(pidfile)
  [[ -z "$(our_pids)" ]] || found+=(process)
  local namespaces
  namespaces="$(ip netns list 2>/dev/null || true)"
  if grep -q -e "^$NS\b" -e "^$NSC\b" <<< "$namespaces"; then found+=(netns); fi
  [[ ! -d "$CGROUP" ]] || found+=(cgroup)
  [[ ! -d "$BASE" ]] || found+=(data)
  [[ ! -d "$RUN" ]] || found+=(rundir)
  ! getent passwd "$REMAP_USER" >/dev/null 2>&1 || found+=(account)
  ! grep -q "^$REMAP_USER:" "$R/etc/subuid" 2>/dev/null || found+=(subuid)
  ! grep -q "^$REMAP_USER:" "$R/etc/subgid" 2>/dev/null || found+=(subgid)
  (( ${#found[@]} == 0 )) || { printf '%s' "${found[*]}"; return 1; }
}

# Teardown, then the post-teardown evidence (R12 leftovers, R1 final), then the report.
conclude() {
  set +e
  DAEMON_LOG="$(daemon_log_tail)" # teardown removes the log
  teardown
  finish_teardown_results
  rm -rf -- "$SNAPS"
  print_report
}
# shellcheck disable=SC2329 # invoked by the EXIT trap
on_exit() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$STARTED" ]]; then
    note "tearing down the rehearsal daemon and everything it created"
    STARTED=''
    conclude
    (( status != 0 )) || status=$EXIT_CODE
  fi
  exit "$status"
}

# A previous run's leftovers are removed first, which makes a run idempotent. The
# base directory is only ever cleaned if it is empty or carries our marker.
base_is_ours() {
  [[ ! -e "$BASE" || -f "$BASE/.haven-rehearsal-owned" || -z "$(ls -A -- "$BASE" 2>/dev/null)" ]]
}
clean_previous() {
  base_is_ours || die "$BASE exists, is not empty and is not a rehearsal directory; choose another --base."
  local left
  if ! left="$(leftovers)"; then
    note "found leftovers from an earlier run ($left); removing them first (idempotent)"
    teardown
    left="$(leftovers)" || die "Could not clean the previous rehearsal ($left). Resolve it by hand."
  fi
}

# ---- preflight --------------------------------------------------------------
need() { command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"; }
static_elf() { # FILE: a static ELF (no PT_INTERP), so it runs as the only file of an image
  python3 -I - "$1" <<'PY'
import struct, sys
data = open(sys.argv[1], "rb").read(4096)
if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
    sys.exit(1)
phoff, = struct.unpack_from("<Q", data, 32)
phentsize, phnum = struct.unpack_from("<HH", data, 54)
for index in range(phnum):
    kind, = struct.unpack_from("<I", data, phoff + index * phentsize)
    if kind == 3:  # PT_INTERP: dynamically linked
        sys.exit(1)
sys.exit(0)
PY
}
preflight() {
  local cmd
  for cmd in ip iptables-save dockerd docker useradd usermod userdel getent python3 flock \
             timeout tar awk sed cmp setpriv unshare mount; do need "$cmd"; done
  [[ -S "$PROD_SOCK" ]] || die "The production Docker socket is not available; R1 needs it for its read-only before/after comparison. Not running."
  pd ps -a --format '{{.ID}}' >/dev/null 2>&1 || die "The production daemon is not queryable; R1 cannot be compared. Not running."
  [[ "$(cat "$R/proc/sys/user/max_user_namespaces" 2>/dev/null || echo 0)" -gt 0 ]] ||
    die "The kernel allows no user namespaces; userns-remap cannot work."
  local bb="${busybox_arg:-/bin/busybox}"
  [[ -f "$bb" ]] || die "A static busybox is needed for the synthetic images (install busybox-static, or pass --busybox FILE)."
  static_elf "$bb" || [[ "${HAVEN_REHEARSAL_TEST:-}" == 1 && "${HAVEN_REHEARSAL_BB_STUB:-}" == 1 ]] ||
    die "$bb is not a static executable; install busybox-static or pass --busybox FILE."
  [[ -f "$repo_dir/persona-apps/sample-web/compose.yml" && -f "$repo_dir/scripts/persona-firewall.py" &&
     -f "$repo_dir/status/Caddyfile.tmpl" ]] || die "Run from a complete Haven checkout."
  [[ -f "$FW_HELPER" && -f "$FS_HELPER" ]] || die "Missing rehearsal helper."
  local left
  left="$(leftovers)" || die "Leftovers of an earlier rehearsal exist ($left). Run the teardown command first (a run does this itself)."
  if getent passwd "$REMAP_USER" >/dev/null 2>&1; then die "Account $REMAP_USER exists but is not a harness leftover."; fi
  overlap_check || die "The host already uses addresses inside $OVERLAP_NET; the rehearsal pool would overlap. Not running."
  [[ -z "$py_tar$py_ref" || ( -n "$py_tar" && -n "$py_ref" ) ]] || die "Pass --python-image-tar and --python-image-ref together."
  if [[ -n "$real_tar" ]]; then
    [[ -f "$real_tar" && -r "$real_tar" ]] || die "--real-images-tar must be a readable file (a docker save tar)."
    if ! [[ "$real_timeout" =~ ^[0-9]{1,4}$ ]] || (( real_timeout < 1 || real_timeout > 1800 )); then
      die "--real-image-timeout must be 1 to 1800 seconds."
    fi
    local svc
    for svc in proxy ollama open-webui status; do
      [[ -n "${PIN[$svc]:-}" ]] || die "No pinned image for service $svc in docker-compose.yml."
    done
  fi
}

# ---- build the rehearsal ----------------------------------------------------
setup_remap_user() {
  REMAP_BASE="$(plan_base)"
  [[ "$REMAP_BASE" =~ ^[0-9]+$ ]] || die "Could not plan a subordinate ID range."
  useradd --system --no-create-home --shell /usr/sbin/nologin --comment "$REMAP_COMMENT" "$REMAP_USER"
  usermod --add-subuids "$REMAP_BASE-$((REMAP_BASE + 65535))" --add-subgids "$REMAP_BASE-$((REMAP_BASE + 65535))" "$REMAP_USER"
  if ! grep -q "^$REMAP_USER:$REMAP_BASE:65536$" "$R/etc/subuid" ||
     ! grep -q "^$REMAP_USER:$REMAP_BASE:65536$" "$R/etc/subgid"; then
    die "The subordinate ID ranges were not recorded as planned."
  fi
}

setup_namespaces() {
  ip netns add "$NS"
  ip netns add "$NSC"
  nsx ip link set lo up
  nsc ip link set lo up
  # Black-hole uplink: gives persona-firewall.py a gateway and an uplink device
  # to read, but leads nowhere (dummy links drop every frame).
  nsx ip link add hrup0 type dummy
  nsx ip addr add 10.239.255.1/30 dev hrup0
  nsx ip link set hrup0 up
  nsx ip route add default via "$UPLINK_GW" dev hrup0
  # Client path for R4: a veth pair between the two rehearsal namespaces only.
  nsx ip link add hrsv0 type veth peer name hrcl0 netns "$NSC"
  nsx ip addr add "$SRV_HOST/24" dev hrsv0
  nsx ip link set hrsv0 up
  nsx ip route add 198.51.100.0/24 dev hrsv0
  nsc ip addr add "$CLIENT_TRUSTED/24" dev hrcl0
  nsc ip addr add "$CLIENT_UNTRUSTED/24" dev hrcl0
  nsc ip link set hrcl0 up
}

write_config() {
  mkdir -p "$RUN/dc" "$EXEC_ROOT" "$BASE" "$DATA" "$DATA_ROOT"
  chmod 0700 "$RUN" "$RUN/dc"
  # Docker needs the remapped root to traverse the data-root's parents.
  chmod 0711 "$BASE" "$DATA_ROOT"
  chmod 0700 "$DATA"
  printf '%s' "$BASE" > "$RUN/base"
  : > "$BASE/.haven-rehearsal-owned"
  cat > "$CFG" <<JSON
{
  "hosts": ["unix://$SOCK"],
  "data-root": "$DATA_ROOT",
  "exec-root": "$EXEC_ROOT",
  "pidfile": "$PIDFILE",
  "userns-remap": "$REMAP_USER",
  "bip": "$BIP",
  "default-address-pools": [{"base": "$POOL_BASE", "size": 24}],
  "iptables": true,
  "ip6tables": false,
  "ipv6": false,
  "cgroup-parent": "haven-rehearsal",
  "exec-opts": ["native.cgroupdriver=cgroupfs"],
  "live-restore": false,
  "log-level": "warn"
}
JSON
}

# The daemon's private mount namespace, in two steps, because `ip netns exec`
# replaces /sys with a fresh sysfs that has no cgroup mount ("Devices cgroup
# isn't mounted"). Step 1 keeps a bind of the host's cgroup tree; step 2, inside
# the network namespace, puts it back. It is a bind, not a new cgroup2 mount: a
# new mount would reset the host-wide cgroup2 options (nsdelegate and so on).
# Step 2 also hides the host's /run/containerd: dockerd adopts a containerd it
# finds there, and that is production's. Hidden, it starts its own under EXEC_ROOT.
# shellcheck disable=SC2016 # both expand in the shells they are passed to
DAEMON_STEP1='set -e
mount --rbind "$3" "$4"
exec ip netns exec "$1" bash -c "$2" _ "$4" "$3" "$5" "$6"'
# shellcheck disable=SC2016
DAEMON_STEP2='set -e
mount --rbind "$1" "$2"
if [[ -d "$3" ]]; then mount -t tmpfs -o mode=0711 tmpfs "$3"; fi
exec dockerd --config-file "$4"'

start_daemon() {
  local _ launcher
  : > "$RUN/dockerd.log"
  mkdir -p "$RUN/cgroup"
  setsid unshare --mount --propagation private -- bash -c "$DAEMON_STEP1" _ \
    "$NS" "$DAEMON_STEP2" "$R/sys/fs/cgroup" "$RUN/cgroup" "$R/run/containerd" "$CFG" \
    >> "$RUN/dockerd.log" 2>&1 < /dev/null &
  launcher=$! # every step execs, so this is dockerd itself
  for _ in $(seq 1 120); do
    [[ -S "$SOCK" ]] && rd version >/dev/null 2>&1 && break
    kill -0 "$launcher" 2>/dev/null || { note "dockerd exited during startup"; return 1; }
    sleep 0.5
  done
  rd version >/dev/null 2>&1 || { note "dockerd did not become ready"; return 1; }
  # Give the socket the production shape (root:docker 0660); the group is a
  # synthetic number if no docker group exists. Used by R11 only.
  DOCKER_GID="$(getent group docker 2>/dev/null | cut -d: -f3 || true)"
  DOCKER_GID="${DOCKER_GID:-990}"
  chgrp "$DOCKER_GID" "$SOCK" 2>/dev/null || true
  chmod 0660 "$SOCK"
}

prove_isolation() { # the daemon runs in its own netns, and the netns holds its rules
  local pid ns_daemon ns_init
  pid="$(cat "$PIDFILE" 2>/dev/null)"
  [[ "$pid" =~ ^[0-9]+$ ]] || { ISOLATION="no pidfile"; return 1; }
  ns_daemon="$(readlink "$PROC/$pid/ns/net" 2>/dev/null)"
  ns_init="$(readlink "$PROC/1/ns/net" 2>/dev/null)"
  [[ -n "$ns_daemon" && -n "$ns_init" && "$ns_daemon" != "$ns_init" && "$ns_daemon" != "$(readlink "$PROC/$$/ns/net" 2>/dev/null)" ]] ||
    { ISOLATION="dockerd shares a network namespace with the host"; return 1; }
  # Capture first: grep -q would SIGPIPE the writer and trip pipefail.
  local rules
  rules="$(nsx iptables-save 2>/dev/null)"
  grep -q -e '^:DOCKER ' -e '^:DOCKER-USER ' <<< "$rules" ||
    { ISOLATION="dockerd rules not found in its namespace"; return 1; }
  ISOLATION="dockerd in its own network namespace, rules private to it"
}

build_image() {
  local bb="${busybox_arg:-/bin/busybox}" root="$RUN/rootfs" app
  mkdir -p "$root/bin" "$root/tmp" "$root/www/cgi-bin"
  install -m 0755 "$bb" "$root/bin/busybox"
  for app in sh httpd nc ps id touch ls cat sleep echo stat wget test true cp mkdir; do
    ln -sf busybox "$root/bin/$app"
  done
  # umask 077 would leave / and /bin at 0700, closed to every persona uid.
  chmod 0755 "$root" "$root/bin"
  chmod 1777 "$root/tmp"
  echo ok > "$root/www/index.html"
  chmod 0644 "$root/www/index.html"
  # The R4 responder: reports the source address the container observed.
  # shellcheck disable=SC2016 # the CGI script text is literal; it expands in the container
  printf '#!/bin/busybox sh\necho "Content-Type: text/plain"\necho\necho "$REMOTE_ADDR"\n' > "$root/www/cgi-bin/ip"
  chmod 0755 "$root/www/cgi-bin/ip" "$root/www" "$root/www/cgi-bin"
  tar --numeric-owner --owner=0 --group=0 -C "$root" -cf - . | rd import - "$IMG" >/dev/null
  rm -rf -- "$root"
  if [[ -n "$py_tar" ]]; then rd load -i "$py_tar" >/dev/null; fi
  # Optional real images (#545): loaded into the rehearsal daemon's own store only.
  if [[ -n "$real_tar" ]]; then rd load -i "$real_tar" >/dev/null 2>> "$RUN/dockerd.log" || REAL_LOAD=failed; fi
}


# A throwaway probe container on the rehearsal daemon; returns the command's status.
probe() { # ID UID GID [docker run args] -- command...
  local id="$1" uid="$2" gid="$3"
  shift 3
  local -a extra=()
  while (( $# )) && [[ "$1" != -- ]]; do extra+=("$1"); shift; done
  shift
  # No network unless the probe names one; Docker refuses "none" plus another.
  [[ " ${extra[*]} " == *" --network "* ]] || extra+=(--network none)
  local rc=0
  timeout 90 "${RDC[@]}" run --rm --pull never \
    --label "dev.haven.rehearsal.probe=$id" --user "$uid:$gid" --cap-drop ALL \
    --security-opt no-new-privileges=true --pids-limit 64 --memory 64m "${extra[@]}" "$IMG" "$@" >/dev/null 2>> "$RUN/dockerd.log" || rc=$?
  return "$rc"
}

# Mapped data tree for one synthetic persona (production layout, ADR-0008/0011).
make_persona_tree() { # NAME UID
  local d="$DATA/${1}_data" child
  mkdir -m 0700 "$d"
  chown 0:0 "$d"
  FSCRYPT[$1]=unencrypted
  if [[ "$FSCRYPT_OK" == yes && "$1" == "$PA" ]]; then
    python3 -IB "$FS_HELPER" create "$d" "$RUN/$1.key" >/dev/null && FSCRYPT[$1]=encrypted
  fi
  for child in persona projects sample-web; do
    mkdir -m 0700 "$d/$child"
    chown "$((REMAP_BASE + $2)):$((REMAP_BASE + $2))" "$d/$child"
  done
  printf 'synthetic rehearsal file, no real data\n' > "$d/projects/index.txt"
  chown "$((REMAP_BASE + $2)):$((REMAP_BASE + $2))" "$d/projects/index.txt"
  printf 'synthetic\n' > "$d/persona/capture-me"
  chmod 0600 "$d/persona/capture-me"
  chown "$((REMAP_BASE + $2)):$((REMAP_BASE + $2))" "$d/persona/capture-me"
  printf '%s:%s:%s\n' "$1" "$2" "$2" >> "$RUN/ledger"
}

PERSONA_IP='' PERSONA_IP_B=''
bring_up_networks() {
  # Proxy-side network (analogue of haven-files-in), then the persona networks
  # through Haven's real persona-firewall policy run inside the namespace.
  rd network create --driver bridge --subnet "$FILES_IN_SUBNET" \
    --opt com.docker.network.bridge.name=haven-files-in haven-files-in >/dev/null
  local out
  out="$(nsx python3 -IB "$FW_HELPER" "$SOCK" "haven-persona-$PA" true "$UA" 3:8000)" || return 1
  PERSONA_IP="$(awk '$2 == 8000 {print $1; exit}' <<< "$out")"
  out="$(nsx python3 -IB "$FW_HELPER" "$SOCK" "haven-persona-$PB" false "$UB" 3:8000)" || return 1
  PERSONA_IP_B="$(awk '$2 == 8000 {print $1; exit}' <<< "$out")"
  [[ -n "$PERSONA_IP" && -n "$PERSONA_IP_B" ]]
}

compose_a() { # the real persona-apps/sample-web definition, image and command swapped
  PERSONA_UID=$UA PERSONA_GID=$UA PERSONA_DATA_DIR="$DATA/${PA}_data" PERSONA_NETWORK="haven-persona-$PA" \
    PERSONA_SAMPLE_WEB_IP="$PERSONA_IP" \
    "${RDC[@]}" compose -p "haven-rehearsal-$PA" \
      -f "$repo_dir/persona-apps/sample-web/compose.yml" -f "$RUN/override.yml" "$@"
}
write_override() {
  cat > "$RUN/override.yml" <<YAML
services:
  sample-web:
    image: $IMG
    command: ["$BB", "httpd", "-f", "-p", "8000", "-h", "/shared"]
    healthcheck:
      test: ["NONE"]
YAML
}
# The harness' reference start guard: refuse a locked persona, as
# provision-persona.sh --check does for the production start path.
start_persona() {
  local state
  state="$(python3 -IB "$FS_HELPER" status "$DATA/${PA}_data" "$RUN/$PA.key" 2>/dev/null)" || return 3
  [[ "$state" != locked ]] || return 3
  compose_a up -d --pull never >/dev/null 2>> "$RUN/dockerd.log"
}

# ---- the checks -------------------------------------------------------------
# Inside a check, `ok` and `detail` are the caller's locals. want/refuse run a
# command and record which outcome was expected; nothing is hidden in && || chains.
add() { detail+="${detail:+; }$1"; }
want() { local good="$1" bad="$2"; shift 2; if "$@" >/dev/null; then add "$good"; else ok=0; add "$bad"; fi; }
refuse() { local good="$1" bad="$2"; shift 2; if "$@" >/dev/null; then ok=0; add "$bad"; else add "$good"; fi; }
# A probe the persona must NOT manage. Docker's own errors (125 to 127) are not a
# denial, so an unusable image or mount can never look like a pass.
# shellcheck disable=SC2329 # these helpers are passed by name to want and refuse
probe_denied() { local rc=0; probe "$@" || rc=$?; (( rc > 0 && rc < 125 )); }
finish() { result "$1" "$([[ $ok == 1 ]] && echo PASS || echo FAIL)" "$detail"; }
host_uid_of() { stat -c %u "$PROC/$1" 2>/dev/null || ps -o uid= -p "$1" | tr -d ' '; }
# shellcheck disable=SC2329
eq() { [[ "$1" == "$2" ]]; }

check_r2() {
  local ok=1 detail='' cid pid
  if ! cid="$(rd run -d --pull never --user "$UA:$UA" --network none --read-only --cap-drop ALL \
      -v "$DATA/${PA}_data/persona:/w" "$IMG" "$BB" sleep 120 2>> "$RUN/dockerd.log")"; then
    result R2 FAIL "container did not start under remap"
    return
  fi
  pid="$(rd inspect -f '{{.State.Pid}}' "$cid" 2>/dev/null)"
  want "container uid $UA runs as host uid base+$UA" "container host uid is not base+$UA" \
    eq "$(host_uid_of "$pid")" "$((REMAP_BASE + UA))"
  refuse "write outside its mounts refused" "wrote outside its mounts" rd exec "$cid" "$BB" touch /outside
  want "writable mount is writable" "writable mount not writable" rd exec "$cid" "$BB" touch /w/inside
  rd rm -f "$cid" >/dev/null 2>&1
  want "image built on the rehearsal data-root by import (no registry pull)" "image missing" rd image inspect "$IMG"
  finish R2
}

# shellcheck disable=SC2329
persona_chains_present() { # BRIDGE: inside the rehearsal namespace only
  local rules
  rules="$(nsx iptables-save -t filter)"
  grep -q -e '-A FORWARD .*haven-persona' <<< "$rules" && grep -q "^:$1-out" <<< "$rules"
}

check_r3() {
  local ok=1 detail='' bridge gw
  bridge="$(python3 -I -c 'import hashlib,sys;print("hp"+hashlib.sha256(sys.argv[1].encode()).hexdigest()[:12])' "haven-persona-$PA")"
  want "named bridge present" "named bridge missing" nsx ip link show "$bridge"
  want "fixed address pin holds" "fixed address pin broken" \
    eq "$(rd inspect -f '{{(index .NetworkSettings.Networks "haven-persona-'"$PA"'").IPAddress}}' "haven-rehearsal-$PA-sample-web-1" 2>/dev/null)" "$PERSONA_IP"
  want "persona chains are in the namespace" "persona chains missing" \
    persona_chains_present "$bridge"
  # Positive control first, so a dead network cannot pass the negatives.
  want "same-persona control reachable" "same-persona control unreachable" \
    probe r3-ctl "$UA" "$UA" --network "haven-persona-$PA" -- "$BB" wget -q -T 4 -O - "http://$PERSONA_IP:8000/index.txt"
  rd rm -f "haven-rehearsal-$PB-server" >/dev/null 2>&1
  want "second persona server up" "second persona server not up" \
    rd run -d --pull never --name "haven-rehearsal-$PB-server" --user "$UB:$UB" --network "haven-persona-$PB" \
      --ip "$PERSONA_IP_B" "$IMG" "$BB" httpd -f -p 8000 -h /www
  # Its own network must get an answer, or a dead server would look like a block.
  want "second persona control reachable" "second persona control unreachable" \
    probe r3-ctl-b "$UB" "$UB" --network "haven-persona-$PB" -- "$BB" wget -q -T 4 -O - "http://$PERSONA_IP_B:8000/"
  want "persona-to-persona blocked" "persona-to-persona REACHED" \
    probe_denied r3-p2p "$UA" "$UA" --network "haven-persona-$PA" -- "$BB" wget -q -T 4 -O - "http://$PERSONA_IP_B:8000/"
  gw="$(rd network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "haven-persona-$PA" 2>/dev/null)"
  mkdir -p "$RUN/www"
  echo ok > "$RUN/www/index.html"
  nsx "$BB_HOST" httpd -f -p 9099 -h "$RUN/www" >/dev/null 2>&1 &
  echo $! >> "$RUN/listeners"
  sleep 1
  want "host listener up (control)" "host listener not up" nsx "$BB_HOST" wget -q -T 3 -O - "http://127.0.0.1:9099/"
  want "host-gateway blocked" "host-gateway REACHED" \
    probe_denied r3-gw "$UA" "$UA" --network "haven-persona-$PA" -- "$BB" wget -q -T 4 -O - "http://$gw:9099/"
  finish R3
}

# The responder may report the peer as 1.2.3.4, [::ffff:1.2.3.4] or ::ffff:1.2.3.4. Print the
# plain address; anything that is not a valid IPv4 or IPv6 address fails with no output.
# shellcheck disable=SC2329
norm_ip() {
  python3 -I -c '
import ipaddress, sys
a = sys.argv[1].strip()
if a.startswith("[") and a.endswith("]"): a = a[1:-1]
try:
    ip = ipaddress.ip_address(a)
except ValueError:
    sys.exit(1)
print(getattr(ip, "ipv4_mapped", None) or ip)' "$1" 2>/dev/null
}
# shellcheck disable=SC2329
trusted_model() { # RANGES TRUSTED UNTRUSTED: the Caddyfile.tmpl trusted_only decision
  python3 -I -c '
import ipaddress, sys
try:
    nets = [ipaddress.ip_network(t, strict=False) for t in sys.argv[1].split()]
    t, u = ipaddress.ip_address(sys.argv[2]), ipaddress.ip_address(sys.argv[3])
except ValueError:
    sys.exit(1)
def trusted(a): return any(a in n for n in nets if a.version == n.version)
sys.exit(0 if nets and trusted(t) and not trusted(u) else 1)' "$@" 2>/dev/null
}
check_r4() {
  local ok=1 detail='' seen_t seen_u ranges
  if ! rd run -d --pull never --name "$PROXY_STANDIN" --network haven-files-in --ip 10.239.32.2 \
      -p "$SRV_HOST:8080:80" "$IMG" "$BB" httpd -f -p 80 -h /www >/dev/null 2>&1; then
    result R4 FAIL "proxy stand-in did not start"
    return
  fi
  sleep 1
  nsc ip route replace "$SRV_HOST" dev hrcl0 src "$CLIENT_TRUSTED"
  seen_t="$(nsc "$BB_HOST" wget -q -T 4 -O - "http://$SRV_HOST:8080/cgi-bin/ip" 2>/dev/null | tr -d '\r\n ')"
  nsc ip route replace "$SRV_HOST" dev hrcl0 src "$CLIENT_UNTRUSTED"
  seen_u="$(nsc "$BB_HOST" wget -q -T 4 -O - "http://$SRV_HOST:8080/cgi-bin/ip" 2>/dev/null | tr -d '\r\n ')"
  seen_t="$(norm_ip "$seen_t")" || seen_t=invalid
  seen_u="$(norm_ip "$seen_u")" || seen_u=invalid
  want "source address survives DNAT for a trusted and an untrusted client" "DNAT changed the source address" \
    eq "$seen_t,$seen_u" "$CLIENT_TRUSTED,$CLIENT_UNTRUSTED"
  ranges="$(grep -m1 'not remote_ip' "$repo_dir/status/Caddyfile.tmpl" | sed 's/.*not remote_ip//')"
  want "trusted_only ranges of Caddyfile.tmpl admit the trusted source and refuse the other" "trusted_only ranges disagree" \
    trusted_model "$ranges" "$seen_t" "$seen_u"
  add "Caddy itself not run (no egress to pull it): this is the DNAT and range model, not the Caddy binary"
  rd rm -f "$PROXY_STANDIN" >/dev/null 2>&1
  finish R4
}

check_r5() {
  local ok=1 detail=''
  want "0:0:700 parents hold" "parent mode differs" eq "$(stat -c %u:%g:%a "$DATA/${PA}_data" "$DATA/${PB}_data" | sort -u)" 0:0:700
  want "mapped child writable by its persona" "mapped child not writable" \
    probe r5-write "$UA" "$UA" -v "$DATA/${PA}_data/persona:/w" -- "$BB" touch /w/written
  want "other persona's child not readable" "other persona's child READABLE" \
    probe_denied r5-read-b "$UA" "$UA" -v "$DATA/${PB}_data/persona:/other:ro" -- "$BB" cat /other/capture-me
  want "parent unchanged after use" "parent changed" eq "$(stat -c %u:%g:%a "$DATA/${PA}_data")" 0:0:700
  finish R5
}

check_r6() {
  local ok=1 detail='' marker="$RUN/firewall-ready" measured="$RUN/status-measured" rc=0
  want "repo file readable read-only as a mapped uid" "repo file unreadable as a mapped uid" \
    probe r6-repo "$UA" "$UA" -v "$repo_dir/status/Caddyfile.tmpl:/etc/c:ro" -- "$BB" cat /etc/c
  want "read-only bind enforced" "read-only bind writable" \
    probe_denied r6-ro "$UA" "$UA" -v "$repo_dir/status/Caddyfile.tmpl:/etc/c:ro" -- "$BB" touch /etc/c
  install -m 0444 /dev/null "$marker"
  want "0444 firewall-ready style marker readable" "marker unreadable" \
    probe r6-marker "$UA" "$UA" -v "$marker:/run/m:ro" -- "$BB" test -r /run/m
  mkdir -p "$measured"
  chmod 0755 "$measured"
  echo x > "$measured/f"
  chmod 0644 "$measured/f"
  want "measured read-only mount works" "measured mount failed" \
    probe r6-measured "$UA" "$UA" --mount "type=bind,src=$measured,dst=/data/m,readonly" -- "$BB" ls /data/m
  probe r6-missing "$UA" "$UA" --mount "type=bind,src=$RUN/absent,dst=/x" -- "$BB" true || rc=$?
  if (( rc == 125 )) && [[ ! -e "$RUN/absent" ]]; then add "missing bind source refused, not created"; else ok=0; add "missing bind source accepted or created"; fi
  finish R6
}

check_r7() {
  local ok=1 detail='' cid c1 c2
  # shellcheck disable=SC2016 # expands in the container's shell
  local ticker='i=0; while :; do i=$((i+1)); echo $i > /w/tick; sleep 1; done'
  if [[ "$(stat -fc %T "$R/sys/fs/cgroup" 2>/dev/null || true)" != cgroup2fs ]]; then
    result R7 SKIP "host cgroup is not v2; limits not read back"
    return
  fi
  if ! cid="$(rd run -d --pull never --user "$UA:$UA" --network none --cap-drop ALL --memory 64m --cpus 0.5 --pids-limit 32 \
      -v "$DATA/${PA}_data/persona:/w" "$IMG" "$BB" sh -c "$ticker" 2>> "$RUN/dockerd.log")"; then
    result R7 FAIL "container did not start"
    return
  fi
  sleep 3
  want "pause accepted" "pause refused" rd pause "$cid"
  c1="$(cat "$DATA/${PA}_data/persona/tick" 2>/dev/null)"
  sleep 3
  c2="$(cat "$DATA/${PA}_data/persona/tick" 2>/dev/null)"
  want "pause freezes the workload" "pause did not freeze it" eq "${c1:+same}" "$([[ "$c1" == "$c2" ]] && echo same)"
  want "unpause accepted" "unpause refused" rd unpause "$cid"
  sleep 3
  c2="$(cat "$DATA/${PA}_data/persona/tick" 2>/dev/null)"
  want "unpause resumes it" "unpause did not resume it" eq "${c2:+moved}" "$([[ -n "$c2" && "$c2" != "$c1" ]] && echo moved)"
  want "memory limit effective" "memory limit not effective" eq "$(rd exec "$cid" "$BB" cat /sys/fs/cgroup/memory.max 2>/dev/null)" 67108864
  want "pids limit effective" "pids limit not effective" eq "$(rd exec "$cid" "$BB" cat /sys/fs/cgroup/pids.max 2>/dev/null)" 32
  want "cpu limit effective" "cpu limit not effective" eq "$(rd exec "$cid" "$BB" cat /sys/fs/cgroup/cpu.max 2>/dev/null)" "50000 100000"
  rd rm -f "$cid" >/dev/null 2>&1
  finish R7
}

# shellcheck disable=SC2329
as_capture() { # CMD...: an unprivileged uid holding only CAP_DAC_READ_SEARCH, like the capture unit
  setpriv --reuid=65534 --regid=65534 --clear-groups \
    --bounding-set=-all,+dac_read_search --inh-caps=-all,+dac_read_search \
    --ambient-caps=-all,+dac_read_search -- "$@"
}
# shellcheck disable=SC2329
as_nobody() { setpriv --reuid=65534 --regid=65534 --clear-groups -- "$@"; }
# Shell text run as the dropped account; $1 is read-probe.sh, $2 the path. Literal here.
# shellcheck disable=SC2016
CAN_READ='source "$1"; probe_can_read "$2"'
# shellcheck disable=SC2016
WALK_CLEAN='source "$1"; [[ -z "$(find_unreadable "$2")" ]]'
listing() { (cd -- "$1" && find . -xdev -printf '%P %U:%G %m %y\n' | sort); }
reown() { # DIR OFFSET LEDGER: shift every owner by OFFSET, recording old and new first
  local dir="$1" off="$2" ledger="$3" path u g new
  : > "$ledger"
  while IFS=' ' read -r -d '' u g path; do
    printf '%s\t%s:%s\t%s:%s\n' "$path" "$u" "$g" "$((u + off))" "$((g + off))" >> "$ledger"
  done < <(find "$dir" -xdev -mindepth 1 -printf '%U %G %p\0')
  while IFS=$'\t' read -r path _ new; do chown -h "$new" -- "$path"; done < "$ledger"
}
reverse_ledger() { local path old; while IFS=$'\t' read -r path old _; do chown -h "$old" -- "$path"; done < "$1"; }

check_r8() {
  local ok=1 detail='' f="$DATA/${PA}_data/persona/capture-me"
  want "fixture is owned by a mapped id" "fixture not mapped" eq "$(stat -c %u "$f")" "$((REMAP_BASE + UA))"
  want "capture-style account reads a mapped-owner file" "capture-style read failed" as_capture bash -c "$CAN_READ" _ "$repo_dir/scripts/lib/read-probe.sh" "$f"
  refuse "same account without the capability is refused (control)" "control read succeeded" as_nobody bash -c "$CAN_READ" _ "$repo_dir/scripts/lib/read-probe.sh" "$f"
  want "read-probe walk of the persona tree finds nothing unreadable" "an entry is unreadable to the capture account" \
    as_capture bash -c "$WALK_CLEAN" _ "$repo_dir/scripts/lib/read-probe.sh" "$DATA/${PA}_data"
  add "production backup.sh not run (it writes production state and R2)"
  finish R8
}

check_r9() {
  local ok=1 detail='' src="$RUN/r9-src" dst="$RUN/r9-dst" cap="$RUN/r9.tar" before after
  # A pre-migration ("rootful era") tree: owners are the plain persona ids.
  mkdir -p "$src/persona"
  printf 'synthetic\n' > "$src/persona/file"
  chmod 0600 "$src/persona/file"
  chown -R "$UA:$UA" "$src/persona"
  chmod 0700 "$src"
  before="$(listing "$src")"
  tar --numeric-owner -C "$src" -cf "$cap" .
  # Into the MAPPED layout: extract, then apply the mapping step.
  mkdir -p "$dst"
  chmod 0700 "$dst"
  tar --numeric-owner -p -C "$dst" -xf "$cap"
  reown "$dst" "$REMAP_BASE" "$RUN/r9-ledger"
  want "mapped restore opens as the persona in a container" "mapped restore not openable by the persona" \
    probe r9-open "$UA" "$UA" -v "$dst/persona:/w:ro" -- "$BB" cat /w/file
  # Into an UNMAPPED layout: the inverse mapping gives back the original owners.
  reverse_ledger "$RUN/r9-ledger"
  after="$(listing "$dst")"
  want "inverse mapping reproduces the original listing (owner, mode, type)" "inverse listing differs" eq "$after" "$before"
  want "unmapped restore is owned by the plain persona uid and its mode admits the owner" "unmapped owner or mode wrong" \
    eq "$(stat -c %u:%g:%a "$dst/persona/file")" "$UA:$UA:600"
  add "capture is tar, not backup/restore.sh (that touches production state and R2)"
  rm -rf -- "$src" "$dst" "$cap" "$RUN/r9-ledger"
  finish R9
}

check_r10() {
  local ok=1 detail='' d="$RUN/r10" before after n
  mkdir -p "$d/a/b"
  printf 'x\n' > "$d/a/b/f"
  printf 'y\n' > "$d/a/g"
  ln -s b/f "$d/a/link"
  chown -R -h "$UA:$UA" "$d/a"
  chown "$UB:$UB" "$d/a/g"
  chmod 0640 "$d/a/g"
  before="$(listing "$d/a")"
  reown "$d/a" "$REMAP_BASE" "$d/ledger"
  n="$(wc -l < "$d/ledger")"
  want "re-ownership applied to $n ledger entries, symlink itself included" "re-ownership not applied" \
    eq "$(stat -c %u "$d/a/b/f"):$(stat -c %u "$d/a/link" 2>/dev/null)" "$((REMAP_BASE + UA)):$((REMAP_BASE + UA))"
  reverse_ledger "$d/ledger"
  after="$(listing "$d/a")"
  want "reversal listing identical to the original" "reversal listing differs" eq "$after" "$before"
  rm -rf -- "$d"
  finish R10
}

check_r11() {
  local ok=1 detail='' sdir="$RUN/sockdir" lp
  want "old docker-group arrangement fails closed under remap" "old arrangement still has socket access" \
    probe_denied r11-old "$UA" "$DOCKER_GID" -v "$SOCK:/var/run/docker.sock:ro" -- "$BB" test -r /var/run/docker.sock
  chmod 0666 "$SOCK"
  want "control: the same probe succeeds when the socket is world-readable" "control probe could not read" \
    probe r11-ctl "$UA" "$DOCKER_GID" -v "$SOCK:/var/run/docker.sock:ro" -- "$BB" test -r /var/run/docker.sock
  chmod 0660 "$SOCK"
  if [[ -n "$PEER_REF" ]]; then
    mkdir -p "$sdir"
    chmod 0755 "$sdir"
    python3 -I - "$sdir/peer.sock" "$RUN/peer.out" <<'PY' &
import os, socket, struct, sys
path, out = sys.argv[1:3]
server = socket.socket(socket.AF_UNIX)
server.bind(path)
os.chmod(path, 0o666)
server.listen(1)
server.settimeout(60)
conn, _ = server.accept()
creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
open(out, "w").write(str(struct.unpack("3i", creds)[1]))
PY
    lp=$!
    sleep 1
    rd run --rm --pull never --user "$UA:$UA" --network none -v "$sdir:/run/s" "$PEER_REF" python3 -c \
      'import socket; s=socket.socket(socket.AF_UNIX); s.connect("/run/s/peer.sock"); s.send(b"x")' >/dev/null 2>&1 || true
    wait "$lp" 2>/dev/null || true
    want "SO_PEERCRED shows the mapped host uid to a root listener" "SO_PEERCRED did not show base+uid" \
      eq "$(cat "$RUN/peer.out" 2>/dev/null)" "$((REMAP_BASE + UA))"
    add "read-only status proxy not built yet (stage 2, #532)"
    finish R11
  else
    add "SO_PEERCRED not tested (needs --python-image-tar, or --real-images-tar with the status image); read-only status proxy not built yet (stage 2, #532)"
    if (( ok == 0 )); then result R11 FAIL "$detail"; else result R11 SKIP "$detail"; fi
  fi
}

check_r12_locked() {
  local ok=1 detail='' d="$DATA/${PA}_data" before after rc=0
  if [[ "${FSCRYPT[$PA]:-}" != encrypted ]]; then
    R12_LOCKED="SKIP the filesystem lacks fscrypt support, so the locked boot was not tested"
    return
  fi
  compose_a down >/dev/null 2>&1 || true
  before="$(listing "$d")"
  if ! python3 -IB "$FS_HELPER" lock "$d" >/dev/null 2>&1; then
    R12_LOCKED="FAIL could not lock the synthetic directory"
    return
  fi
  start_persona >/dev/null 2>&1 || rc=$?
  want "locked start refused by the guard" "locked start was ALLOWED" eq "$rc" 3
  refuse "an unguarded start also fails closed (no plaintext over ciphertext)" "an unguarded start succeeded on a locked directory" \
    compose_a up -d --pull never
  compose_a down >/dev/null 2>&1 || true
  python3 -IB "$FS_HELPER" unlock "$d" "$RUN/$PA.key" >/dev/null 2>&1 || ok=0
  after="$(listing "$d")"
  want "no files created while locked" "the locked attempt changed the tree" eq "$after" "$before"
  want "starts after unlock" "did not start after unlock" start_persona
  R12_LOCKED="$([[ $ok == 1 ]] && echo PASS || echo FAIL) $detail"
}

# ---- optional real images (#545) ----------------------------------------------
# Runs the stack's real, pinned images under remap, offline (--network none), each
# with a data directory the HARNESS owns as base:base. That is exactly what the
# re-ownership step for root-written directories (#543) must produce, so the
# check is meaningful today and the harness step can later be swapped for the
# real tool. A control run with a root-owned (0:0) directory must be refused.

# ---- reporting ---------------------------------------------------------------
PEER_REF='' REAL_LOAD=''
DAEMON_LOG='' R12_LOCKED='' R12_TEAR='' ISOLATION='' REMAP_BASE='' DOCKER_GID='' DOCKER_VERSION='' STORAGE_DRIVER=''
declare -A FSCRYPT=()
FSCRYPT_OK=no
BB_HOST=''
EXIT_CODE=0
finish_teardown_results() {
  local left joined state tear diff_cat
  if left="$(leftovers)"; then R12_TEAR="PASS teardown left no process, socket, namespace, cgroup, account or data"
  else R12_TEAR="FAIL teardown left: $left"; fi
  # R1, after teardown too: production must still equal the baseline.
  if [[ -d "$SNAPS/before" ]]; then
    snapshot_production final 2>/dev/null || true
    if ! diff_cat="$(compare_production before final)"; then
      result R1 FAIL "production changed by the time teardown finished: $diff_cat"
    fi
  fi
  joined="${R12_LOCKED:-SKIP locked boot not reached}"
  state="${joined%% *}" tear="${R12_TEAR%% *}"
  if [[ "$state" == FAIL || "$tear" == FAIL ]]; then result R12 FAIL "${joined#* }; ${R12_TEAR#* }"
  elif [[ "$state" == SKIP ]]; then result R12 SKIP "${joined#* }; ${R12_TEAR#* }"
  else result R12 PASS "${joined#* }; ${R12_TEAR#* }"; fi
}

# The end of the second daemon's log, for a failed run's report. The report is
# pasted into a public ADR, so addresses and the host name are masked.
daemon_log_tail() {
  [[ -s "$RUN/dockerd.log" ]] || return 0
  tail -n 60 "$RUN/dockerd.log" | python3 -I -c '
import re, sys
host = sys.argv[1]
for line in sys.stdin.buffer.read().decode("ascii", "replace").splitlines():
    line = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "<ip>", line)
    line = re.sub(r"(?<![\w:])(?=[0-9A-Fa-f:]*(?:::|(?::[0-9A-Fa-f]+){4}))[0-9A-Fa-f:]{3,}(?![\w:])", "<ip>", line)
    if host:
        line = re.sub(r"(?<!\w)" + re.escape(host) + r"(?!\w)", "<host>", line)
    print(re.sub(r"[^\x20-\x7e]|`", "?", line)[:400])' "$(uname -n)"
}

print_report() {
  local id overall=PASS state skips=0 text
  for id in "${ORDER[@]}"; do
    if [[ -z "${RES[$id]:-}" ]]; then RES[$id]=SKIP; DET[$id]="not reached"; fi
    state="${RES[$id]}"
    [[ "$state" != FAIL ]] || overall=FAIL
    [[ "$state" != SKIP ]] || skips=$((skips + 1))
  done
  [[ "$overall" == FAIL || $skips == 0 ]] || overall=INCOMPLETE
  text="$(
    printf '#### Rehearsal results: ADR-0013 option B stage 1 (#535)\n\n'
    printf -- '- Run (UTC): %s; harness sha256 %s\n' "$(date -u +%Y-%m-%dT%H:%MZ)" "$(sha256sum "$script_dir/rehearsal-userns.sh" | cut -c1-12)"
    printf -- '- Isolation: %s\n' "$(clean "${ISOLATION:-not established}")"
    printf -- '- Docker: %s; kernel %s; arch %s\n' "$(clean "${DOCKER_VERSION:-unknown}")" "$(clean "$(uname -r)")" "$(uname -m)"
    printf -- '- Remap: user %s, one daemon-wide range of 65536 IDs; storage driver %s\n' "$REMAP_USER" "$(clean "${STORAGE_DRIVER:-unknown}")"
    if [[ -n "$real_tar" ]]; then
      printf -- '- Real images: from an owner-supplied tar, no network; data directories made base:base by the harness (stand-in for #543)\n'
    fi
    printf '\n'
    printf '| ID | Result | Evidence |\n| --- | --- | --- |\n'
    for id in "${ORDER[@]}"; do printf '| %s | %s | %s |\n' "$id" "${RES[$id]}" "${DET[$id]}"; done
    printf '\nOverall: %s' "$overall"
    case "$overall" in
      INCOMPLETE) printf ' (%s check(s) skipped; a skip is not a pass)' "$skips" ;;
      FAIL) printf ' (see FAIL rows; the owner may stop and stay on option D)' ;;
    esac
    printf '\n'
    if [[ "$overall" == FAIL && -n "$DAEMON_LOG" ]]; then
      # shellcheck disable=SC2016 # the backticks are a Markdown fence
      printf '\nEnd of the second daemon and probe log (addresses and host name masked):\n\n```text\n%s\n```\n' "$DAEMON_LOG"
    fi
  )"
  printf '%s\n' "$text"
  if [[ -n "$report" ]]; then ( umask 077; printf '%s\n' "$text" > "$report" ); fi
  case "$overall" in PASS) EXIT_CODE=0 ;; INCOMPLETE) EXIT_CODE=3 ;; *) EXIT_CODE=1 ;; esac
}

# ---- main ---------------------------------------------------------------------
case "$mode" in
  preflight)
    preflight
    printf 'preflight OK. A run would create: namespaces %s and %s, account %s with a 65536 subordinate range starting at %s, data under %s, and one dockerd on a private socket. The production daemon is only listed read-only.\n' \
      "$NS" "$NSC" "$REMAP_USER" "$(plan_base)" "$BASE"
    exit 0
    ;;
  teardown)
    mkdir -p "$(dirname -- "$LOCK")"
    exec 9> "$LOCK"
    flock -n 9 || die "Another rehearsal run holds the lock."
    base_is_ours || die "$BASE is not a rehearsal directory; refusing to remove it."
    teardown
    rm -rf -- "$SNAPS"
    if left="$(leftovers)"; then printf 'teardown complete: nothing of the rehearsal remains.\n'; exit 0; fi
    die "teardown incomplete; remaining: $left"
    ;;
esac

# mode == run
mkdir -p "$(dirname -- "$LOCK")"
exec 9> "$LOCK"
flock -n 9 || die "Another rehearsal run holds the lock."
clean_previous
preflight
BB_HOST="${busybox_arg:-/bin/busybox}"
trap on_exit EXIT
trap 'exit 130' INT TERM
STARTED=1
mkdir -p "$RUN"
chmod 0700 "$RUN"
: > "$RUN/ledger"
rm -rf -- "$SNAPS"
mkdir -p "$SNAPS"
chmod 0700 "$SNAPS"
snapshot_production before
snap_compare() { # LABEL: snapshot now, compare with the baseline, print differing categories
  snapshot_production "$1"
  compare_production before "$1"
}

setup_remap_user
setup_namespaces
write_config
if ! start_daemon; then
  result R1 FAIL "second daemon did not start"
  exit 1
fi
if ! prove_isolation; then
  result R1 FAIL "isolation not proved ($ISOLATION), so stopped before any check"
  exit 1
fi
if ! diff_cat="$(snap_compare started)"; then
  result R1 FAIL "production changed when the second daemon started ($diff_cat); stopped"
  exit 1
fi
DOCKER_VERSION="$(rd version -f '{{.Server.Version}}' 2>/dev/null || true)"
STORAGE_DRIVER="$(rd info -f '{{.Driver}}' 2>/dev/null || true)"
SECURITY_OPTIONS="$(rd info -f '{{json .SecurityOptions}}' 2>/dev/null || true)"
if ! grep -q userns <<< "$SECURITY_OPTIONS"; then
  result R1 FAIL "second daemon is running without userns-remap"
  exit 1
fi
build_image
PEER_REF="$py_ref"
if [[ -z "$PEER_REF" && -n "$real_tar" && "$REAL_LOAD" != failed ]]; then
  _status_ref="${PIN[status]}"
  if rd image inspect "$_status_ref" >/dev/null 2>&1; then PEER_REF="$_status_ref"; fi
fi
FSCRYPT_OK="$(python3 -IB "$FS_HELPER" supported "$DATA" 2>/dev/null || echo no)"
make_persona_tree "$PA" "$UA"
make_persona_tree "$PB" "$UB"
write_override
set +e
if bring_up_networks && start_persona; then
  check_r2
  check_r3
  check_r4
  check_r5
  check_r6
  check_r7
  check_r8
  check_r9
  check_r10
  check_r11
  # Optional real images under remap (#545); see docs/haven/rehearsal-userns.md.
  for svc in "${REAL_SERVICES[@]}"; do
    [[ -n "$real_tar" ]] || break
    ok=1 detail='' state='' healthy=0 name="haven-rehearsal-real-$svc" d="$DATA/real/$svc"
    R_ENV=() R_SECOPT=() R_EXTRA=()
    case "$svc" in
      caddy)
        R_COMPOSE=proxy R_MOUNT=/data R_MEM=128m
        R_HEALTH='wget -qO- http://127.0.0.1:80/status/healthz >/dev/null 2>&1 || exit 1'
        R_ENV=(-e DO_NOT_TRACK=true)
        R_SECOPT=(--security-opt no-new-privileges:true)
        # A minimal rehearsal Caddyfile: the real one needs the production upstreams.
        mkdir -p "$RUN/real"
        printf '{\n\tauto_https off\n}\n:80 {\n\trespond /status/healthz 200\n}\n' > "$RUN/real/Caddyfile"
        chmod 0644 "$RUN/real/Caddyfile"
        R_EXTRA=(-v "$RUN/real/Caddyfile:/etc/caddy/Caddyfile:ro") ;;
      ollama)
        R_COMPOSE=ollama R_MOUNT=/root/.ollama R_MEM=8g
        R_HEALTH='ollama list >/dev/null 2>&1 || exit 1'
        R_ENV=(-e OLLAMA_HOST=0.0.0.0:11434 -e DO_NOT_TRACK=true) ;;
      open-webui)
        R_COMPOSE=open-webui R_MOUNT=/app/backend/data R_MEM=3g
        R_HEALTH='curl -fsS http://localhost:8080/health >/dev/null 2>&1 || wget -qO- http://localhost:8080/health >/dev/null 2>&1 || python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen(\"http://localhost:8080/health\",timeout=5).status==200 else 1)" || exit 1'
        # HF_HUB_OFFLINE: the container has no network, so it must not wait on model downloads.
        R_ENV=(-e SCARF_NO_ANALYTICS=true -e DO_NOT_TRACK=true -e ANONYMIZED_TELEMETRY=false -e OTEL_SDK_DISABLED=true
               -e HF_HUB_OFFLINE=1 -e ENABLE_OLLAMA_API=false) ;;
    esac
    ref="${PIN[$R_COMPOSE]}"
    if [[ "${REAL_LOAD:-}" == failed ]]; then result "IMG-$svc" FAIL "the image tar could not be loaded into the rehearsal daemon"; continue; fi
    if ! rd image inspect "$ref" >/dev/null 2>&1; then result "IMG-$svc" SKIP "image not in the supplied tar"; continue; fi
    mkdir -p "$d" "$d.rootowned"
    chmod 0700 "$d"; chmod 0755 "$d.rootowned"
    # The harness' stand-in for the re-ownership of root-written directories (#543).
    chown "$REMAP_BASE:$REMAP_BASE" "$d"
    chown 0:0 "$d.rootowned"
    # Control: container root in a root-owned directory must be refused. Docker's own
    # errors (125 and up) are not a refusal.
    rc=0
    timeout 90 "${RDC[@]}" run --rm --pull never --network none --entrypoint sh \
      --label "dev.haven.rehearsal.probe=real-control-$svc" -v "$d.rootowned:/mnt" "$ref" -c 'touch /mnt/.rehearsal-write' \
      >/dev/null 2>> "$RUN/dockerd.log" || rc=$?
    if (( rc > 0 && rc < 125 )); then add "control: container root is refused in a root-owned directory"
    else ok=0; add "control: a root-owned directory was WRITABLE"; fi
    rm -rf -- "$d.rootowned"
    if ! rd run -d --pull never --network none --name "$name" --memory "$R_MEM" \
        --label "dev.haven.rehearsal.real=$svc" "${R_SECOPT[@]}" "${R_ENV[@]}" "${R_EXTRA[@]}" \
        -v "$d:$R_MOUNT" "$ref" >/dev/null 2>> "$RUN/dockerd.log"; then
      ok=0; add "did not start"
      finish "IMG-$svc"
      continue
    fi
    deadline=$((SECONDS + real_timeout))
    while (( SECONDS < deadline )); do
      state="$(rd inspect -f '{{.State.Status}}' "$name" 2>/dev/null || true)"
      [[ "$state" == running ]] || break
      if rd exec "$name" sh -c "$R_HEALTH" >/dev/null 2>&1; then healthy=1; break; fi
      sleep 2
    done
    if [[ "$state" != running ]]; then
      code="$(rd inspect -f '{{.State.ExitCode}}' "$name" 2>/dev/null || echo '?')"
      ok=0; add "exited before becoming healthy (code $code)"
      rd logs --tail 20 "$name" >> "$RUN/dockerd.log" 2>&1 || true
    elif (( healthy )); then
      add "started and healthy by its own healthcheck"
      pid="$(rd inspect -f '{{.State.Pid}}' "$name" 2>/dev/null || true)"
      want "container root is host uid $REMAP_BASE" "container root is NOT the mapped host uid" \
        eq "$(host_uid_of "$pid")" "$REMAP_BASE"
      n="$(find "$d" -mindepth 1 2>/dev/null | wc -l | tr -d ' ')"
      add "the service itself created $n entries"
      if rd exec "$name" sh -c "touch '$R_MOUNT/.rehearsal-write'" >/dev/null 2>&1 &&
         [[ "$(stat -c %u:%g "$d/.rehearsal-write" 2>/dev/null)" == "$REMAP_BASE:$REMAP_BASE" ]]; then
        add "wrote its data directory as host uid $REMAP_BASE"
      else ok=0; add "could not write its data directory as the mapped uid"; fi
      rm -f -- "$d/.rehearsal-write"
    else
      ok=0; add "not healthy within ${real_timeout}s"
      rd logs --tail 20 "$name" >> "$RUN/dockerd.log" 2>&1 || true
    fi
    rd rm -f "$name" >/dev/null 2>&1 || true
    finish "IMG-$svc"
  done
  check_r12_locked
else
  result R3 FAIL "persona network or stack did not come up"
fi
set -e
if diff_cat="$(snap_compare end)"; then
  [[ "${RES[R1]:-}" == FAIL ]] ||
    result R1 PASS "own namespace, remap on; production iptables v4/v6, host links, containers and networks identical before, after start, at the end and after teardown"
else
  result R1 FAIL "production changed during the run ($diff_cat)"
fi
trap - EXIT INT TERM
STARTED=''
conclude
exit "$EXIT_CODE"
