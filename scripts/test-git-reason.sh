#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-git-reason.sh
# PURPOSE (plain English):
#   Offline tests for issue #367: a failed git refresh must log WHICH step
#   failed and git's first error line, never a credential.
#
#   1. scripts/lib/git-reason.sh picks the first fatal:/error: line, skips
#      hint: lines, redacts URL userinfo and GitHub-style tokens, strips
#      control characters and caps the length.
#   2. scripts/setup-agent-workspace.sh, run as an ordinary user against a
#      throwaway clone whose .git/objects is read-only, warns with git's
#      "insufficient permission" line and the find hint, and still exits 0.
#   3. scripts/sync-agent-repos.sh names the failing step and reason for a
#      refresh that cannot fast-forward and for a clone that fails, and
#      --check names each skipped, stale or errored row.
#
#   No network: every remote is a bare repository under a temp dir. Fixture
#   credential strings are assembled at runtime from parts.
#
# USAGE:
#   bash scripts/test-git-reason.sh
# ---------------------------------------------------------------------------
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/git-reason.sh
source "${SCRIPT_DIR}/lib/git-reason.sh"

ARCH="$(mktemp -d)"
trap 'chmod -R u+w "$ARCH" 2>/dev/null || true; rm -rf -- "$ARCH"' EXIT

failures=0
pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1"; failures=$(( failures + 1 )); }
expect_eq() {  # name got want
  if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1: got '$2', want '$3'"; fi
}

GITID=(-c user.email=fixture@example.invalid -c user.name=fixture)
SECRET="$(printf 'ghp_%s' 'F4KEFIXTURE0000000000000000')"
USERINFO="x-access-token:${SECRET}"

echo "== Running git-reason tests =="

# --- 1. git_reason ---------------------------------------------------------
expect_eq "reason: first fatal line wins over earlier noise" \
  "$(git_reason $'From somewhere\nhint: try this\nfatal: Not possible to fast-forward, aborting.\nerror: later')" \
  "fatal: Not possible to fast-forward, aborting."
expect_eq "reason: error line kept verbatim" \
  "$(git_reason $'error: insufficient permission for adding an object to repository database .git/objects\nfatal: failed to write object')" \
  "error: insufficient permission for adding an object to repository database .git/objects"
expect_eq "reason: falls back to the first non-hint line" \
  "$(git_reason $'\nhint: nothing\nsomething odd happened\n')" "something odd happened"
expect_eq "reason: empty input" "$(git_reason "")" "no error output"

leak="$(git_reason "fatal: unable to access 'https://${USERINFO}@github.com/o/r.git/': 403 and ${SECRET}")"
if [[ "$leak" == *"$SECRET"* || "$leak" == *"x-access-token"* ]]; then
  fail "reason: credential leaked: $leak"
elif [[ "$leak" == "fatal: unable to access 'https://<redacted>@github.com/o/r.git/': 403 and <redacted>" ]]; then
  pass "reason: URL userinfo and token redacted"
else
  fail "reason: unexpected redaction: $leak"
fi

ctl="$(git_reason "$(printf 'fatal: bad\033[31m red\a')")"
expect_eq "reason: control characters removed" "$ctl" "fatal: bad[31m red"

long="$(git_reason "fatal: $(printf 'a%.0s' {1..400})")"
expect_eq "reason: capped at 200 characters" "${#long}" "200"

# --- 2. setup-agent-workspace.sh: unwritable .git/objects ------------------
if (( EUID == 0 )); then
  echo "SKIP: workspace permission case needs a non-root user (root ignores modes)."
else
  BARE="$ARCH/origin.git"
  git init -q --bare --initial-branch=main "$BARE"
  APP="$ARCH/app"
  git clone -q "file://$BARE" "$APP" 2>/dev/null
  printf 'seed\n' > "$APP/README"
  git -C "$APP" "${GITID[@]}" add -A
  git -C "$APP" "${GITID[@]}" commit -q -m seed
  git -C "$APP" push -q origin HEAD:main
  WS="$ARCH/ws"
  git clone -q "file://$BARE" "$WS" 2>/dev/null
  # New remote commit, so the workspace fetch has objects to write.
  printf 'two\n' >> "$APP/README"
  git -C "$APP" "${GITID[@]}" commit -q -am two
  git -C "$APP" push -q origin HEAD:main
  chmod -R a-w "$WS/.git/objects"

  set +e
  HAVEN_APP_DIR="$APP" HAVEN_ENV_FILE="$ARCH/etc/no.env" \
  HAVEN_ENV_FILE_FALLBACK="$ARCH/etc/no-layout.env" BACKUP_CONF_DIR="$ARCH/etc/backup" \
  OPENHANDS_WORKSPACE="$WS" HOME="$ARCH/home" \
    "$SCRIPT_DIR/setup-agent-workspace.sh" --non-interactive >"$ARCH/ws.out" 2>&1
  rc=$?
  set -e
  chmod -R u+w "$WS/.git/objects"
  if (( rc == 0 )) \
     && grep -q "Fetch failed for ${WS} (fetch: error: insufficient permission" "$ARCH/ws.out" \
     && grep -q "sudo find ${WS}/.git ! -uid $(id -u)" "$ARCH/ws.out" \
     && ! grep -q '^fatal:\|^error:' "$ARCH/ws.out"; then
    pass "workspace: unwritable objects -> one reasoned warning and the find hint, rc 0"
  else
    fail "workspace: expected a reasoned fetch warning, got rc $rc: $(cat "$ARCH/ws.out")"
  fi
fi

# --- 3. sync-agent-repos.sh: step and reason, --check names ----------------
SBASE="$ARCH/bare"; mkdir -p "$SBASE"
mkrepo() {  # name
  git init -q --bare --initial-branch=main "$SBASE/$1.git"
  local w="$ARCH/w-$1"
  git clone -q "file://$SBASE/$1.git" "$w" 2>/dev/null
  printf 'x\n' > "$w/f"
  git -C "$w" "${GITID[@]}" add -A
  git -C "$w" "${GITID[@]}" commit -q -m init
  git -C "$w" push -q origin HEAD:main
}
run_sync() {  # reposdir manifest inventory [args]
  local d="$1" m="$2" i="$3"; shift 3
  set +e
  AGENT_REPOS_DIR="$d" AGENT_REPOS_MANIFEST="$m" AGENT_REPOS_CLONE_BASE="$SBASE" \
  AGENT_REPOS_INVENTORY_FILE="$i" AGENT_REPOS_OWNER=fixtureowner \
  OPENHANDS_WORKSPACE="$ARCH/ws-sync" HOME="$ARCH" \
    "$SCRIPT_DIR/sync-agent-repos.sh" "$@" >"$ARCH/sync.out" 2>&1
  SYNC_RC=$?
  set -e
}

mkrepo div
R="$ARCH/r"; M="$ARCH/m.txt"; INV="$ARCH/inv.md"
mkdir -p "$R"; printf 'fixtureowner/div\n' > "$M"
run_sync "$R" "$M" "$INV"
git -C "$R/div" "${GITID[@]}" commit -q --allow-empty -m local
adv="$ARCH/adv"; git clone -q "file://$SBASE/div.git" "$adv" 2>/dev/null
git -C "$adv" "${GITID[@]}" commit -q --allow-empty -m remote
git -C "$adv" push -q origin HEAD:main
run_sync "$R" "$M" "$INV"
if (( SYNC_RC == 2 )) && grep -q 'Failed to refresh div (main) at merge --ff-only origin/main: fatal: ' "$ARCH/sync.out"; then
  pass "sync: refresh failure names the merge step and git's reason"
else
  fail "sync: expected a step and reason, got rc $SYNC_RC: $(cat "$ARCH/sync.out")"
fi

mkrepo broken
rm -rf "${SBASE:?}/broken.git/objects"/*
R2="$ARCH/r2"; M2="$ARCH/m2.txt"; INV2="$ARCH/inv2.md"
mkdir -p "$R2"; printf 'fixtureowner/broken\n' > "$M2"
run_sync "$R2" "$M2" "$INV2"
if (( SYNC_RC == 2 )) && grep -qE 'Failed to clone broken \(main\): (fatal|error): ' "$ARCH/sync.out"; then
  pass "sync: clone failure names git's reason"
else
  fail "sync: expected a clone reason, got rc $SYNC_RC: $(cat "$ARCH/sync.out")"
fi

run_sync "$R" "$M" "$INV" --check
if (( SYNC_RC == 1 )) && grep -q 'check: div: error' "$ARCH/sync.out"; then
  pass "--check: names the errored repo"
else
  fail "--check: expected 'check: div: error', got rc $SYNC_RC: $(cat "$ARCH/sync.out")"
fi

echo "== done =="
if (( failures != 0 )); then
  echo "$failures case(s) failed."
  exit 1
fi
echo "All cases passed."
