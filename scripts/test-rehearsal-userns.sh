#!/usr/bin/env bash
# Offline tests for scripts/rehearsal-userns.sh (ADR-0013 option B, stage 1, #535).
#
# NO Docker, NO real iptables, NO network namespaces and NO account changes: ip,
# iptables-save, docker, dockerd, unshare, mount, useradd, usermod, userdel, getent, setpriv
# (unless really root) and a busybox are stubs on PATH, and every host path is
# relocated under a scratch root with the test-only flag. The stubs record each
# call, so the tests can PROVE the safety rules:
#   * the harness refuses to run unless root and explicitly confirmed;
#   * the production socket is only ever asked for `ps -a` and `network ls`;
#   * every other docker call, and every firewall call, goes to the rehearsal
#     daemon or inside the rehearsal network namespace, never the host's;
#   * a second dockerd that shares the host network namespace, or that changes
#     the production chains, stops the run (R1 FAIL) with nothing else run;
#   * a negative probe that unexpectedly succeeds fails its check;
#   * teardown leaves nothing, also after a crashed earlier run, and a rerun is
#     idempotent;
#   * results are sanitized.
# Root-owned file behavior (chown, tar, find) needs root: the test re-runs itself
# under fakeroot when it is not root (CI uses sudo). Kernel behavior (userns-remap,
# netns, fscrypt, cgroups, iptables) is NOT covered here: that is the owner's run
# on Jarvis (docs/haven/rehearsal-userns.md).
set -Eeuo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
harness="$script_dir/rehearsal-userns.sh"
repo_dir="$(cd -- "$script_dir/.." && pwd)"
failures=0
check() { # DESCRIPTION COMMAND...: passes when the command succeeds
  local description="$1"
  shift
  if "$@"; then printf 'PASS: %s\n' "$description"; else printf 'FAIL: %s\n' "$description"; failures=$((failures + 1)); fi
}
RC=0
rc_is() { [[ "$RC" == "$1" ]]; }
rc_is_one() { [[ "$RC" == 1 ]]; }
out_root_message() { grep -q 'root is required' "$W/out"; }
out_confirm_message() { grep -q 'i-am-the-owner' "$W/out"; }
result_is_r1_fail() { [[ "$(result_of R1)" == FAIL ]]; }
out_has_production_changed() { grep -q 'production changed' "$W/out"; }
out_docker_host() { grep -q DOCKER_HOST "$W/out"; }
out_base_name() { grep -q haven-rehearsal "$W/out"; }
rc_not() { [[ "$RC" != "$1" ]]; }
out_has() { grep -q -e "$1" "$W/out"; }
out_lacks() { ! grep -q -e "$1" "$W/out"; }
err_has() { grep -q -e "$1" "$W/err"; }
err_lacks() { ! grep -q -e "$1" "$W/err"; }
calls_has() { grep -q -e "$1" "$STUB/calls"; }
calls_lacks() { ! grep -q -e "$1" "$STUB/calls"; }
result_is() { [[ "$(result_of "$1")" == "$2" ]]; }
file_exists() { [[ -e "$1" ]]; }
file_absent() { [[ ! -e "$1" ]]; }
mode_is() { [[ "$(stat -c %a "$1")" == "$2" ]]; }
both() { "$1" && "$2"; }

# ---- gate tests: first as a genuinely non-root user, then as (faked) root -------------
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
chmod 0755 "$scratch"
W="$scratch/gate"
mkdir -p "$W"
if [[ -z "${FAKEROOTKEY:-}" ]]; then
  RC=0
  if (( EUID == 0 )); then
    # The unprivileged account may not be able to read the checkout; the root
    # check happens before anything else is read, so a copy of the script is enough.
    mkdir -p "$scratch/copy"
    install -m 0755 "$harness" "$scratch/copy/rehearsal-userns.sh"
    chmod 0755 "$scratch/copy" "$W"
    setpriv --reuid=65534 --regid=65534 --clear-groups -- bash "$scratch/copy/rehearsal-userns.sh" run --i-am-the-owner > "$W/out" 2>&1 || RC=$?
  else
    bash "$harness" run --i-am-the-owner > "$W/out" 2>&1 || RC=$?
  fi
  check "refuses to run as a non-root user" both rc_is_one out_root_message
  if ! out_root_message; then printf '  (exit %s) %s\n' "$RC" "$(head -c 300 "$W/out")"; fi
  if (( EUID != 0 )); then
    command -v fakeroot >/dev/null || { echo "SKIP: fakeroot (or root) is needed for the fixtures"; exit "$(( failures ? 1 : 0 ))"; }
    rc=0
    FAKEROOT_FAILURES_SO_FAR="$failures" fakeroot -- bash "${BASH_SOURCE[0]}" || rc=$?
    exit "$rc"
  fi
else
  failures="${FAKEROOT_FAILURES_SO_FAR:-0}"
fi
RC=0; bash "$harness" run > "$W/out" 2>&1 || RC=$?
check "refuses to run without --i-am-the-owner" both rc_is_one out_confirm_message
RC=0; bash "$harness" frobnicate --i-am-the-owner > "$W/out" 2>&1 || RC=$?
check "rejects an unknown mode" rc_is 2
RC=0; DOCKER_HOST=unix:///x bash "$harness" run --i-am-the-owner > "$W/out" 2>&1 || RC=$?
check "refuses with DOCKER_HOST set" both rc_is_one out_docker_host
RC=0; bash "$harness" run --i-am-the-owner --base /var/lib/other > "$W/out" 2>&1 || RC=$?
check "refuses a base directory that is not clearly a rehearsal directory" both rc_is_one out_base_name
RC=0; bash "$harness" run --i-am-the-owner --base /var/lib/../haven-rehearsal > "$W/out" 2>&1 || RC=$?
check "refuses a base directory containing .." rc_is_one

# ---- the scratch world ------------------------------------------------------------
new_world() { # NAME: a fresh scratch root with stubs
  W="$scratch/$1"
  rm -rf -- "$W"
  mkdir -p "$W/root/etc" "$W/root/proc/1/ns" "$W/root/proc/sys/user" "$W/root/var/run" "$W/root/run" \
    "$W/root/run/containerd" "$W/root/sys/fs/cgroup" "$W/bin" "$W/stub"
  : > "$W/stub/calls"
  printf 'root:x:0:0:root:/root:/bin/sh\nnobody:x:65534:65534::/:/sbin/nologin\n' > "$W/root/etc/passwd"
  printf 'root:x:0:\nnogroup:x:65534:\n' > "$W/root/etc/group"
  printf 'someone:100000:65536\n' > "$W/root/etc/subuid"
  printf 'someone:100000:65536\n' > "$W/root/etc/subgid"
  echo 1000 > "$W/root/proc/sys/user/max_user_namespaces"
  ln -s 'net:[4026531840]' "$W/root/proc/1/ns/net"
  python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1])' "$W/root/var/run/docker.sock"
  printf 'busybox stub\n' > "$W/busybox"
  chmod 0755 "$W/busybox"
  : > "$W/stub/netns"
  # --- stubs --------------------------------------------------------------------
  cat > "$W/bin/ip" <<'STUB'
#!/usr/bin/env bash
echo "ip $*" >> "$STUB/calls"
case "$1 $2" in
  "netns add") echo "$3" >> "$STUB/netns"; exit 0 ;;
  "netns del") sed -i "/^$3\$/d" "$STUB/netns"; exit 0 ;;
  "netns list") cat "$STUB/netns"; exit 0 ;;
  "netns exec")
    shift 2; ns="$1"; shift
    echo "NSEXEC $ns $*" >> "$STUB/calls"
    IN_NETNS=1 exec "$@" ;;
  "-o link") echo "1: lo: <LOOPBACK>"; echo "2: eth0: <UP>"; exit 0 ;;
  "-o -4") exit 0 ;;
esac
case "$1" in
  route) if [[ "$2" == replace ]]; then echo "${@: -1}" > "$STUB/route-src"; fi ;;
esac
exit 0
STUB
  cat > "$W/bin/iptables-save" <<'STUB'
#!/usr/bin/env bash
echo "iptables-save $*" >> "$STUB/calls"
echo "# generated"
echo "*filter"
echo ":INPUT ACCEPT [10:200]"
echo ":DOCKER-USER - [0:0]"
echo "-A DOCKER-USER -j RETURN"
if [[ -n "${IN_NETNS:-}" ]]; then
  bridge="hp$(printf 'haven-persona-rehearsal-a' | sha256sum | cut -c1-12)"
  echo ":DOCKER - [0:0]"
  echo ":$bridge-out - [0:0]"
  echo "-A FORWARD -i $bridge ! -o $bridge -m comment --comment haven-persona -j $bridge-out"
fi
[[ ! -e "$STUB/leak" ]] || echo "-A DOCKER-USER -m comment --comment leaked -j DROP"
echo "COMMIT"
STUB
  printf '#!/usr/bin/env bash\necho "*filter"\necho "COMMIT"\n' > "$W/bin/ip6tables-save"
  cat > "$W/bin/iptables" <<'STUB'
#!/usr/bin/env bash
echo "HOST-IPTABLES $*" >> "$STUB/host-iptables.log"
exit 0
STUB
  cat > "$W/bin/unshare" <<'STUB'
#!/usr/bin/env bash
echo "unshare $*" | head -n 1 >> "$STUB/calls"
while (( $# )); do [[ "$1" != -- ]] || { shift; break; }; shift; done
exec "$@"
STUB
  cat > "$W/bin/mount" <<'STUB'
#!/usr/bin/env bash
echo "mount netns=${IN_NETNS:-0} $*" >> "$STUB/calls"
STUB
  cat > "$W/bin/dockerd" <<'STUB'
#!/usr/bin/env bash
echo "DOCKERD netns=${IN_NETNS:-0}" >> "$STUB/calls"
if [[ -e "$STUB/dockerd-fails" ]]; then
  echo "failed to start daemon: synthetic reason at 192.0.2.7 and 2001:db8::7 on $(uname -n)" >&2
  exit 1
fi
# Stub second daemon: records itself like a process, makes its socket and pidfile.
echo "dockerd $*" >> "$STUB/calls"
cfg="$2"
sock="$(sed -n 's/.*"hosts": \["unix:\/\/\(.*\)"\].*/\1/p' "$cfg")"
pidfile="$(sed -n 's/.*"pidfile": "\(.*\)".*/\1/p' "$cfg")"
mkdir -p "$ROOT/proc/$$/ns"
printf 'dockerd --config-file %s\0' "$cfg" > "$ROOT/proc/$$/cmdline"
if [[ -e "$STUB/shared-netns" ]]; then ln -sf 'net:[4026531840]' "$ROOT/proc/$$/ns/net"
else ln -sf 'net:[4026539999]' "$ROOT/proc/$$/ns/net"; fi
echo $$ > "$pidfile"
python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1])' "$sock"
[[ ! -e "$STUB/leak-on-start" ]] || touch "$STUB/leak"
trap 'rm -rf "$ROOT/proc/$$" "$sock" "$pidfile"; exit 0' TERM
while :; do /bin/sleep 0.05; done
STUB
  cat > "$W/bin/docker" <<'STUB'
#!/usr/bin/env bash
host=''
if [[ "$1" == --host ]]; then host="${2#unix://}"; shift 2; fi
echo "docker host=$host $*" >> "$STUB/calls"
if [[ "$host" == "$ROOT/var/run/docker.sock" ]]; then
  case "$1 $2" in
    "ps -a") echo "abc production-one"; echo "def production-two"; exit 0 ;;
    "network ls") echo "n1 bridge bridge"; echo "n2 haven bridge"; exit 0 ;;
  esac
  echo "PRODUCTION TOUCHED: $*" >> "$STUB/violations"
  exit 99
fi
sub="$1"
if [[ "$sub" == compose ]]; then
  for a in "$@"; do [[ "$a" != up ]] || { [[ ! -e "$STUB/locked" ]] || exit 1; exit 0; }; done
  exit 0
fi
case "$sub" in
  version) echo 29.0.0-stub ;;
  info) if [[ "$*" == *SecurityOptions* ]]; then
          if [[ -e "$STUB/no-userns" ]]; then echo '["name=seccomp"]'; else echo '["name=seccomp","name=userns"]'; fi
        else echo overlay2; fi ;;
  import) cat >/dev/null; echo sha256:abc ;;
  network) case "$2" in
             create) : ;;
             inspect) echo 10.238.130.1 ;;
             ls) echo haven-persona-rehearsal-a ;;
           esac ;;
  inspect) if [[ "$*" == *State.Pid* ]]; then
             pid=4242; mkdir -p "$ROOT/proc/$pid"
             off=998; [[ "$*" != *haven-rehearsal-real-* ]] || off=0   # real images run as container root
             [[ ! -e "$STUB/real-host-root" ]] || off=-"$(( $(awk -F: '$1=="haven-rehearsal"{print $2}' "$ROOT/etc/subuid") ))"
             chown "$(( $(awk -F: '$1=="haven-rehearsal"{print $2}' "$ROOT/etc/subuid") + off ))" "$ROOT/proc/$pid"
             echo $pid
           elif [[ "$*" == *State.Status* ]]; then
             if [[ -e "$STUB/real-exited" ]]; then echo exited; else echo running; fi
           elif [[ "$*" == *State.ExitCode* ]]; then echo 3
           elif [[ "$*" == *IPAddress* ]]; then cat "$STUB/persona_ip_a"
           elif [[ "$*" == *image* ]]; then :; fi ;;
  image) [[ "$2" != inspect ]] || { [[ ! -e "$STUB/missing-images" ]] || ! grep -qxF "$3" "$STUB/missing-images"; }
         exit $? ;;
  logs) echo "synthetic container log at 192.0.2.9" ;;
  ps) exit 0 ;;
  exec)
    case "$2" in
      haven-rehearsal-real-*)
        svc="${2#haven-rehearsal-real-}"
        if [[ "$*" == *.rehearsal-write* ]]; then
          [[ ! -e "$STUB/write-denied-$svc" ]] || exit 1
          f="$ROOT/var/lib/haven-rehearsal/data/real/$svc/.rehearsal-write"
          : > "$f"
          if [[ -e "$STUB/write-owner-root" ]]; then chown 0:0 "$f"
          else b="$(awk -F: '$1=="haven-rehearsal"{print $2}' "$ROOT/etc/subuid")"; chown "$b:$b" "$f"; fi
          exit 0
        fi
        [[ ! -e "$STUB/unhealthy-$svc" ]] || exit 1
        exit 0 ;;
    esac
    [[ "$*" != */outside* ]] || exit 1 ;;
  run)
    id=''
    for a in "$@"; do
      [[ "$a" != dev.haven.rehearsal.probe=* ]] || id="${a#*=}"
      [[ "$a" != *:/run/s ]] || peer_dir="${a%:/run/s}"
    done
    if [[ -n "${peer_dir:-}" ]]; then   # the R11 peer: connect to the root listener, as the mapped uid when really root
      b="$(awk -F: '$1=="haven-rehearsal"{print $2}' "$ROOT/etc/subuid")"
      echo "PEER-IMAGE $*" >> "$STUB/calls"
      python3 -c 'import os,socket,sys
uid=int(sys.argv[2])
if os.geteuid()==0 and "FAKEROOTKEY" not in os.environ and not os.path.exists(sys.argv[3]):
    os.setgid(uid); os.setuid(uid)
s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]+"/peer.sock"); s.send(b"x")' "$peer_dir" "$((b + 998))" "$STUB/peer-unmapped" || true
      exit 0
    fi
    if [[ -n "$id" ]]; then
      rc=0; [[ ! -e "$STUB/rc-$id" ]] || rc="$(<"$STUB/rc-$id")"
      exit "$rc"
    fi
    echo cid123 ;;
  *) : ;;
esac
exit 0
STUB
  cat > "$W/bin/getent" <<'STUB'
#!/usr/bin/env bash
case "$1" in
  passwd) [[ -z "${2:-}" ]] && exit 0; grep "^$2:" "$STUB/accounts" 2>/dev/null; exit $? ;;
  group) exit 2 ;;
esac
exit 2
STUB
  cat > "$W/bin/useradd" <<'STUB'
#!/usr/bin/env bash
echo "useradd $*" >> "$STUB/calls"
comment=''; name="${*: -1}"
while (( $# )); do [[ "$1" != --comment ]] || comment="$2"; shift; done
echo "$name:x:990:990:$comment:/nonexistent:/usr/sbin/nologin" >> "$STUB/accounts"
STUB
  cat > "$W/bin/usermod" <<'STUB'
#!/usr/bin/env bash
echo "usermod $*" >> "$STUB/calls"
name="${*: -1}"
while (( $# )); do
  case "$1" in
    --add-subuids) echo "$name:${2%-*}:65536" >> "$ROOT/etc/subuid" ;;
    --add-subgids) echo "$name:${2%-*}:65536" >> "$ROOT/etc/subgid" ;;
    --del-subuids) sed -i "/^$name:/d" "$ROOT/etc/subuid" ;;
    --del-subgids) sed -i "/^$name:/d" "$ROOT/etc/subgid" ;;
  esac
  shift
done
exit 0
STUB
  cat > "$W/bin/userdel" <<'STUB'
#!/usr/bin/env bash
echo "userdel $*" >> "$STUB/calls"
sed -i "/^${1}:/d" "$STUB/accounts"
STUB
  cat > "$W/bin/setpriv" <<'STUB'
#!/usr/bin/env bash
# Stub of the capture account: only an invocation granting CAP_DAC_READ_SEARCH can read.
args="$*"
shift_until=0
while (( $# )); do [[ "$1" != -- ]] || { shift; break; }; shift; done
[[ "$args" == *ambient-caps* ]] || exit 1
exec "$@"
STUB
  cat > "$W/busybox" <<'STUB'
#!/usr/bin/env bash
# Stub busybox. wget answers like the R4 responder: the observed source address.
case "$1" in
  wget)
    url="${*: -1}"
    if [[ "$url" == *cgi-bin/ip ]]; then
      if [[ -e "$STUB/masquerade" ]]; then echo 10.238.0.1; else
        src="$(cat "$STUB/route-src")"
        case "$(cat "$STUB/ip-form" 2>/dev/null)" in
          mapped) echo "[::ffff:$src]" ;;
          plain6) echo "::ffff:$src" ;;
          garbage) echo "not-an-address" ;;
          *) echo "$src" ;;
        esac
      fi
    fi
    exit 0 ;;
  httpd) exit 0 ;;
esac
exit 0
STUB
  # fscrypt and firewall helpers (python, because the harness runs them with python3)
  cat > "$W/fw.py" <<'STUB'
import os, sys
stub = os.environ["STUB"]
open(os.path.join(stub, "calls"), "a").write("FWHELPER " + " ".join(sys.argv[1:]) + "\n")
if sys.argv[2] == "--remove":
    print("removed: network, firewall rules"); sys.exit(0)
uid = sys.argv[4]
ip = "10.239.64.67" if uid == "998" else "10.239.64.55"
if uid == "998":
    open(os.path.join(stub, "persona_ip_a"), "w").write(ip)
print(ip, "8000")
STUB
  cat > "$W/fs.py" <<'STUB'
import os, sys
stub = os.environ["STUB"]
command = sys.argv[1]
if command == "supported":
    print("no" if os.path.exists(os.path.join(stub, "no-fscrypt")) else "yes")
elif command == "create":
    open(sys.argv[3], "w").write("key"); os.chmod(sys.argv[3], 0o600); print("encrypted")
elif command == "status":
    locked = os.path.exists(os.path.join(stub, "locked"))
    print("locked" if locked else "encrypted"); sys.exit(3 if locked else 0)
elif command == "lock":
    open(os.path.join(stub, "locked"), "w").close(); print("locked")
elif command == "unlock":
    os.path.exists(os.path.join(stub, "locked")) and os.remove(os.path.join(stub, "locked")); print("encrypted")
elif command == "drop":
    pass
STUB
  chmod 0755 "$W/bin/"*
  export ROOT="$W/root" STUB="$W/stub"
  REAL=(--real-images-tar "$W/real.tar" --real-image-timeout 2)
  real_run_lacks() { # ERE: no real-image `docker run -d` line may match it
    local line
    while IFS= read -r line; do
      [[ "$line" == *' run -d '*haven-rehearsal-real-* ]] || continue
      if grep -q -E -e "$1" <<< "${line#* run -d }"; then return 1; fi
    done < "$STUB/calls"
    return 0
  }
  # A sleep stub keeps the offline run fast; real sleep is /bin/sleep.
  printf '#!/bin/sh\nexec /bin/sleep 0.02\n' > "$W/bin/sleep"
  chmod 0755 "$W/bin/sleep"
}

run_mode() { # MODE: teardown etc. with the same fixtures
  RC=0
  PATH="$W/bin:$PATH" HAVEN_REHEARSAL_TEST=1 HAVEN_REHEARSAL_ROOT="$W/root" \
    HAVEN_REHEARSAL_FW_HELPER="$W/fw.py" HAVEN_REHEARSAL_FS_HELPER="$W/fs.py" \
    bash "$harness" "$1" --i-am-the-owner --base "$W/root/var/lib/haven-rehearsal" > "$W/out" 2> "$W/err" || RC=$?
}
run_harness() { # extra args...; output in $W/out, status in $RC
  RC=0
  PATH="$W/bin:$PATH" HAVEN_REHEARSAL_TEST=1 HAVEN_REHEARSAL_ROOT="$W/root" HAVEN_REHEARSAL_BB_STUB=1 \
    HAVEN_REHEARSAL_FW_HELPER="$W/fw.py" HAVEN_REHEARSAL_FS_HELPER="$W/fs.py" \
    bash "$harness" run --i-am-the-owner --busybox "$W/busybox" --base "$W/root/var/lib/haven-rehearsal" "$@" > "$W/out" 2> "$W/err" || RC=$?
}
negatives() { # make every must-fail probe fail, as the real kernel would
  local id
  for id in r3-p2p r3-gw r5-read-b r6-ro r11-old; do echo 1 > "$STUB/rc-$id"; done
  echo 125 > "$STUB/rc-r6-missing"
  for id in caddy ollama open-webui; do echo 1 > "$STUB/rc-real-control-$id"; done
}
result_of() { awk -F'|' -v id="$1" '$2 ~ "^ "id" $" {gsub(/ /,"",$3); print $3}' "$W/out"; }
nothing_left() {
  [[ ! -e "$ROOT/run/haven-rehearsal" && ! -e "$ROOT/var/lib/haven-rehearsal" && ! -s "$STUB/netns" &&
     ! -s "$STUB/accounts" && ! -e "$ROOT/run/haven-rehearsal-snap" ]] &&
    ! grep -q '^haven-rehearsal:' "$ROOT/etc/subuid" "$ROOT/etc/subgid" 2>/dev/null
}
no_violations() { [[ ! -e "$STUB/violations" ]]; }
prod_only_listed() { ! grep "host=$ROOT/var/run/docker.sock" "$STUB/calls" | grep -v -e ' ps -a ' -e ' network ls '; }
every_docker_call_has_host() { ! grep -q '^docker host= ' "$STUB/calls"; }
firewall_helper_in_namespace() { grep -q '^NSEXEC haven-rehearsal python3 .*fw.py' "$STUB/calls"; }
firewall_helper_never_prod() { ! grep -q "^FWHELPER $ROOT/var/run/docker.sock" "$STUB/calls"; }
no_production_secrets() { ! grep -q -e provision-persona -e /etc/haven -e persona-identities "$STUB/calls"; }
ascii_only() { ! grep -q -P '[^\x20-\x7e]' "$W/out"; }
no_host_details() { ! grep -q -e /home/ -e "$repo_dir" "$W/out"; }
remap_range_clear() { local base; base="$(grep -o 'add-subuids [0-9]*' "$STUB/calls" | head -1 | awk '{print $2}')"; (( base >= 165536 && base % 65536 == 0 )); }
three_ok() { rc_is 3; }
twelve_rows() { (( $(grep -c '^| R[0-9]* |' "$W/out") == 12 )); }
dockerd_in_ns() { grep -q '^DOCKERD netns=1$' "$STUB/calls" && ! grep -q '^DOCKERD netns=0$' "$STUB/calls"; }
cgroup_restored() {
  grep -q -F "mount netns=0 --rbind $ROOT/sys/fs/cgroup $ROOT/run/haven-rehearsal/cgroup" "$STUB/calls" &&
    grep -q -F "mount netns=1 --rbind $ROOT/run/haven-rehearsal/cgroup $ROOT/sys/fs/cgroup" "$STUB/calls"
}
containerd_hidden() { grep -q -F "mount netns=1 -t tmpfs -o mode=0711 tmpfs $ROOT/run/containerd" "$STUB/calls"; }
mounts_are_private() { grep -q -e '^unshare --mount --propagation private -- ' "$STUB/calls"; }

# ---- scenario 1: a clean run ------------------------------------------------------------
new_world happy
negatives
run_harness --report "$W/report.md"
check "a clean run exits 3: no failure, but R7 and R11 were skipped, which is not a pass" rc_is 3
for id in R1 R2 R3 R4 R5 R6 R8 R9 R10 R12; do
  check "$id passes" result_is "$id" PASS
done
check "R7 is skipped, not passed (no cgroup v2 in the fixture)" result_is R7 SKIP
check "R11 is skipped while no SO_PEERCRED image is supplied" result_is R11 SKIP
check "the overall verdict is INCOMPLETE, not PASS" out_has 'Overall: INCOMPLETE'
check "all twelve result rows are printed" twelve_rows
check "the report file is written 0600" mode_is "$W/report.md" 600
check "dockerd ran inside the rehearsal network namespace" dockerd_in_ns
check "the host's cgroup tree is bound back inside the namespace" cgroup_restored
check "no new cgroup2 mount is made (it would reset host-wide options)" calls_lacks 'mount .*-t cgroup'
check "production's containerd is hidden from the second dockerd" containerd_hidden
check "those mounts are made in a private mount namespace" mounts_are_private
check "a passing report carries no daemon log" out_lacks 'daemon and probe log'
check "the remap range starts clear of every existing range" remap_range_clear
check "nothing of the rehearsal remains" nothing_left
check "the production daemon was only asked for read-only listings" no_violations
check "the production socket saw only ps -a and network ls" prod_only_listed
check "every docker call names its daemon explicitly" every_docker_call_has_host
check "no iptables command ran in the host namespace" file_absent "$STUB/host-iptables.log"
check "the persona firewall helper ran inside the namespace" firewall_helper_in_namespace
check "the persona firewall helper never received the production socket" firewall_helper_never_prod
check "no production key store, ledger or provisioning path was used" no_production_secrets
check "the report is printable ASCII" ascii_only
check "the report names no home path or repository path" no_host_details

check "the default run has no real-image rows" out_lacks "^| IMG-"
check "the default run loads no tar and starts no real image" calls_lacks 'docker host=.* load -i'
check "the default run does not mention real images in the report" out_lacks 'Real images'

# ---- scenario 1b: the opt-in real-image check ---------------------------------------------
new_world real
negatives
: > "$W/real.tar"
run_harness "${REAL[@]}"
if (( EUID == 0 )) && [[ -z "${FAKEROOTKEY:-}" ]]; then
  check "a real-image run with every image PASSing and R7 skipped exits 3" rc_is 3
else
  check "under fakeroot the unmapped R11 peer fails, so the run exits 1 (real root: 3)" rc_is_one
fi
for id in IMG-caddy IMG-ollama IMG-open-webui; do check "$id passes" result_is "$id" PASS; done
check "the three real-image rows are printed next to the twelve" out_has "^| IMG-open-webui |"
check "the tar is loaded into the rehearsal daemon" calls_has "docker host=$ROOT/run/haven-rehearsal/docker.sock load -i $W/real.tar"
check "no tar is ever loaded into the production daemon" prod_only_listed
check "real images run without a network" calls_has 'run -d --pull never --network none --name haven-rehearsal-real-ollama'
check "real images publish no port" real_run_lacks '(^| )(-p|--publish|--network host)( |$)'
check "real images get no privileged flag, socket or host mount outside their data dir" real_run_lacks '(--privileged|docker\.sock|--pid|--cap-add|--userns|--device)'
check "R11 uses the status image from the tar for the peer check" calls_has 'PEER-IMAGE .* haven-status:3.12.16-zlib1 python3'
check "the report says the data directories are harness-owned" out_has 'base:base by the harness'
check "the real-image rows say the control was refused" out_has 'control: container root is refused in a root-owned directory'
check "real-image evidence names the mapped host uid" out_has 'wrote its data directory as host uid'
check "nothing of the run remains (data, containers, daemon)" nothing_left
check "nothing ran against the production daemon" no_violations
check "no host iptables call" file_absent "$STUB/host-iptables.log"
check "the images come from the compose pins" calls_has 'image inspect caddy:2.11.9-alpine'
check "pins are used without their digest" calls_lacks 'image inspect .*@sha256'
check "the report is printable ASCII" ascii_only
if (( EUID == 0 )) && [[ -z "${FAKEROOTKEY:-}" ]]; then
  check "with a real mapped peer uid R11 passes" result_is R11 PASS
else
  printf 'SKIP: R11 PASS with a mapped peer needs real root (setuid); not run under fakeroot\n'
fi
# Each negative must change the verdict.
new_world real-unmapped
negatives
: > "$W/real.tar"
touch "$STUB/peer-unmapped"
run_harness "${REAL[@]}"
check "an unmapped peer uid fails R11 quickly" result_is R11 FAIL
new_world real-control
negatives
: > "$W/real.tar"
echo 0 > "$STUB/rc-real-control-ollama"
run_harness "${REAL[@]}"
check "a root-owned directory that is writable fails the control" result_is IMG-ollama FAIL
check "that does not fail the other images" result_is IMG-caddy PASS
check "and the run exits 1" rc_is_one
new_world real-docker-error
negatives
: > "$W/real.tar"
echo 125 > "$STUB/rc-real-control-caddy"
run_harness "${REAL[@]}"
check "a Docker error (125) is not mistaken for a refused control write" result_is IMG-caddy FAIL
new_world real-exit
negatives
: > "$W/real.tar"
touch "$STUB/real-exited"
run_harness "${REAL[@]}" --report "$W/report.md"
check "an image that exits fails its row" result_is IMG-caddy FAIL
check "and says it exited" out_has 'exited before becoming healthy'
check "the FAIL report carries the container log, masked" out_has 'synthetic container log at <ip>'
new_world real-unhealthy
negatives
: > "$W/real.tar"
touch "$STUB/unhealthy-open-webui"
run_harness "${REAL[@]}"
check "an image that never becomes healthy fails" result_is IMG-open-webui FAIL
check "within the timeout" out_has 'not healthy within 2s'
new_world real-write
negatives
: > "$W/real.tar"
touch "$STUB/write-denied-ollama"
run_harness "${REAL[@]}"
check "an image that cannot write its data directory fails" result_is IMG-ollama FAIL
new_world real-owner
negatives
: > "$W/real.tar"
touch "$STUB/write-owner-root"
run_harness "${REAL[@]}"
check "a write that lands as host root (remap not effective) fails" result_is IMG-caddy FAIL
new_world real-hostroot
negatives
: > "$W/real.tar"
touch "$STUB/real-host-root"
run_harness "${REAL[@]}"
check "a container root that is host root fails" result_is IMG-ollama FAIL
new_world real-missing
negatives
: > "$W/real.tar"
echo 'ollama/ollama:0.40.17' > "$STUB/missing-images"
run_harness "${REAL[@]}"
check "an image missing from the tar is SKIP, never PASS" result_is IMG-ollama SKIP
check "the verdict is then not PASS" out_lacks 'Overall: PASS'
new_world real-badtar
negatives
run_harness --real-images-tar "$W/does-not-exist.tar"
check "a missing tar stops before anything is created" rc_not 0
check "and creates nothing" nothing_left
check "and says why" err_has 'readable file'
new_world real-badtimeout
negatives
: > "$W/real.tar"
run_harness --real-images-tar "$W/real.tar" --real-image-timeout 0
check "a zero timeout is refused" rc_not 0
run_harness --real-images-tar "$W/real.tar" --real-image-timeout abc
check "a non-numeric timeout is refused" rc_not 0
check "refused before a daemon starts" calls_lacks 'DOCKERD'

# ---- idempotence: a second run, and a run after a crashed one ----------------------------
negatives
run_harness
check "a second run behaves identically (idempotent)" rc_is 3
check "the second run left nothing either" nothing_left
mkdir -p "$ROOT/run/haven-rehearsal" "$ROOT/var/lib/haven-rehearsal/data"
: > "$ROOT/var/lib/haven-rehearsal/.haven-rehearsal-owned"
echo haven-rehearsal >> "$STUB/netns"
negatives
run_harness
check "a run after a crashed one succeeds" rc_is 3
check "the leftovers were announced and removed first" err_has 'leftovers from an earlier run'
check "the crashed run's leftovers are gone" nothing_left

# ---- the teardown subcommand ---------------------------------------------------------------
mkdir -p "$ROOT/run/haven-rehearsal" "$ROOT/var/lib/haven-rehearsal/data"
: > "$ROOT/var/lib/haven-rehearsal/.haven-rehearsal-owned"
run_mode teardown
check "teardown alone succeeds" rc_is 0
check "teardown alone removes everything" nothing_left
mkdir -p "$ROOT/var/lib/haven-rehearsal/precious"
echo keep > "$ROOT/var/lib/haven-rehearsal/precious/file"
run_mode teardown
check "teardown refuses a directory that is not a marked rehearsal directory" rc_not 0
check "and leaves its content alone" file_exists "$ROOT/var/lib/haven-rehearsal/precious/file"
rm -rf -- "$ROOT/var/lib/haven-rehearsal"

# ---- scenario 2: production chains change when the second daemon starts ---------------------
new_world leak
negatives
touch "$STUB/leak-on-start"
run_harness
check "a production iptables change stops the run with exit 1" rc_is 1
check "R1 is FAIL and says production changed" both "result_is_r1_fail" "out_has_production_changed"
check "no later check ran" result_is R2 SKIP
check "everything was torn down anyway" nothing_left

# ---- scenario 3: the second daemon would share the host network namespace ---------------------
new_world shared
negatives
touch "$STUB/shared-netns"
run_harness
check "a shared network namespace stops the run" rc_is 1
check "R1 reports that isolation was not proved" out_has 'isolation not proved'
check "no check ran after the isolation failure" result_is R3 SKIP
check "everything was torn down" nothing_left

# ---- scenario 3b: the second daemon exits at startup ---------------------------------------------
new_world startfail
negatives
touch "$STUB/dockerd-fails"
run_harness --report "$W/report.md"
check "a dockerd that exits stops the run with R1 FAIL" both rc_is_one result_is_r1_fail
check "the exit is noticed at once, not after the readiness timeout" err_has 'dockerd exited during startup'
check "the report carries the daemon's own error" grep -q 'failed to start daemon: synthetic reason' "$W/report.md"
check "addresses in that log are masked" out_has 'at <ip> and <ip> on <host>'
check "the report is still printable ASCII" ascii_only
check "everything was torn down" nothing_left

# ---- scenario 4: remap not in effect ------------------------------------------------------------
new_world nouserns
negatives
touch "$STUB/no-userns"
run_harness
check "a daemon without userns-remap fails R1" result_is R1 FAIL
check "and the run exits 1" rc_is 1

# ---- scenario 5: negatives that unexpectedly succeed ---------------------------------------------
new_world p2p
negatives
echo 0 > "$STUB/rc-r3-p2p"
run_harness
check "persona-to-persona reachable makes R3 FAIL" result_is R3 FAIL
check "the report names the reachable path" out_has 'persona-to-persona REACHED'
check "and the run exits 1" rc_is 1
new_world gw
negatives
echo 0 > "$STUB/rc-r3-gw"
run_harness
check "host-gateway reachable makes R3 FAIL" result_is R3 FAIL
new_world docker-error
negatives
echo 125 > "$STUB/rc-r3-gw"
run_harness
check "a Docker error (125) is not mistaken for a blocked path" result_is R3 FAIL
new_world mapped
negatives
echo 0 > "$STUB/rc-r5-read-b"
run_harness
check "a readable other-persona child makes R5 FAIL" result_is R5 FAIL
new_world dnat
negatives
touch "$STUB/masquerade"
run_harness
check "a changed source address makes R4 FAIL" result_is R4 FAIL
new_world r4mapped
negatives
echo mapped > "$STUB/ip-form"
run_harness
check "a bracketed IPv4-mapped peer address still gives R4 PASS" result_is R4 PASS
new_world r4plain6
negatives
echo plain6 > "$STUB/ip-form"
run_harness
check "an unbracketed IPv4-mapped peer address gives R4 PASS" result_is R4 PASS
new_world r4garbage
negatives
echo garbage > "$STUB/ip-form"
run_harness
check "an unparseable peer address makes R4 FAIL" result_is R4 FAIL
check "and it does not crash" err_lacks Traceback
new_world oldsock
negatives
echo 0 > "$STUB/rc-r11-old"
run_harness
check "the old socket arrangement still working makes R11 FAIL" result_is R11 FAIL

# ---- scenario 6: no fscrypt on the filesystem -------------------------------------------------------
new_world nofs
negatives
touch "$STUB/no-fscrypt"
run_harness
check "without fscrypt R12 is SKIP, never a silent pass" result_is R12 SKIP

# ---- scenario 7: an account that is not ours ---------------------------------------------------------
new_world account
negatives
echo 'haven-rehearsal:x:5:5:someone else:/home/x:/bin/sh' > "$STUB/accounts"
run_harness
check "a foreign haven-rehearsal account stops the run" rc_not 0
check "and it was not deleted" calls_lacks 'userdel'

# ---- static properties of the harness -------------------------------------------------------------------
no_prod_paths() { grep -v '^ *#' "$harness" > "$scratch/code" || true; ! grep -q -e 'persona-identities' -e '/etc/haven/' -e 'persona-keys.py' "$scratch/code"; }
prod_socket_guarded() { [[ "$(grep -c 'PROD_SOCK' "$harness")" -le 6 ]] && grep -q 'refused production daemon command' "$harness"; }
# shellcheck disable=SC2016 # matches the harness's literal text
dockerd_only_in_ns() { # one launch, in the step that `ip netns exec` runs
  [[ "$(grep -c -e 'dockerd --config-file' "$harness")" == 1 ]] &&
    grep -q -F 'exec ip netns exec "$1" bash -c "$2"' "$harness"
}
# shellcheck disable=SC2016 # matches the harness's literal text
image_dirs_open() { grep -q -F 'chmod 0755 "$root" "$root/bin"' "$harness"; }
# shellcheck disable=SC2016 # matches the harness's literal text
one_network_per_probe() { ! grep -q -e '--user "$uid:$gid" --network' "$harness"; }
check "the harness never names the production key store or ledger" no_prod_paths
check "the production socket is only reachable through the read-only listing wrapper" prod_socket_guarded
check "dockerd is only ever started inside the namespace" dockerd_only_in_ns
check "the synthetic image's / and /bin are open to persona uids despite umask 077" image_dirs_open
check "a probe that names a network is not also given --network none" one_network_per_probe

# The real-image health commands and mounts must stay equal to docker-compose.yml.
sync_ok() { # the harness's health commands and mounts equal docker-compose.yml
  local text
  text="$(<"$repo_dir/docker-compose.yml")"
  [[ "$text" == *'test: ["CMD-SHELL", "ollama list >/dev/null 2>&1 || exit 1"]'* &&
     "$text" == *'wget -qO- http://127.0.0.1:80/status/healthz >/dev/null 2>&1 || exit 1'* &&
     "$text" == *'curl -fsS http://localhost:8080/health >/dev/null 2>&1 ||'* &&
     "$text" == *'target: /root/.ollama'* && "$text" == *'target: /app/backend/data'* && "$text" == *'target: /data'* ]] &&
  grep -q -F "R_HEALTH='ollama list >/dev/null 2>&1 || exit 1'" "$harness" &&
    grep -q -F "R_HEALTH='wget -qO- http://127.0.0.1:80/status/healthz >/dev/null 2>&1 || exit 1'" "$harness" &&
    grep -q -F 'R_COMPOSE=ollama R_MOUNT=/root/.ollama' "$harness" &&
    grep -q -F 'R_MOUNT=/app/backend/data' "$harness" && grep -q -F 'R_COMPOSE=proxy R_MOUNT=/data' "$harness" &&
    ! grep -v '^ *#' "$harness" | grep -q -E -e '(rd|docker|compose) pull' -e '--pull (always|missing)' || return 1  # never a registry pull
  local ref doc="$repo_dir/docs/haven/rehearsal-userns.md" svc   # the documented docker save names the compose pins
  for svc in proxy ollama open-webui status; do
    ref="$(python3 -I - "$repo_dir/docker-compose.yml" "$svc" <<'PY'
import re, sys
inside = False
for line in open(sys.argv[1]).read().splitlines():
    if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
        inside = line.strip() == sys.argv[2] + ":"
        continue
    m = inside and re.match(r"^    image:\s*(\S+)", line)
    if m:
        ref = m.group(1)
        d = re.fullmatch(r"\$\{[A-Z_]+:-(.+)\}", ref)
        print((d.group(1) if d else ref).split("@", 1)[0]); break
PY
)"
    if [[ -z "$ref" ]] || ! grep -q -F -e "$ref" "$doc"; then echo "doc lacks $ref" >&2; return 1; fi
  done
}
check "real-image health checks, mounts and documented docker save match docker-compose.yml; no registry pull" sync_ok

if (( failures )); then
  printf '%s check(s) failed\n' "$failures"
  exit 1
fi
printf 'all checks passed\n'
