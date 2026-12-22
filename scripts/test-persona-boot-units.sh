#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-persona-boot-units.sh
# PURPOSE (plain English):
#   Offline static checks of the ADR-0011 boot units: haven-persona-keys.service
#   (unlock) and haven-persona-start.service (start). No root, no Docker, no
#   systemd needed. Install wiring is covered by test-install-health.sh and the
#   real unlock by test-persona-boot-unlock.sh (root, scratch ext4 image).
# ---------------------------------------------------------------------------
set -uo pipefail
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
keys="$repo/deploy/haven-persona-keys.service"
start="$repo/deploy/haven-persona-start.service"
failures=0
ok()  { printf 'ok   %s\n' "$1"; }
bad() { printf 'FAIL %s\n' "$1" >&2; failures=$((failures + 1)); }
has() { if grep -Eq -- "$2" "$1"; then ok "$3"; else bad "$3"; fi; }
lacks() { if grep -Eq -- "$2" "$1"; then bad "$3"; else ok "$3"; fi; }
# Directives only: header comments may mention a directive by name.
directives() { grep -Ev '^[[:space:]]*#' "$1"; }

for unit in "$keys" "$start"; do
  name="${unit##*/}"
  [[ -f "$unit" ]] || { bad "$name exists"; continue; }
  if grep -Eq '^Restart=' <<< "$(directives "$unit")"; then bad "$name has a Restart= policy (no retry loop)"; else ok "$name has no Restart= policy"; fi
  if grep -Eqx 'Type=oneshot' <<< "$(directives "$unit")"; then ok "$name is oneshot"; else bad "$name is not oneshot"; fi
  if grep -Eqx 'User=root' <<< "$(directives "$unit")"; then ok "$name runs as root"; else bad "$name does not run as root"; fi
  if grep -Eqx 'WantedBy=multi-user.target' <<< "$(directives "$unit")"; then ok "$name is wanted by multi-user.target"; else bad "$name is not installed into multi-user.target"; fi
  exec_line="$(directives "$unit" | sed -n 's/^ExecStart=//p')"
  case "$exec_line" in
    /opt/haven/scripts/*.sh) if [[ -x "$repo/${exec_line#/opt/haven/}" ]]; then ok "$name runs an executable repo script"; else bad "$name script is not executable"; fi ;;
    *) bad "$name ExecStart is not a /opt/haven/scripts script" ;;
  esac
  if grep -Eq '^ExecStart=-' <<< "$(directives "$unit")"; then bad "$name ignores failure with ExecStart=-"; else ok "$name fails visibly (no ExecStart=-)"; fi
  if grep -Eq 'Environment|EnvironmentFile|ExecStartPre|ExecStartPost' <<< "$(directives "$unit")"; then bad "$name carries environment or extra commands"; else ok "$name carries no environment or extra commands"; fi
done

# Ordering: unlock before start; start after the firewall and Docker, and
# requires both. Unlock waits only for local filesystems.
if grep -Eq '^After=.*local-fs.target' <<< "$(directives "$keys")"; then ok "keys unit orders after local filesystems"; else bad "keys unit does not order after local-fs.target"; fi
if grep -Eq '^Before=.*haven-persona-start.service' <<< "$(directives "$keys")"; then ok "keys unit orders before the start unit"; else bad "keys unit not before the start unit"; fi
if grep -Eq '^After=.*haven-persona-keys.service' <<< "$(directives "$start")"; then ok "start unit orders after unlock"; else bad "start unit not after unlock"; fi
if grep -Eq '^After=.*haven-firewall.service' <<< "$(directives "$start")"; then ok "start unit orders after the firewall"; else bad "start unit not after the firewall"; fi
if grep -Eq '^After=.*docker.service' <<< "$(directives "$start")"; then ok "start unit orders after Docker"; else bad "start unit not after Docker"; fi
if grep -Eq '^Requires=.*haven-firewall.service' <<< "$(directives "$start")"; then ok "start unit requires the firewall"; else bad "start unit does not require the firewall"; fi
# A failed unlock of one persona must not stop the others from starting.
if grep -Eq '^Requires=.*haven-persona-keys.service' <<< "$(directives "$start")"; then bad "start unit requires the keys unit (one bad key would block every persona)"; else ok "start unit only wants the keys unit"; fi
if grep -Eq '^Wants=.*haven-persona-keys.service' <<< "$(directives "$start")"; then ok "start unit wants the keys unit"; else bad "start unit does not want the keys unit"; fi
# No behaviour change without the host marker.
if grep -Eqx 'ConditionPathExists=/etc/haven/persona-encryption' <<< "$(directives "$start")"; then ok "start unit is skipped without the host marker"; else bad "start unit lacks the host marker condition"; fi
if grep -Eq '^Condition' <<< "$(directives "$keys")"; then bad "keys unit has a condition (it must always run so keys never stay locked)"; else ok "keys unit has no condition"; fi
# An empty image store makes the boot start build the persona images.
if grep -Eqx 'TimeoutStartSec=45min' <<< "$(directives "$start")"; then ok "start unit allows time for an image build"; else bad "start unit can time out during an image build"; fi
# The start unit runs the reconcile that refuses locked personas.
if grep -q 'ExecStart=/opt/haven/scripts/persona-reconcile.sh' "$start"; then ok "start unit runs persona-reconcile.sh"; else bad "start unit does not run persona-reconcile.sh"; fi

# Compose restart policies stay "no" so Docker cannot restart a persona alone.
if grep -Eq 'restart:[[:space:]]*"?(always|unless-stopped|on-failure)' "$repo"/persona-apps/*/compose.yml; then
  bad "a persona app compose file restarts itself"
else
  ok "persona app compose files do not restart themselves"
fi

# The boot script is root only and fails closed.
script="$repo/scripts/persona-unlock-boot.sh"
if [[ -x "$script" ]]; then ok "persona-unlock-boot.sh is executable"; else bad "persona-unlock-boot.sh is not executable"; fi
if (( EUID != 0 )); then
  out="$("$script" 2>&1)"; rc=$?
  if [[ $rc -ne 0 && "$out" == *'run as root'* ]]; then ok "persona-unlock-boot.sh refuses non-root"; else bad "persona-unlock-boot.sh ran without root"; fi
fi
if grep -q 'persona-keys.py" unlock' "$script"; then ok "the boot script runs the key tool's unlock"; else bad "boot script does not call unlock"; fi
if grep -Eq '(echo|printf).*(key|KEY)' <(grep -Ev '^[[:space:]]*#' "$script"); then bad "the boot script prints something key related"; else ok "the boot script prints no key text"; fi

(( failures == 0 )) || { printf '%d failed\n' "$failures" >&2; exit 1; }
printf 'Persona boot unit checks passed.\n'
