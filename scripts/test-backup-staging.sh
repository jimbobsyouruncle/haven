#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-backup-staging.sh
# PURPOSE (plain English):
#   Offline tests for backup/backup-staging.sh (#561), the root helper that
#   decides WHEN the encrypted backup staging directory is created and
#   crypto-erased. No root, Docker, network or real kernel keyring: a stub key
#   tool records what it was asked to do, and a stub systemctl reports the state
#   of the capture and upload units. The real fscrypt behaviour is covered by
#   scripts/test-backup-staging-fscrypt.sh (needs root) and the logic of the key
#   tool by scripts/test-persona-keys.py.
#
# COVERED: prepare order (clear leftover, then create), a refused prepare while
#   an upload is active, activating (its own retry wait), reloading,
#   deactivating or unreadable (a new capture requested during an upload), a
#   failed create (soft: no staging is left and the run goes on), a leftover
#   that cannot be cleared (hard), no encryption marker (plain staging as
#   before), destroy after upload success and after a final failure, destroy
#   deferred while a capture or upload is active or between upload retries,
#   a failed destroy, an unsafe control directory, the usage rules.
#
# USAGE: bash scripts/test-backup-staging.sh
# EXIT CODES: 0 every case passed, 1 one or more failed
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_SRC="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
HELPER="$REPO_SRC/backup/backup-staging.sh"
[[ -f "$HELPER" ]] || { echo "FATAL: cannot find $HELPER" >&2; exit 2; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASS=0; FAIL=0
ok()   { PASS=$(( PASS + 1 )); printf 'ok   %s\n' "$*"; }
bad()  { FAIL=$(( FAIL + 1 )); printf 'FAIL %s\n' "$*" >&2; }
assert() { local d="$1"; shift; if "$@"; then ok "$d"; else bad "$d"; fi; }

BIN="$WORK/bin"; STATE="$WORK/state"; WORKDIR="$WORK/work"; CONTROL="$WORK/control"
mkdir -p "$BIN" "$STATE" "$WORKDIR"
STAGING="$WORKDIR/.backup-staging"
CALLS="$WORK/calls"
MARKER="$WORK/persona-encryption"
export STATE CALLS STAGING CONTROL

# Stub systemctl: `show -p ActiveState --value UNIT` answers from $STATE/UNIT, or
# fails when there is no answer (an unreadable state).
cat > "$BIN/systemctl" <<'STUB'
#!/usr/bin/env bash
unit="${*: -1}"
[[ -f "$STATE/$unit" ]] || exit 1
cat "$STATE/$unit"
STUB
# Stub key tool: records the verb; behaviour comes from files in $STATE.
cat > "$WORK/keys-stub.py" <<'STUB'
import os, sys
state = os.environ['STATE']
verb, staging = sys.argv[1], sys.argv[2]
with open(os.environ['CALLS'], 'a') as log:
    log.write(verb + '\n')
def flag(name):
    return os.path.exists(os.path.join(state, name))
if verb == 'staging-destroy':
    if flag('fail-destroy'):
        sys.exit(1)
    os.system('rm -rf -- "%s"' % staging)
elif verb == 'staging-create':
    os.mkdir(staging, 0o700)
    if flag('fail-create'):
        sys.exit(1)
    open(sys.argv[3], 'w').close()
else:
    sys.exit(2)
STUB
# Stubs for the cleanup unit's sandbox (#575). With $STATE/sandbox present they
# behave as the unit does: RestrictSUIDSGID=yes makes a chmod that sets the setuid
# or setgid bit fail with EPERM (even for root, even to the mode already set), and
# the capability set has no CAP_CHOWN (chgrp to a group root is not in is EPERM)
# and no CAP_FOWNER (chmod of a directory root does not own is EPERM). Without
# the file they pass through, like the capture unit's unsandboxed "+" step.
for tool in chmod chgrp; do
  cat > "$BIN/$tool" <<STUB
#!/usr/bin/env bash
if [[ -f "\$STATE/sandbox" ]]; then
  if [[ "$tool" == chgrp || "\$1" =~ ^[0-7]*[2-7][0-7]{3}\$ ]]; then
    echo "$tool: changing permissions of '\${*: -1}': Operation not permitted" >&2
    [[ "$tool" == chmod ]] && printf 'chmod %s\\n' "\$*" >> "\$CALLS"
    exit 1
  fi
fi
exec /usr/bin/$tool "\$@"
STUB
  chmod +x "$BIN/$tool"
done
chmod +x "$BIN/systemctl"
printf 'key\n' > "$MARKER"

set_units() { printf '%s\n' "$1" > "$STATE/haven-backup-upload.service"; printf '%s\n' "$2" > "$STATE/haven-backup-capture.service"; }
run() { # run <verb...>  -> HELPER_RC, HELPER_OUT
  : > "$CALLS"
  HELPER_RC=0
  HELPER_OUT="$(env PATH="$BIN:$PATH" HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_WORK_DIR="$WORKDIR" \
      HAVEN_BACKUP_CONTROL_DIR="$CONTROL" HAVEN_PERSONA_ENCRYPTION="$MARKER" \
      HAVEN_PERSONA_KEYS_TOOL="$WORK/keys-stub.py" bash "$HELPER" "$@" 2>&1)" || HELPER_RC=$?
}
calls() { tr '\n' ' ' < "$CALLS"; }
leftover() { rm -rf "$STAGING"; mkdir -p "$STAGING/files"; printf 'plaintext\n' > "$STAGING/files/secret"; }
reset() { rm -rf "$STAGING" "${STATE:?}"/* "$CONTROL"; set_units inactive inactive; }
sandbox() { : > "$STATE/sandbox"; }
# A control directory as the real unit sees it: root-owned (the test user here),
# group haven-backup, mode 2750, with the record and lock a capture left behind.
control_dir() { rm -rf "$CONTROL"; mkdir -m 0700 "$CONTROL"; chmod 2750 "$CONTROL"; printf 'haven-backup-staging v1 513ddecbf1dbef2298aef335fcea3267\n' > "$CONTROL/staging"; : > "$CONTROL/staging.lock"; }

# --- usage and gates --------------------------------------------------------
reset
run; assert "no verb is a usage error" test "$HELPER_RC" -eq 2
run bogus; assert "an unknown verb is a usage error" test "$HELPER_RC" -eq 2
run prepare "$WORK/elsewhere"; assert "a verb plus an argument is a usage error (no path is taken from arguments)" test "$HELPER_RC" -eq 2
assert "a usage error calls nothing" test -z "$(calls)"
if [[ "$(id -u)" != 0 ]]; then
  HELPER_RC=0
  env PATH="$BIN:$PATH" HAVEN_WORK_DIR="$WORKDIR" bash "$HELPER" prepare >/dev/null 2>&1 || HELPER_RC=$?
  assert "without root and without the test flag it refuses" test "$HELPER_RC" -eq 1
fi

# --- prepare ------------------------------------------------------------------
reset; leftover
run prepare
assert "prepare succeeds" test "$HELPER_RC" -eq 0
assert "prepare clears the leftover first, then creates" test "$(calls)" = "staging-destroy staging-create "
assert "prepare leaves the new directory in place and no old data" test -d "$STAGING" -a ! -e "$STAGING/files"
assert "prepare publishes the record next to the lock in the control directory" test -e "$CONTROL/staging" -a -e "$CONTROL/staging.lock"
assert "the control directory is group-readable only (2750)" test "$(stat -c %a "$CONTROL")" = 2750

for busy in active activating reloading deactivating refreshing bogus; do
  reset; leftover; set_units "$busy" inactive
  run prepare
  assert "prepare is refused while the upload is $busy" test "$HELPER_RC" -eq 1
  assert "the refusal gives a fixed reason ($busy)" grep -q 'reason=upload_active' <<< "$HELPER_OUT"
  assert "a refused prepare touches nothing ($busy)" test -z "$(calls)" -a -e "$STAGING/files/secret"
done
reset; leftover; rm -f "$STATE/haven-backup-upload.service"
run prepare
assert "prepare is refused when the upload state cannot be read (fail closed)" test "$HELPER_RC" -eq 1
assert "an unreadable state touches nothing" test -z "$(calls)" -a -e "$STAGING/files/secret"
for idle in inactive failed; do
  reset; set_units "$idle" inactive
  run prepare
  assert "prepare proceeds when the upload is $idle" test "$HELPER_RC" -eq 0
done

reset; leftover; : > "$STATE/fail-create"
run prepare
assert "a failed create does not fail the capture" test "$HELPER_RC" -eq 0
assert "a failed create reports a fixed reason" grep -q 'staging_encrypt_unavailable' <<< "$HELPER_OUT"
assert "a failed create leaves no staging directory behind (backup.sh then skips encrypted personas)" test ! -e "$STAGING"
assert "the half-made directory is cleared again" test "$(calls)" = "staging-destroy staging-create staging-destroy "

reset; leftover; : > "$STATE/fail-destroy"
run prepare
assert "a leftover that cannot be cleared refuses the capture" test "$HELPER_RC" -eq 1
assert "that refusal gives a fixed reason" grep -q 'reason=leftover_not_cleared' <<< "$HELPER_OUT"
assert "nothing is created over an uncleared leftover" test "$(calls)" = "staging-destroy "

reset; rm -f "$MARKER"
run prepare
assert "without the encryption marker prepare creates nothing" test "$HELPER_RC" -eq 0 -a "$(calls)" = "staging-destroy "
ln -s "$WORK/elsewhere" "$MARKER"
run prepare
assert "a symlinked marker is not a marker" test "$HELPER_RC" -eq 0 -a "$(calls)" = "staging-destroy "
rm -f "$MARKER"; printf 'key\n' > "$MARKER"

# --- destroy ------------------------------------------------------------------
for idle in inactive failed; do
  reset; leftover; set_units "$idle" inactive
  run destroy
  assert "destroy runs after the upload ends ($idle)" test "$HELPER_RC" -eq 0 -a "$(calls)" = "staging-destroy "
  assert "destroy removes the staged data ($idle)" test ! -e "$STAGING"
done
reset; leftover; set_units inactive failed
run destroy
assert "destroy runs after a failed capture" test "$HELPER_RC" -eq 0 -a ! -e "$STAGING"

for case_units in "activating inactive" "active inactive" "reloading inactive" "deactivating inactive" \
                  "inactive activating" "inactive active" "inactive deactivating"; do
  read -r upload_state capture_state <<< "$case_units"
  reset; leftover; set_units "$upload_state" "$capture_state"
  run destroy
  assert "destroy is deferred while a unit is busy (upload/capture: $case_units)" \
    test "$HELPER_RC" -eq 0 -a -z "$(calls)" -a -e "$STAGING/files/secret"
  assert "a deferral gives a fixed reason ($case_units)" grep -q 'staging_cleanup_deferred reason=backup_active' <<< "$HELPER_OUT"
done
reset; leftover; rm -f "$STATE/haven-backup-capture.service"
run destroy
assert "destroy is deferred when a unit state cannot be read (fail closed)" test "$HELPER_RC" -eq 0 -a -z "$(calls)" -a -e "$STAGING/files/secret"

reset; leftover; : > "$STATE/fail-destroy"
run destroy
assert "a failed destroy fails the cleanup unit" test "$HELPER_RC" -eq 1
assert "a failed destroy gives a fixed reason" grep -q 'staging_cleanup_failed reason=destroy_failed' <<< "$HELPER_OUT"

# --- #575: destroy under the cleanup unit's sandbox ---------------------------
# The failing step was ensure_run_dir's `chmod 2750` (RestrictSUIDSGID=yes).
reset; leftover; control_dir; sandbox
run destroy
assert "destroy succeeds when chmod/chgrp are refused as in the cleanup unit" test "$HELPER_RC" -eq 0
assert "destroy reports staging_cleanup_done" grep -q staging_cleanup_done <<< "$HELPER_OUT"
assert "destroy never calls chmod or chgrp" test "$(calls)" = "staging-destroy "
assert "destroy leaves the control directory mode alone" test "$(stat -c %a "$CONTROL")" = 2750

# Idempotent: a failed run leaves the record; the next run clears it.
reset; leftover; control_dir; sandbox; : > "$STATE/fail-destroy"
run destroy
assert "a failed destroy is reported" test "$HELPER_RC" -eq 1
rm -f "$STATE/fail-destroy"; rm -rf "$STAGING"   # the upload unit removed the directory
run destroy
assert "a second destroy after a failed one succeeds with the directory already gone" test "$HELPER_RC" -eq 0

# No control directory (reboot): the unit cannot create one, and must not need to.
reset; leftover; sandbox
run destroy
assert "destroy with no control directory succeeds and removes the staged data" test "$HELPER_RC" -eq 0 -a ! -e "$STAGING" -a ! -e "$CONTROL"
reset; leftover; sandbox; set_units active inactive
run destroy
assert "destroy with no control directory is still deferred while an upload is active" test "$HELPER_RC" -eq 0 -a -e "$STAGING/files/secret" -a -z "$(calls)"

# Destroy refuses an untrusted control directory without touching it.
reset; leftover; control_dir; sandbox; chmod 0770 "$CONTROL"
run destroy
assert "destroy refuses a group-writable control directory" test "$HELPER_RC" -eq 1 -a -z "$(calls)" -a -e "$STAGING/files/secret"
if [[ "$(id -u)" == 0 ]]; then
  reset; leftover; control_dir; chown 65534:65534 "$CONTROL"
  run destroy
  assert "destroy refuses a control directory owned by another user" test "$HELPER_RC" -eq 1 -a -z "$(calls)"
else
  echo "skip a control directory owned by another user (needs root; the CI fixture covers it)"
fi

# prepare must not fail on the record a failed cleanup left, and still sets the mode.
reset; control_dir; chmod 00700 "$CONTROL"
run prepare
assert "prepare sets the control directory to 2750 when it is not" test "$HELPER_RC" -eq 0 -a "$(stat -c %a "$CONTROL")" = 2750
reset; leftover; control_dir
run prepare
assert "prepare succeeds over a leftover record and directory" test "$HELPER_RC" -eq 0 -a "$(calls)" = "staging-destroy staging-create "
reset; control_dir; sandbox
run prepare
assert "prepare does not re-chmod a directory already at 2750" test "$HELPER_RC" -eq 0

# Both verbs never name a unit, path or key from outside: the same fixed calls every time.
reset; leftover
run destroy
assert "destroy calls only the fixed key-tool verb" test "$(calls)" = "staging-destroy "

# --- control directory trust ----------------------------------------------------
reset; mkdir -p "$WORK/real-control"; ln -s "$WORK/real-control" "$CONTROL"
run prepare
assert "a symlinked control directory is refused" test "$HELPER_RC" -eq 1 -a -z "$(calls)"
rm -f "$CONTROL"; mkdir -m 0777 "$CONTROL"; chmod 0777 "$CONTROL"
run prepare
assert "a world-writable control directory is refused" test "$HELPER_RC" -eq 1 -a -z "$(calls)"

# --- validation scratch (#667) ---------------------------------------------
SCRATCH="$WORK/vs/.validation"
mkdir -p "$WORK/vs"
export HAVEN_VALIDATION_DIR="$SCRATCH"
scratch_units() { printf '%s\n' "$1" > "$STATE/haven-backup-restore-test.service"; printf '%s\n' "$2" > "$STATE/haven-backup-check.service"; }
vrun() { local id="$1"; shift; export INVOCATION_ID="$id"; run "$@"; unset INVOCATION_ID; }
both() { # a staging copy of the nightly run next to the scratch
  reset; rm -rf "$SCRATCH"; scratch_units inactive inactive; control_dir; leftover
}
staging_intact() { [[ -e "$STAGING/files/secret" && -e "$CONTROL/staging" ]]; }

reset; run prepare-scratch; assert "prepare-scratch needs a kind" test "$HELPER_RC" -eq 2
run prepare-scratch "$SCRATCH"; assert "prepare-scratch takes no path" test "$HELPER_RC" -eq 2
run destroy-scratch bogus; assert "destroy-scratch takes only the fixed words" test "$HELPER_RC" -eq 2
assert "those usage errors call nothing" test -z "$(calls)"

both; sandbox_off() { rm -f "$STATE/sandbox"; }
vrun a1 prepare-scratch check
assert "prepare-scratch succeeds" test "$HELPER_RC" -eq 0 -a -d "$SCRATCH"
assert "prepare-scratch clears, then creates" test "$(calls)" = "staging-destroy staging-create "
assert "the scratch has its own owner record" grep -qx 'check a1' "$CONTROL/validation.owner"
assert "prepare-scratch leaves the staging directory and record" staging_intact
scratch_units inactive active
vrun b1 prepare-scratch restore-test
assert "a second unit is turned away without failing" test "$HELPER_RC" -eq 0 -a -z "$(calls)"
assert "with a fixed reason" grep -q 'reason=in_use' <<< "$HELPER_OUT"
assert "and it is recorded for its routine" grep -qx b1 "$CONTROL/validation.refused"
scratch_units active active
vrun b1 destroy-scratch restore-test
assert "its destroy leaves the other run's directory" test "$HELPER_RC" -eq 0 -a -d "$SCRATCH" -a -z "$(calls)"
vrun m1 prepare-scratch manual
assert "a by-hand run is refused (75)" test "$HELPER_RC" -eq 75 -a -z "$(calls)"
run destroy
assert "the nightly cleanup does not touch the scratch" test -d "$SCRATCH"
leftover; control_dir_record="$CONTROL/staging"; : > "$control_dir_record"; printf 'check a1\n' > "$CONTROL/validation.owner"; : > "$CONTROL/validation"
sandbox
vrun a1 destroy-scratch check
assert "destroy-scratch succeeds under the unit's chmod/chgrp limits" test "$HELPER_RC" -eq 0 -a ! -e "$SCRATCH"
assert "destroy-scratch reports both facts" grep -q 'scratch_encrypted=yes scratch_erased=yes' <<< "$HELPER_OUT"
assert "the outcome is recorded" grep -qx 'check a1 yes yes' "$CONTROL/validation.last"
assert "destroy-scratch leaves the staging directory and record" staging_intact
sandbox_off

both; vrun a2 prepare-scratch check; : > "$CONTROL/validation"; : > "$STATE/fail-destroy"
vrun a2 destroy-scratch check
assert "a failed destroy-scratch fails" test "$HELPER_RC" -eq 1
assert "and never reads as erased" grep -qx 'check a2 yes no' "$CONTROL/validation.last"
rm -f "$STATE/fail-destroy"

both; scratch_units inactive inactive; printf 'restore-test old\n' > "$CONTROL/validation.owner"; mkdir -p "$SCRATCH"
vrun a3 prepare-scratch check
assert "the next run clears a dead run's leftover" test "$HELPER_RC" -eq 0 -a "$(calls)" = "staging-destroy staging-create "
both; : > "$STATE/fail-create"
vrun a4 prepare-scratch restore-test
assert "no encryption: the unit goes on, with no directory" test "$HELPER_RC" -eq 0 -a ! -e "$SCRATCH"
vrun m2 prepare-scratch manual
assert "no encryption: by hand it fails" test "$HELPER_RC" -eq 1 -a ! -e "$SCRATCH"
rm -f "$STATE/fail-create"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
