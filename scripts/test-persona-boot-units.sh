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
has() { grep -Eq -- "$2" "$1" && ok "$3" || bad "$3"; }
lacks() { grep -Eq -- "$2" "$1" && bad "$3" || ok "$3"; }
# Directives only: header comments may mention a directive by name.
directives() { grep -Ev '^[[:space:]]*#' "$1"; }

for unit in "$keys" "$start"; do
  name="${unit##*/}"
  [[ -f "$unit" ]] || { bad "$name exists"; continue; }
  directives "$unit" | grep -Eq '^Restart=' && bad "$name has a Restart= policy (no retry loop)" || ok "$name has no Restart= policy"
  directives "$unit" | grep -Eqx 'Type=oneshot' && ok "$name is oneshot" || bad "$name is not oneshot"
  directives "$unit" | grep -Eqx 'User=root' && ok "$name runs as root" || bad "$name does not run as root"
  directives "$unit" | grep -Eqx 'WantedBy=multi-user.target' && ok "$name is wanted by multi-user.target" || bad "$name is not installed into multi-user.target"
  exec_line="$(directives "$unit" | sed -n 's/^ExecStart=//p')"
  case "$exec_line" in
    /opt/haven/scripts/*.sh) [[ -x "$repo/${exec_line#/opt/haven/}" ]] && ok "$name runs an executable repo script" || bad "$name script is not executable" ;;
    *) bad "$name ExecStart is not a /opt/haven/scripts script" ;;
  esac
  directives "$unit" | grep -Eq '^ExecStart=-' && bad "$name ignores failure with ExecStart=-" || ok "$name fails visibly (no ExecStart=-)"
  directives "$unit" | grep -Eq 'Environment|EnvironmentFile|ExecStartPre|ExecStartPost' && bad "$name carries environment or extra commands" || ok "$name carries no environment or extra commands"
done

# Ordering: unlock before start; start after the firewall and Docker, and
# requires both. Unlock waits only for local filesystems.
directives "$keys" | grep -Eq '^After=.*local-fs.target' && ok "keys unit orders after local filesystems" || bad "keys unit does not order after local-fs.target"
directives "$keys" | grep -Eq '^Before=.*haven-persona-start.service' && ok "keys unit orders before the start unit" || bad "keys unit not before the start unit"
directives "$start" | grep -Eq '^After=.*haven-persona-keys.service' && ok "start unit orders after unlock" || bad "start unit not after unlock"
directives "$start" | grep -Eq '^After=.*haven-firewall.service' && ok "start unit orders after the firewall" || bad "start unit not after the firewall"
directives "$start" | grep -Eq '^After=.*docker.service' && ok "start unit orders after Docker" || bad "start unit not after Docker"
directives "$start" | grep -Eq '^Requires=.*haven-firewall.service' && ok "start unit requires the firewall" || bad "start unit does not require the firewall"
# A failed unlock of one persona must not stop the others from starting.
directives "$start" | grep -Eq '^Requires=.*haven-persona-keys.service' && bad "start unit requires the keys unit (one bad key would block every persona)" || ok "start unit only wants the keys unit"
directives "$start" | grep -Eq '^Wants=.*haven-persona-keys.service' && ok "start unit wants the keys unit" || bad "start unit does not want the keys unit"
# No behaviour change without the host marker.
directives "$start" | grep -Eqx 'ConditionPathExists=/etc/haven/persona-encryption' && ok "start unit is skipped without the host marker" || bad "start unit lacks the host marker condition"
directives "$keys" | grep -Eq '^Condition' && bad "keys unit has a condition (it must always run so keys never stay locked)" || ok "keys unit has no condition"
# The start unit runs the reconcile that refuses locked personas.
grep -q 'ExecStart=/opt/haven/scripts/persona-reconcile.sh' "$start" && ok "start unit runs persona-reconcile.sh" || bad "start unit does not run persona-reconcile.sh"

# Compose restart policies stay "no" so Docker cannot restart a persona alone.
if grep -Eq 'restart:[[:space:]]*"?(always|unless-stopped|on-failure)' "$repo"/persona-apps/*/compose.yml; then
  bad "a persona app compose file restarts itself"
else
  ok "persona app compose files do not restart themselves"
fi

# The boot script is root only and fails closed.
script="$repo/scripts/persona-unlock-boot.sh"
[[ -x "$script" ]] && ok "persona-unlock-boot.sh is executable" || bad "persona-unlock-boot.sh is not executable"
if (( EUID != 0 )); then
  out="$("$script" 2>&1)"; rc=$?
  [[ $rc -ne 0 && "$out" == *'run as root'* ]] && ok "persona-unlock-boot.sh refuses non-root" || bad "persona-unlock-boot.sh ran without root"
fi
grep -q 'persona-keys.py" unlock' "$script" && ok "the boot script runs the key tool's unlock" || bad "boot script does not call unlock"
grep -Eq '(echo|printf).*(key|KEY)' <(grep -Ev '^[[:space:]]*#' "$script") && bad "the boot script prints something key related" || ok "the boot script prints no key text"

(( failures == 0 )) || { printf '%d failed\n' "$failures" >&2; exit 1; }
printf 'Persona boot unit checks passed.\n'
