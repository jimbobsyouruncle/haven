#!/usr/bin/env bash
# Reconcile every operator-reviewed persona declaration during normal deployment.
# Each persona is provisioned idempotently, then its enabled apps are brought to
# the declared state. Other personas and the main Haven stack are not restarted.
set -euo pipefail
export LC_ALL=C
umask 077

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
(( EUID == 0 )) || { printf 'persona-reconcile: run as root.\n' >&2; exit 1; }

if [[ ! -e "$declarations" && ! -L "$declarations" ]]; then
  printf 'No persona declarations at %s.\n' "$declarations"
  exit 0
fi
# Declarations select storage and apps, so only root may change them.
trusted() {
  [[ ! -L "$1" && "$(stat -c '%u' -- "$1")" == 0 ]] &&
    (( (8#$(stat -c '%a' -- "$1") & 022) == 0 ))
}
if [[ ! -d "$declarations" ]] || ! trusted "$declarations"; then
  printf 'persona-reconcile: %s must be a root-controlled directory.\n' "$declarations" >&2
  exit 1
fi

# One apply at a time: the admin agent takes the same lock without waiting
# (ADR-0009). Deployment waits for a running console change to finish.
exec {apply_lock}>/run/haven-persona-apply.lock
flock -x "$apply_lock"

failed=()
shopt -s nullglob
for file in "$declarations"/*.env; do
  name="${file##*/}"
  name="${name%.env}"
  if ! { [[ -f "$file" ]] && trusted "$file" && [[ "$(stat -c '%h' -- "$file")" == 1 ]]; }; then
    printf 'persona %s: declaration must be a root-controlled regular file.\n' "$name" >&2
    failed+=("$name")
    continue
  fi
  # One declaration per persona: the file name must match its PERSONA_ID.
  if [[ "$(head -n 1 -- "$file")" != "PERSONA_ID=$name" ]]; then
    printf 'persona %s: file name does not match PERSONA_ID.\n' "$name" >&2
    failed+=("$name")
    continue
  fi
  if "$script_dir/provision-persona.sh" --declaration < "$file" >/dev/null &&
     "$script_dir/persona-hermes.sh" reconcile < "$file"; then
    printf 'persona %s: reconciled\n' "$name"
  else
    printf 'persona %s: reconcile failed\n' "$name" >&2
    failed+=("$name")
  fi
done

# #695: disabled personas and archives have no start to remove an old file
# browser password, so every reconcile looks for one. It holds the apply lock.
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
if [[ -n "${HAVEN_DATA_DIR:-}" && -d "$HAVEN_DATA_DIR" ]]; then
  python3 -IB "$script_dir/persona-files-account.py" sweep "$HAVEN_DATA_DIR" ||
    failed+=('old-file-browser-passwords')
fi

# #695: Caddy learns the file browser's own rule from its route file, which only
# persona-routes.sh writes. A route from an earlier release opens nothing now.
if grep -rqsE --include='*.caddy' '^import persona_(app [a-z0-9-]+ files|files) ' \
    "${HAVEN_DATA_DIR:-/nonexistent}/caddy/persona-files"; then
  "$script_dir/persona-routes.sh" || failed+=('persona-routes')
fi

# #684: the map of who owns each persona hostname.
[[ ! -f "$script_dir/persona-owner.py" ]] || python3 -IB "$script_dir/persona-owner.py" map ||
  printf 'WARNING: the persona owner map could not be written; it was removed.\n' >&2

if (( ${#failed[@]} )); then
  printf 'persona-reconcile: failed for %s\n' "${failed[*]}" >&2
  exit 1
fi
