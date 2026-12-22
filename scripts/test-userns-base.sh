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
[[ "$(HAVEN_USERNS_BASE_FILE=/nonexistent/userns-base haven_userns_base)" == 0 ]] || { echo 'FAIL: unset is not 0'; fail=1; }

# #544: the owner-set file. Real stat reports the test user, so pass that uid as
# the expected owner; the default (root) must refuse the same file.
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
me="$(id -u)"; f="$tmp/userns-base"
[[ "$(haven_userns_base --file "$tmp/absent")" == 0 ]] || { echo 'FAIL: absent file is not 0'; fail=1; }
# CONTENT MODE OWNER WANT (error, or the value)
for row in '0\n|644|'"$me"'|0' '165536\n|644|'"$me"'|165536' '165536|600|'"$me"'|165536' \
  '|644|'"$me"'|error' '\n|644|'"$me"'|error' '1\n|644|'"$me"'|error' '65535\n|644|'"$me"'|error' \
  '4294901760\n|644|'"$me"'|error' 'abc\n|644|'"$me"'|error' ' 165536|644|'"$me"'|error' \
  '165536 |644|'"$me"'|error' '165536\n165536\n|644|'"$me"'|error' '165536\n0\n|644|'"$me"'|error' \
  '#x\n165536\n|644|'"$me"'|error' '01|644|'"$me"'|error' '-1|644|'"$me"'|error' \
  '165536\n|664|'"$me"'|error' '165536\n|666|'"$me"'|error' '165536\n|646|'"$me"'|error' \
  '165536\n|644|0|error'; do
  IFS='|' read -r content mode owner want <<< "$row"
  rm -f "$f"; printf '%b' "$content" > "$f"; chmod "$mode" "$f"; rc=0
  got="$(haven_userns_base --file "$f" "$owner" 2>/dev/null)" || rc=$?
  if [[ "$want" == error ]]; then (( rc != 0 )) || { echo "FAIL: file '$content' $mode accepted"; fail=1; }
  else [[ "$rc" == 0 && "$got" == "$want" ]] || { echo "FAIL: file '$content' gave '$got' rc=$rc"; fail=1; }; fi
done
rm -f "$f" "$tmp/target"; printf '165536\n' > "$tmp/target"; chmod 644 "$tmp/target"; ln -s "$tmp/target" "$f"
haven_userns_base --file "$f" "$me" >/dev/null 2>&1 && { echo 'FAIL: symlink accepted'; fail=1; }
rm -f "$f"; mkdir "$f"; chmod 755 "$f"
haven_userns_base --file "$f" "$me" >/dev/null 2>&1 && { echo 'FAIL: directory accepted'; fail=1; }
rmdir "$f"
# With the variable unset the file is the source; an empty variable is rootful.
printf '165536\n' > "$f"; chmod 644 "$f"
mkdir "$tmp/bin"; printf '#!/bin/sh\n[ "$*" = "-c %%u %%g %%a -- %s" ] && echo "0 0 644" && exit 0\nexec /usr/bin/stat "$@"\n' "$f" > "$tmp/bin/stat"; chmod +x "$tmp/bin/stat"; PATH="$tmp/bin:$PATH"
[[ "$(unset HAVEN_USERNS_BASE; HAVEN_USERNS_BASE_FILE="$f" haven_userns_base)" == 165536 ]] || { echo 'FAIL: unset does not read the file'; fail=1; }
[[ "$(HAVEN_USERNS_BASE='' HAVEN_USERNS_BASE_FILE="$f" haven_userns_base)" == 0 ]] || { echo 'FAIL: empty variable read the file'; fail=1; }
printf 'junk\n' > "$f"
(unset HAVEN_USERNS_BASE; HAVEN_USERNS_BASE_FILE="$f" haven_userns_base >/dev/null 2>&1) && { echo 'FAIL: invalid file read as a value'; fail=1; }

# Real ownership checks need root: the proxy's token copy and the Canvas tree.
as_root=()
(( me == 0 )) || as_root=(sudo -n)
if (( me == 0 )) || sudo -n true 2>/dev/null; then
  "${as_root[@]}" env PATH=/usr/sbin:/usr/bin:/sbin:/bin bash "$here/test-userns-root.sh" || fail=1
  "${as_root[@]}" env PATH=/usr/sbin:/usr/bin:/sbin:/bin bash "$here/test-userns-cutover.sh" || fail=1
elif [[ -n "${CI:-}" ]]; then
  echo 'FAIL: CI must run the root ownership checks'; fail=1
else
  echo 'skip: root ownership checks need passwordless sudo'
fi
(( fail == 0 )) && echo 'userns-base: all checks passed'
exit "$fail"
