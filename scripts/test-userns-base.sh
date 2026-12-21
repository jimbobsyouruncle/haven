#!/usr/bin/env bash
# Offline tests for the single mapped-offset reader (ADR-0013 B, #532).
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/userns-base.sh
source "$here/lib/userns-base.sh"
fail=0
check() { # EXPECTED_OUTPUT_OR_ERROR VALUE...
  local want="$1" got rc=0; shift
  got="$(HAVEN_USERNS_BASE="$1" haven_userns_base 2>/dev/null)" || rc=$?
  if [[ "$want" == error ]]; then (( rc != 0 )) || { echo "FAIL: '$1' accepted"; fail=1; }
  else [[ "$rc" == 0 && "$got" == "$want" ]] || { echo "FAIL: '$1' gave '$got' rc=$rc"; fail=1; }; fi
}
check 0 ''
check 0 0
check 165536 165536
check 65536 65536
check 4294901759 4294901759
for bad in 1 65535 4294901760 99999999999 -1 abc 0x10000 01 '1 2' ' 165536' 165536x 1e5; do check error "$bad"; done
unset HAVEN_USERNS_BASE
[[ "$(haven_userns_base)" == 0 ]] || { echo 'FAIL: unset is not 0'; fail=1; }
(( fail == 0 )) && echo 'userns-base: all checks passed'
exit "$fail"
