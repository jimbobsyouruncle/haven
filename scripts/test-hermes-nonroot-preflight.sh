#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-hermes-nonroot-preflight.sh
# PURPOSE (plain English):
#   Offline fixture tests for scripts/check-hermes-nonroot.sh, the install.sh
#   preflight that gates running Hermes as a non-root uid. They need no network
#   and no root.
#
#   The uid lookup is driven through a stub `getent` on PATH plus a fixture
#   login.defs, so the cases are deterministic and no system account is created
#   or changed. The real check script is invoked by absolute path.
#
# COVERED:
#   a) HAVEN_UID unset  -> exit 0, today's behaviour, no output
#   a2) HAVEN_UID=0     -> exit 0, no-op
#   b) uid resolves to a login account (shell not nologin/false) -> refuse
#   c) uid does not resolve to any account (real getent) -> refuse
#   d) hermes_data holds entries not owned by the uid -> refuse, COUNT ONLY,
#      and the foreign entry name never appears in the output
#   e) a clean system account + fully owned hermes_data -> pass
#   f) split layout (#360): with no HERMES_DATA_DIR the check reads
#      HAVEN_HERMES_DATA_DIR, or resolves it through scripts/lib/haven-env.sh,
#      never a cwd-relative 'hermes_data'; a relative path and a haven-env
#      refusal are both refused
#   g) the secret-guard rule (needs root, passwordless sudo or an unprivileged
#      user namespace; SKIPPED otherwise): only the root-owned 0755 guard
#      entries are set aside, any other foreign entry refuses
#   h) scripts/lib/hermes-data-ownership.sh and doctor.sh carry the same
#      hermes_data_ownership_counts body
#
# USAGE:
#   bash scripts/test-hermes-nonroot-preflight.sh
#
# EXIT CODES:
#   0  every case passed
#   1  one or more cases failed
#   2  a required tool is missing
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHECK="$SCRIPT_DIR/check-hermes-nonroot.sh"

if [[ ! -f "$CHECK" ]]; then
  echo "FATAL: cannot find $CHECK" >&2
  exit 2
fi
for t in mktemp getent find awk cut wc tr; do
  command -v "$t" >/dev/null 2>&1 || { echo "error: $t is required" >&2; exit 2; }
done

WORKDIR="$(mktemp -d)"
trap 'rm -rf -- "$WORKDIR"' EXIT

# --- fixture login.defs: a system uid is below 60000 -------------------------
LOGIN_DEFS="$WORKDIR/login.defs"
cat > "$LOGIN_DEFS" <<'EOF'
UID_MIN                  60000
UID_MAX                  99999
EOF

# --- stub getent: passwd lookups consult a small map file --------------------
STUB="$WORKDIR/stub"
mkdir -p "$STUB"
GETENT_MAP="$WORKDIR/getent.map"
: > "$GETENT_MAP"

cat > "$STUB/getent" <<'EOF'
#!/usr/bin/env bash
# Stub getent. Only `getent passwd <uid>` is meaningful here.
if [[ "${1:-}" == "passwd" ]]; then
  uid="${2:-}"
  if [[ -f "${GETENT_MAP:-}" ]]; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      if [[ "$(printf '%s' "$line" | cut -d: -f3)" == "$uid" ]]; then
        printf '%s\n' "$line"
        exit 0
      fi
    done < "$GETENT_MAP"
  fi
fi
exit 2
EOF
chmod +x "$STUB/getent"

OUT_FILE="$WORKDIR/out.txt"
OUT_RC=0

# run_check <uid> <data-dir> [use-real-getent]
run_check() {
  local uid="$1" data_dir="$2" real_getent="${3:-0}"
  local path_prefix="$STUB"
  [[ "$real_getent" == "1" ]] && path_prefix=""
  env -i \
    PATH="${path_prefix:+$path_prefix:}/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    HOME="$WORKDIR" \
    HAVEN_UID="$uid" \
    HERMES_DATA_DIR="$data_dir" \
    HAVEN_USERNS_BASE="${TEST_USERNS_BASE:-}" \
    LOGIN_DEFS="$LOGIN_DEFS" \
    GETENT_MAP="$GETENT_MAP" \
    "$CHECK" >"$OUT_FILE" 2>&1
  OUT_RC=$?
}

# run_split <uid> <cwd> [VAR=value ...] -- run the check with NO
# HERMES_DATA_DIR, from <cwd>, with the extra environment given. The fallback
# layout probe points at a path that does not exist, so /etc is never read.
run_split() {
  local uid="$1" cwd="$2"; shift 2
  ( cd "$cwd" && env -i \
      PATH="$STUB:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
      HOME="$WORKDIR" \
      HAVEN_UID="$uid" \
      HAVEN_ENV_FILE_FALLBACK="$WORKDIR/no-such-layout.env" \
      LOGIN_DEFS="$LOGIN_DEFS" \
      GETENT_MAP="$GETENT_MAP" \
      "$@" \
      "$CHECK" ) >"$OUT_FILE" 2>&1
  OUT_RC=$?
}

failures=0
pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1"; sed 's/^/      /' "$OUT_FILE" || true; failures=$(( failures + 1 )); }

echo "== Running check-hermes-nonroot.sh tests =="

# --- a) unset -> exit 0, no output -------------------------------------------
run_check "" "$WORKDIR/none"
if [[ "$OUT_RC" -eq 0 && ! -s "$OUT_FILE" ]]; then
  pass "a) unset uid is a no-op (exit 0, silent)"
else
  fail "a) unset uid should exit 0 with no output (got $OUT_RC)"
fi

# --- a2) uid 0 -> exit 0, no output ------------------------------------------
run_check "0" "$WORKDIR/none"
if [[ "$OUT_RC" -eq 0 && ! -s "$OUT_FILE" ]]; then
  pass "a2) uid 0 is a no-op (exit 0, silent)"
else
  fail "a2) uid 0 should exit 0 with no output (got $OUT_RC)"
fi

# --- b) login account (shell /bin/bash) -> refuse ----------------------------
GETENT_UID="12001"
printf 'svcuser:x:%s:%s::/home/svcuser:/bin/bash\n' "$GETENT_UID" "$GETENT_UID" > "$GETENT_MAP"
mkdir -p "$WORKDIR/hdata_owned"
run_check "$GETENT_UID" "$WORKDIR/hdata_owned"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "login shell" "$OUT_FILE"; then
  pass "b) a login-shell uid is refused"
else
  fail "b) a login-shell uid should be refused (got $OUT_RC)"
fi

# --- c) uid does not resolve (real getent) -> refuse -------------------------
# 60099 is above this fixture's UID_MIN and is not a real account.
run_check "60099" "$WORKDIR/hdata_owned" 1
if [[ "$OUT_RC" -ne 0 ]] && grep -q "does not resolve" "$OUT_FILE"; then
  pass "c) an unresolved uid is refused"
else
  fail "c) an unresolved uid should be refused (got $OUT_RC)"
fi

# --- c2) userns-remap: the expected owner is base + uid ----------------------
printf 'svcuser:x:%s:%s::/nonexistent:/usr/sbin/nologin\n' "$GETENT_UID" "$GETENT_UID" > "$GETENT_MAP"
TEST_USERNS_BASE=165536 run_check "$GETENT_UID" "$WORKDIR/hdata_owned"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "not owned by uid $(( GETENT_UID + 165536 ))" "$OUT_FILE"; then
  pass "c2) under userns-remap the mapped owner is required"
else
  fail "c2) the mapped owner should be required (got $OUT_RC)"
fi
TEST_USERNS_BASE=12 run_check "$GETENT_UID" "$WORKDIR/hdata_owned"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "offset is unsafe or invalid" "$OUT_FILE"; then
  pass "c3) an invalid offset is refused"
else
  fail "c3) an invalid offset should be refused (got $OUT_RC)"
fi

# --- d) foreign-owned entries -> refuse, count only, no names ----------------
# The account is valid, but hermes_data files are owned by the CURRENT uid
# (this test's uid), which differs from the configured uid.
FOREIGN_UID="12002"
printf 'hermes:x:%s:%s::/nonexistent:/usr/sbin/nologin\n' "$FOREIGN_UID" "$FOREIGN_UID" > "$GETENT_MAP"
FOREIGN_DIR="$WORKDIR/hdata_foreign"
mkdir -p "$FOREIGN_DIR"
FOREIGN_NAME="STRANGER_ENTRY.txt"
printf 'x\n' > "$FOREIGN_DIR/$FOREIGN_NAME"
run_check "$FOREIGN_UID" "$FOREIGN_DIR"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "not owned by uid" "$OUT_FILE"; then
  if grep -qF "$FOREIGN_NAME" "$OUT_FILE"; then
    fail "d) foreign entry name leaked into output"
  else
    pass "d) foreign-owned hermes_data is refused with a count and no names"
  fi
else
  fail "d) foreign-owned hermes_data should be refused (got $OUT_RC)"
fi

# --- e) clean system account + fully owned data -> pass ----------------------
CLEAN_UID="12003"
printf 'hermes:x:%s:%s::/nonexistent:/usr/sbin/nologin\n' "$CLEAN_UID" "$CLEAN_UID" > "$GETENT_MAP"
CLEAN_DIR="$WORKDIR/hdata_clean"
mkdir -p "$CLEAN_DIR"
# Remove the foreign count by pointing the check at an empty dir owned by us and
# using a valid account: the only foreign path would be the dir itself, so use
# an empty tree. The configured uid need not own it -- the check compares to the
# CONFIGURED uid, so an empty dir owned by another uid would still count as one
# foreign entry (the directory). To exercise the pass path we need the dir owned
# by CLEAN_UID, which requires root. When not root, assert the intended pass
# semantics with a non-existent data dir instead (skipped cleanly).
if [[ "$(id -u)" -eq 0 ]]; then
  chown -R "$CLEAN_UID:$CLEAN_UID" "$CLEAN_DIR"
  run_check "$CLEAN_UID" "$CLEAN_DIR"
  if [[ "$OUT_RC" -eq 0 ]] && grep -q "is owned by it" "$OUT_FILE"; then
    pass "e) a clean system account passes"
  else
    fail "e) a clean system account should pass (got $OUT_RC)"
  fi
else
  # Non-root: a data dir that does not exist is not descended into, so a valid
  # account passes. This is the same code path reached on a fresh host.
  run_check "$CLEAN_UID" "$WORKDIR/hdata_absent"
  if [[ "$OUT_RC" -eq 0 ]] && grep -q "is not present yet" "$OUT_FILE"; then
    pass "e) a clean system account passes (no data dir; chown skipped, not root)"
  else
    fail "e) a clean system account should pass (got $OUT_RC)"
  fi
fi

# --- f) split layout: the real data dir, never a cwd-relative one (#360) -----
# The app dir (the cwd) holds no hermes_data; the data dir lives elsewhere. The
# old check looked for a relative 'hermes_data', found none and passed. Every
# entry of the real dir is owned by this test's uid, so it is foreign to 12002.
printf 'hermes:x:%s:%s::/nonexistent:/usr/sbin/nologin\n' "$FOREIGN_UID" "$FOREIGN_UID" > "$GETENT_MAP"
SPLIT="$WORKDIR/split"
mkdir -p "$SPLIT/app" "$SPLIT/data/hermes_data/profiles/builder"
printf 'x\n' > "$SPLIT/data/hermes_data/$FOREIGN_NAME"
printf 'HAVEN_DATA_DIR=%s\n' "$SPLIT/data" > "$SPLIT/layout.env"

run_split "$FOREIGN_UID" "$SPLIT/app" HAVEN_ENV_FILE="$SPLIT/layout.env"
if [[ "$OUT_RC" -ne 0 ]] && grep -qF "$SPLIT/data/hermes_data has 4 entr" "$OUT_FILE" &&
   ! grep -qF "$FOREIGN_NAME" "$OUT_FILE"; then
  pass "f1) split layout resolved through haven-env.sh reads the real dir (count only)"
else
  fail "f1) split layout should refuse on the real dir's foreign entries (got $OUT_RC)"
fi

run_split "$FOREIGN_UID" "$SPLIT/app" HAVEN_HERMES_DATA_DIR="$SPLIT/data/hermes_data" \
  HAVEN_ENV_FILE="$WORKDIR/no-such.env"
if [[ "$OUT_RC" -ne 0 ]] && grep -qF "$SPLIT/data/hermes_data has 4 entr" "$OUT_FILE"; then
  pass "f2) an exported HAVEN_HERMES_DATA_DIR (install.sh) is the dir checked"
else
  fail "f2) the exported HAVEN_HERMES_DATA_DIR should be checked (got $OUT_RC)"
fi

# A relative path is refused outright, whatever the cwd holds.
run_check "$FOREIGN_UID" "hermes_data"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "relative" "$OUT_FILE"; then
  pass "f3) a relative HERMES_DATA_DIR is refused"
else
  fail "f3) a relative HERMES_DATA_DIR should be refused (got $OUT_RC)"
fi

printf 'HAVEN_DATA_DIR=relative/data\n' > "$SPLIT/bad.env"
run_split "$FOREIGN_UID" "$SPLIT/app" HAVEN_ENV_FILE="$SPLIT/bad.env"
if [[ "$OUT_RC" -ne 0 ]] && grep -q "Could not resolve HAVEN_HERMES_DATA_DIR" "$OUT_FILE"; then
  pass "f4) a haven-env.sh refusal is a refusal"
else
  fail "f4) a haven-env.sh refusal should refuse (got $OUT_RC)"
fi

# --- g) the secret-guard rule on a split layout (needs root ownership) -------
# Builds hermes_data owned by GUARD_UID, plus the legacy root-owned 0755 guard
# directory and file in two profiles. Runs as root, under passwordless sudo, or
# as root of an unprivileged user namespace (subordinate ids map 12004).
GUARD_UID="12004"
printf 'hermes:x:%s:%s::/nonexistent:/usr/sbin/nologin\n' "$GUARD_UID" "$GUARD_UID" > "$GETENT_MAP"
ROOT_CASE="$WORKDIR/root-case.sh"
cat > "$ROOT_CASE" <<'EOF'
#!/usr/bin/env bash
# root-case.sh CHECK WORKDIR UID VARIANT -- build, check, clean up. Writes the
# check's exit code and output to WORKDIR/root.rc and WORKDIR/root.out.
set -u
check="$1" work="$2" uid="$3" variant="$4"
base="$work/rsplit"; data="$base/data/hermes_data"
rm -rf -- "$base"
mkdir -p "$base/app" "$data/profiles/builder/agent-hooks" \
         "$data/profiles/reviewer/agent-hooks" "$data/kanban"
printf 'x\n' > "$data/kanban/board.db"
printf 'x\n' > "$data/profiles/builder/config.yaml"
printf 'HAVEN_DATA_DIR=%s\n' "$base/data" > "$base/layout.env"
chown -R "$uid:$uid" "$base/data"
for p in builder reviewer; do
  printf 'x\n' > "$data/profiles/$p/agent-hooks/secret-guard.py"
  chown 0:0 "$data/profiles/$p/agent-hooks" "$data/profiles/$p/agent-hooks/secret-guard.py"
  chmod 0755 "$data/profiles/$p/agent-hooks" "$data/profiles/$p/agent-hooks/secret-guard.py"
done
case "$variant" in
  clean) ;;
  extra-root) printf 'x\n' > "$data/profiles/builder/agent-hooks/other.py"
              chown 0:0 "$data/profiles/builder/agent-hooks/other.py" ;;
  guard-mode) chmod 0644 "$data/profiles/reviewer/agent-hooks/secret-guard.py" ;;
  other-uid)  chown 1000:1000 "$data/kanban/board.db" ;;
esac
( cd "$base/app" && env -i \
    PATH="$work/stub:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    HOME="$work" HAVEN_UID="$uid" HAVEN_ENV_FILE="$base/layout.env" \
    HAVEN_ENV_FILE_FALLBACK="$work/no-such-layout.env" \
    LOGIN_DEFS="$work/login.defs" GETENT_MAP="$work/getent.map" \
    "$check" ) > "$work/root.out" 2>&1
echo $? > "$work/root.rc"
chown -R "$(stat -c %u "$work"):$(stat -c %g "$work")" "$work/root.out" "$work/root.rc" 2>/dev/null
rm -rf -- "$base"
EOF
chmod +x "$ROOT_CASE"

ROOT_RUN=()
# shellcheck disable=SC2016  # the probe is expanded by the inner shell
if [[ "$(id -u)" -eq 0 ]]; then
  ROOT_RUN=(bash)
elif sudo -n true 2>/dev/null; then
  ROOT_RUN=(sudo -n bash)
elif unshare --map-auto --map-root-user bash -c \
       'd="$(mktemp -d)" && touch "$d/f" && chown 12004 "$d/f"; rc=$?; rm -rf "$d"; exit $rc' \
       >/dev/null 2>&1; then
  ROOT_RUN=(unshare --map-auto --map-root-user bash)
fi

# root_case <variant> -- run one variant; result in OUT_RC and OUT_FILE.
root_case() {
  rm -f -- "$WORKDIR/root.rc" "$WORKDIR/root.out"
  "${ROOT_RUN[@]}" "$ROOT_CASE" "$CHECK" "$WORKDIR" "$GUARD_UID" "$1"
  OUT_RC="$(cat "$WORKDIR/root.rc" 2>/dev/null || echo 99)"
  cp "$WORKDIR/root.out" "$OUT_FILE" 2>/dev/null || : > "$OUT_FILE"
}

if (( ${#ROOT_RUN[@]} == 0 )); then
  printf 'SKIP: g) secret-guard rule cases need root, passwordless sudo or a user namespace (NOT RUN)\n'
else
  root_case clean
  if [[ "$OUT_RC" -eq 0 ]] && grep -qF "rsplit/data/hermes_data is owned by it (4 legacy" "$OUT_FILE"; then
    pass "g1) split layout passes with only the 4 guard entries foreign"
  else
    fail "g1) only the guard entries foreign should pass (got $OUT_RC)"
  fi
  root_case extra-root
  if [[ "$OUT_RC" -ne 0 ]] && grep -q "has 1 entr" "$OUT_FILE" && ! grep -q "other.py" "$OUT_FILE"; then
    pass "g2) another root-owned entry beside the guard refuses (count only)"
  else
    fail "g2) a root-owned non-guard entry should refuse with count 1 (got $OUT_RC)"
  fi
  root_case guard-mode
  if [[ "$OUT_RC" -ne 0 ]] && grep -q "has 1 entr" "$OUT_FILE"; then
    pass "g3) a root-owned guard file that is not 0755 refuses"
  else
    fail "g3) a guard file with the wrong mode should refuse (got $OUT_RC)"
  fi
  root_case other-uid
  if [[ "$OUT_RC" -ne 0 ]] && grep -q "has 1 entr" "$OUT_FILE"; then
    pass "g4) an entry owned by another non-root uid refuses"
  else
    fail "g4) an entry owned by another uid should refuse (got $OUT_RC)"
  fi
fi

# --- h) the preflight and doctor.sh apply the same rule ----------------------
fn_body() { sed -n '/^hermes_data_ownership_counts() {/,/^}/p' "$1"; }
LIB_FN="$(fn_body "$SCRIPT_DIR/lib/hermes-data-ownership.sh")"
if [[ -n "$LIB_FN" && "$LIB_FN" == "$(fn_body "$SCRIPT_DIR/../doctor.sh")" ]]; then
  : > "$OUT_FILE"
  pass "h) lib/hermes-data-ownership.sh matches doctor.sh's hermes_data_ownership_counts"
else
  : > "$OUT_FILE"
  fail "h) lib/hermes-data-ownership.sh and doctor.sh disagree on hermes_data_ownership_counts"
fi

if [[ "$failures" -ne 0 ]]; then
  echo "FAILURES: $failures" >&2
  exit 1
fi
echo "All fixture cases passed."
exit 0
