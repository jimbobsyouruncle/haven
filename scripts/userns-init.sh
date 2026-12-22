#!/usr/bin/env bash
# Turn on Docker userns-remap on a NEW host (ADR-0013, #554). Run it before
# restoring a backup onto a new machine, so restore.sh writes mapped owners.
# install.sh does the same step itself. It never changes a host that has Haven
# data or Docker containers, images or volumes: see scripts/userns-cutover.sh.
#   sudo bash scripts/userns-init.sh
set -Eeuo pipefail
export LC_ALL=C
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-setup.sh
source "$script_dir/lib/userns-setup.sh"
(( EUID == 0 )) || { echo "userns-init: run as root." >&2; exit 1; }
rc=0
userns_fresh_setup "$HAVEN_DATA_DIR" "${HAVEN_USERNS_DAEMON_JSON:-/etc/docker/daemon.json}" \
  "${HAVEN_USERNS_SUBID_DIR:-/etc}" "${HAVEN_USERNS_BASE_FILE:-/etc/haven/userns-base}" || rc=$?
case "$rc" in
  10) echo "userns-remap is on (base ${USERNS_NEW_BASE})." ;;
  0) echo "Nothing changed." ;;
  *) exit 1 ;;
esac
