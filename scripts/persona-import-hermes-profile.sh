#!/usr/bin/env bash
# Copy one named Hermes profile from the shared hermes_data into an existing,
# empty persona (#563, ADR-0003). Run as root on the host.
#
#   persona-import-hermes-profile.sh [--check] PERSONA PROFILE
#   persona-import-hermes-profile.sh --apply [--accept-warnings]
#       [--allow-unresolved NAME]... PERSONA PROFILE
#   persona-import-hermes-profile.sh --rollback PERSONA PROFILE
#
# --check is the default and reads only. It lists the jobs, the credential
# NAMES, the chat counts and anything the persona cannot satisfy.
# --apply parks the source profile and pauses its jobs, copies the profile and
# its WebUI chats into the persona, verifies the copy, resumes the copy's jobs
# and starts the persona. --rollback pauses the copy and then resumes the source.
#
# One live copy: the copy's jobs are written paused and are resumed only after
# the source is verified parked and paused, so a crash or reboot at any point
# leaves at most one live copy. The persona's directory is encrypted at rest;
# nothing is staged outside it. Output holds names and counts only, never a key
# value, a prompt or chat text. The data work is in persona-import-hermes-profile.py.
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'persona-import: %s\n' "$*" >&2; exit 1; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"

mode=check accept=() allow=() positional=()
while (( $# )); do
  case "$1" in
    --check) mode=check ;;
    --apply) mode=apply ;;
    --rollback) mode=rollback ;;
    --accept-warnings) accept=(--accept-warnings) ;;
    --allow-unresolved)
      (( $# >= 2 )) || die "--allow-unresolved needs a credential name."
      [[ "$2" =~ ^[A-Za-z0-9_*]{1,64}$ ]] || die "--allow-unresolved takes a credential name."
      allow+=(--allow-unresolved "$2"); shift ;;
    -h|--help) sed -n '2,18p' "${BASH_SOURCE[0]}"; exit 0 ;;
    -*) die "Unknown option $1. Use --check, --apply or --rollback." ;;
    *) positional+=("$1") ;;
  esac
  shift
done
(( ${#positional[@]} == 2 )) ||
  die "Usage: persona-import-hermes-profile.sh [--check|--apply|--rollback] PERSONA PROFILE"
persona="${positional[0]}" profile="${positional[1]}"
persona_valid_name "$persona" || die "Use a non-reserved lowercase persona name."
[[ "$profile" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ && "$profile" != default ]] ||
  die "Name a Hermes profile other than default."
if [[ "$mode" != apply && ${#accept[@]} -gt 0 ]]; then die "--accept-warnings belongs with --apply."; fi
if [[ "$mode" != apply && ${#allow[@]} -gt 0 ]]; then die "--allow-unresolved belongs with --apply."; fi

# Only the offline fixtures may skip the root checks and relocate the apply lock.
test_mode=''
if [[ "${HAVEN_PERSONA_IMPORT_TEST:-}" == 1 ]]; then test_mode=1; fi
if [[ -z "$test_mode" ]]; then (( EUID == 0 )) || die "Run as root."; fi
# How long a lock may be waited for (seconds) before the tool gives up. The fixtures shorten it.
lock_wait=120
if [[ -n "$test_mode" && "${HAVEN_IMPORT_LOCK_WAIT:-}" =~ ^[0-9]+$ ]]; then lock_wait="$HAVEN_IMPORT_LOCK_WAIT"; fi
expect_owner=0
if [[ -n "$test_mode" ]]; then expect_owner="$EUID"; fi

userns_base="$(haven_userns_base)" || die "HAVEN_USERNS_BASE is not a valid mapped-ID offset."
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
raw_data="$_HAVEN_DATA_DIR_RAW"
data="$HAVEN_DATA_DIR"
[[ "$data" != / && "$raw_data" == "$data" && -d "$data" && ! -L "$data" ]] ||
  die "HAVEN_DATA_DIR must be an existing directory with a symlink-free path."

declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
declaration="$declarations/$persona.env"
[[ -f "$declaration" && ! -L "$declaration" && "$(stat -c '%u' -- "$declaration")" == "$expect_owner" ]] ||
  die "No root-controlled declaration for persona $persona. Create the persona first."
# The check takes the data directory lock shared, so it waits behind a provisioner
# that holds it exclusively. Bound that wait too: never hang without a word.
identity_rc=0
identity="$(timeout "$lock_wait" "$script_dir/provision-persona.sh" --declaration --check < "$declaration")" || identity_rc=$?
(( identity_rc != 124 )) ||
  die "Gave up after ${lock_wait}s waiting for the persona identity check, which waits for the data directory lock (held by a persona provisioning, archive or restore). Nothing was changed. Run this again when it has finished."
(( identity_rc == 0 )) || die "The persona declaration or identity did not verify."
identity_pattern='^persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=([1-9][0-9][0-9]) apps=([a-z][a-z0-9,-]*)( internet=(true|false|lan|tailscale))? data_dir=(/.+)$'
[[ "$identity" =~ $identity_pattern && "${BASH_REMATCH[1]}" == "$persona" ]] ||
  die "Persona $persona is disabled or has no verified identity."
uid="${BASH_REMATCH[2]}" gid="${BASH_REMATCH[3]}" apps="${BASH_REMATCH[4]}"
persona_data="${BASH_REMATCH[7]}/${persona}_data"
[[ ",$apps," == *,hermes,* ]] || die "Persona $persona does not run the hermes app."
want_owner="0:0:700"
if [[ -n "$test_mode" ]]; then want_owner="$EUID:$(id -g):700"; fi
[[ -d "$persona_data" && ! -L "$persona_data" && "$(stat -c '%u:%g:%a' -- "$persona_data")" == "$want_owner" ]] ||
  die "Unsafe persona data directory."
[[ -d "$persona_data/persona" && ! -L "$persona_data/persona" ]] ||
  die "Persona $persona has no persona/ directory. Provision it first."

# The data must be unlocked and encrypted: credentials go nowhere else.
encryption="$(python3 -IB "$script_dir/persona-keys.py" status "$persona" "$persona_data")" ||
  die "Persona storage is locked or its encryption could not be verified."
[[ "$encryption" == encrypted ]] ||
  die "Persona $persona is not encrypted. Credentials are only copied into an encrypted persona (ADR-0011)."

hermes_data="$data/hermes_data"
[[ -d "$hermes_data" && ! -L "$hermes_data" ]] || die "No shared hermes_data at $hermes_data."

# The mapped owner of the persona's files (ADR-0013): base + the persona's ID.
mapped_uid=$((uid + userns_base)) mapped_gid=$((gid + userns_base))
stack_env="${HAVEN_STACK_ENV_FILE:-}"
[[ -z "$stack_env" || ( -f "$stack_env" && ! -L "$stack_env" ) ]] || stack_env=''

# How long --apply waits for a source job that is mid-run (seconds). The fixtures shorten it.
claim_wait=120
if [[ -n "$test_mode" && "${HAVEN_IMPORT_CLAIM_WAIT:-}" =~ ^[0-9]+$ ]]; then claim_wait="$HAVEN_IMPORT_CLAIM_WAIT"; fi
worker=(python3 -IB "$script_dir/persona-import-hermes-profile.py")
common=(--hermes-data "$hermes_data" --persona-data "$persona_data" --persona "$persona" --profile "$profile"
        --uid "$mapped_uid" --gid "$mapped_gid" --stack-env "$stack_env" --claim-wait "$claim_wait")

# take_lock FD MODE WHAT: never wait silently. Say what is awaited, then give up.
take_lock() {
  local fd="$1" kind="$2" what="$3"
  if flock -n "$kind" "$fd"; then return 0; fi
  printf 'persona-import: waiting up to %ss for %s\n' "$lock_wait" "$what" >&2
  flock -w "$lock_wait" "$kind" "$fd" ||
    die "Gave up after ${lock_wait}s waiting for $what. Nothing was changed. Run this again when it has finished."
}
data_lock_what="the data directory lock (held by a persona provisioning, archive or restore)"

if [[ "$mode" == check ]]; then
  exec {lock}<"$data"
  take_lock "$lock" -s "$data_lock_what"
  exec "${worker[@]}" check "${common[@]}"
fi

# Writers: no deployment, console change or provisioning may start or reshape
# the persona while the copy is in progress. Two locks, both held from before the
# stop until this tool exits, with no window between the stop and the copy:
#  - the apply lock, exclusive: deployment (persona-reconcile.sh waits for it) and
#    every console change (the admin agent refuses while it is held);
#  - the data directory lock, SHARED: provisioning, archive, restore and encrypt
#    take it exclusive and so wait. It is shared, not exclusive, because the
#    launcher calls below (persona-hermes.sh -> provision-persona.sh --check) take
#    the same lock shared in a child process: an exclusive hold here made the
#    first launcher call wait for this tool forever (#583). Read-only checks may
#    still run beside it. Nothing here releases or converts a lock.
apply_lock_path=/run/haven-persona-apply.lock
if [[ -n "$test_mode" && -n "${HAVEN_PERSONA_APPLY_LOCK:-}" ]]; then apply_lock_path="$HAVEN_PERSONA_APPLY_LOCK"; fi
exec {apply_lock}>"$apply_lock_path"
take_lock "$apply_lock" -x "the persona apply lock (held by a deployment, a console change or another import)"
exec {lock}<"$data"
take_lock "$lock" -s "$data_lock_what"

persona_hermes() { "$script_dir/persona-hermes.sh" "$1" < "$declaration"; }

case "$mode" in
  apply)
    # Report and refuse before anything is stopped or changed.
    rc=0
    "${worker[@]}" check --for-apply "${accept[@]}" "${allow[@]}" "${common[@]}" || rc=$?
    if (( rc != 0 )); then
      printf 'persona-import: nothing was changed. Fix what is listed above, then run --apply again.\n' >&2
      exit "$rc"
    fi
    printf 'persona-import: stopping persona %s so its data is not in use\n' "$persona"
    persona_hermes down
    rc=0
    "${worker[@]}" apply --preflighted "${accept[@]}" "${allow[@]}" "${common[@]}" || rc=$?
    if (( rc != 0 )); then
      printf 'persona-import: the import did not finish (exit %d). Persona %s stays stopped. At most one copy of each job is live: run --apply again to continue, or --rollback.\n' "$rc" "$persona" >&2
      exit "$rc"
    fi
    printf 'persona-import: starting persona %s\n' "$persona"
    persona_hermes up || die "The data was imported but the persona did not start. Start it from the console or with persona-hermes.sh up, and check doctor."
    printf 'persona-import: done. Open the persona'"'"'s Hermes, choose the %s profile and run the digest once by hand.\n' "$profile"
    ;;
  rollback)
    printf 'persona-import: stopping persona %s\n' "$persona"
    persona_hermes down
    "${worker[@]}" rollback "${common[@]}"
    printf 'persona-import: persona %s is left stopped. Its copy is paused and parked.\n' "$persona"
    ;;
esac
