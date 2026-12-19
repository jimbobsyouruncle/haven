#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-workspace-git-acl.sh
# PURPOSE (plain English):
#   Offline fixture tests for install.sh's grant_workspace_git_acl: the ACL
#   that keeps the agent workspace .git writable by the runtime uid that runs
#   workspace git (#383). The function is taken from install.sh itself, so the
#   test cannot drift from the shipped code.
#
#   Any account:
#     (1) a non-numeric uid is refused and changes nothing;
#     (2) uid 0 (also written 00) is skipped and changes nothing;
#     (3) a .git that is a symlink is refused, and its target is untouched;
#     (4) a missing .git is refused;
#     (5) a real .git gets the access and default entries, and the workspace
#         outside .git gets no entry.
#   Root only (CI runs it with sudo -n; otherwise these are reported SKIPPED):
#     (6) before the grant, the runtime uid cannot write an object directory
#         the sandbox uid made under the existing default ACL, nor a root-owned
#         0775 one (the Jarvis case): the negative control;
#     (7) after the grant it can write both;
#     (8) an object directory the sandbox uid makes after the grant is
#         writable by the runtime uid through the inherited default ACL.
#
# USAGE:
#   bash scripts/test-workspace-git-acl.sh [path-to-install.sh]
#   sudo -n bash scripts/test-workspace-git-acl.sh     (adds cases 6-8)
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL="${1:-$SCRIPT_DIR/../install.sh}"
[[ -f "$INSTALL" ]] || { echo "FAIL: install.sh not found: $INSTALL" >&2; exit 2; }
for t in setfacl getfacl awk mktemp; do
  command -v "$t" >/dev/null 2>&1 || { echo "FAIL: ${t} is required" >&2; exit 2; }
done

PASS=0
FAILURES=0
SKIPPED=0
pass() { PASS=$((PASS + 1)); echo "PASS: $1"; }
fail() { echo "FAIL: $1" >&2; FAILURES=$((FAILURES + 1)); }

# Synthetic uids, chosen to be unused on a build host.
SANDBOX_UID=61001
RUNTIME_UID=61999

WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

# install.sh's output helpers, as the extracted function calls them.
log()  { echo "log: $*"; }
warn() { echo "warn: $*"; }

FN="$WORK/fn.sh"
awk '/^grant_workspace_git_acl\(\) \{/ {p=1} p {print} p && /^\}$/ {exit}' "$INSTALL" > "$FN"
if ! grep -q 'setfacl -R -P -d -m' "$FN"; then
  warn "grant_workspace_git_acl not found in $INSTALL"
  exit 2
fi
log "testing grant_workspace_git_acl from $INSTALL"
# shellcheck source=/dev/null
source "$FN"

has_entry() { # <path> <pattern>
  grep -qx -- "$2" < <(getfacl -p --omit-header -- "$1" 2>/dev/null)
}
new_ws() { # <name> -> path of a fresh workspace with .git/objects
  local ws="$WORK/$1"
  mkdir -p "$ws/.git/objects" "$ws/project"
  echo "$ws"
}

echo "== workspace .git ACL tests =="

# (1) non-numeric uid
WS="$(new_ws nonnum)"
if out="$(grant_workspace_git_acl "$WS" "haven" 2>&1)"; then
  fail "(1) a non-numeric uid was accepted"
elif [[ "$out" == *"not numeric"* ]] && ! grep -q '^user:[0-9]' < <(getfacl -p --omit-header -R "$WS"); then
  pass "(1) a non-numeric uid is refused and nothing changes"
else
  fail "(1) unexpected result: $out"
fi
if grant_workspace_git_acl "$WS" "" >/dev/null 2>&1; then
  fail "(1b) an empty uid was accepted"
else
  pass "(1b) an empty uid is refused"
fi

# (2) uid 0
WS="$(new_ws root)"
rc=0; grant_workspace_git_acl "$WS" 0 >/dev/null 2>&1 || rc=$?
rc2=0; grant_workspace_git_acl "$WS" 00 >/dev/null 2>&1 || rc2=$?
if (( rc == 0 && rc2 == 0 )) && ! grep -q '^user:[0-9]' < <(getfacl -p --omit-header -R "$WS"); then
  pass "(2) uid 0 (and 00) is skipped and nothing changes"
else
  fail "(2) uid 0: rc=${rc}/${rc2} or an ACL entry was added"
fi

# (3) .git is a symlink
WS="$WORK/symlink"
mkdir -p "$WS" "$WORK/elsewhere/objects"
ln -s "$WORK/elsewhere" "$WS/.git"
if grant_workspace_git_acl "$WS" "$RUNTIME_UID" >/dev/null 2>&1; then
  fail "(3) a symlinked .git was accepted"
elif grep -q "user:${RUNTIME_UID}" < <(getfacl -p --omit-header -R "$WORK/elsewhere"); then
  fail "(3) the symlink target received an ACL entry"
else
  pass "(3) a symlinked .git is refused and its target is untouched"
fi

# (4) missing .git
WS="$WORK/nogit"; mkdir -p "$WS"
if grant_workspace_git_acl "$WS" "$RUNTIME_UID" >/dev/null 2>&1; then
  fail "(4) a missing .git was accepted"
else
  pass "(4) a missing .git is refused"
fi

# (5) real .git: access + default entries on .git only. setfacl may name any
# uid on a file its caller owns, so this runs unprivileged.
WS="$(new_ws real)"
mkdir -p "$WS/.git/objects/ab"; : > "$WS/.git/objects/ab/obj"; : > "$WS/.git/HEAD"
if grant_workspace_git_acl "$WS" "$RUNTIME_UID" >/dev/null 2>&1 \
   && has_entry "$WS/.git" "user:${RUNTIME_UID}:rwx" \
   && has_entry "$WS/.git" "default:user:${RUNTIME_UID}:rwx" \
   && has_entry "$WS/.git/objects/ab" "user:${RUNTIME_UID}:rwx" \
   && has_entry "$WS/.git/objects/ab" "default:user:${RUNTIME_UID}:rwx" \
   && has_entry "$WS/.git/HEAD" "user:${RUNTIME_UID}:rwx"; then
  pass "(5) .git and everything below it carry the runtime uid entries"
else
  fail "(5) runtime uid entries missing under .git"
fi
if grep -q "user:${RUNTIME_UID}" < <(getfacl -p --omit-header "$WS" "$WS/project"); then
  fail "(5b) the grant reached outside .git"
else
  pass "(5b) nothing outside .git is granted"
fi

# --- (6)-(8): two real uids, root only ------------------------------------
as_uid() { # <uid> <command...>
  setpriv --reuid="$1" --regid="$1" --clear-groups -- "${@:2}"
}
if (( EUID != 0 )) || ! command -v setpriv >/dev/null 2>&1; then
  echo "SKIPPED: (6)-(8) need root and setpriv (CI runs this file with sudo -n)."
  SKIPPED=3
else
  WS="$WORK/jarvis"
  chmod 0755 "$WORK"
  mkdir -p "$WS/.git/objects"
  chown -R "${RUNTIME_UID}:${RUNTIME_UID}" "$WS"
  chmod -R 0755 "$WS"
  # The existing install.sh grant for the sandbox uid, over the whole workspace.
  setfacl -R -m "u:${SANDBOX_UID}:rwx" "$WS"
  setfacl -R -d -m "u:${SANDBOX_UID}:rwx" "$WS"
  as_uid "$SANDBOX_UID" mkdir "$WS/.git/objects/b6"
  as_uid "$SANDBOX_UID" chmod 0755 "$WS/.git/objects/b6"   # as git leaves it under umask 022
  mkdir "$WS/.git/objects/65"; chmod 0775 "$WS/.git/objects/65"   # root:root 0775, as seen on Jarvis
  owner_b6="$(stat -c %u "$WS/.git/objects/b6")"

  if [[ "$owner_b6" == "$SANDBOX_UID" ]] \
     && ! as_uid "$RUNTIME_UID" touch "$WS/.git/objects/b6/x" 2>/dev/null \
     && ! as_uid "$RUNTIME_UID" touch "$WS/.git/objects/65/x" 2>/dev/null; then
    pass "(6) before the grant the runtime uid cannot write sandbox- or root-owned object dirs"
  else
    fail "(6) negative control did not hold (owner ${owner_b6})"
  fi

  if grant_workspace_git_acl "$WS" "$RUNTIME_UID" >/dev/null 2>&1 \
     && as_uid "$RUNTIME_UID" touch "$WS/.git/objects/b6/x" \
     && as_uid "$RUNTIME_UID" touch "$WS/.git/objects/65/x"; then
    pass "(7) after the grant the runtime uid writes sandbox- and root-owned object dirs"
  else
    fail "(7) the runtime uid still cannot write an existing object dir"
  fi

  as_uid "$SANDBOX_UID" mkdir "$WS/.git/objects/0c"
  if as_uid "$RUNTIME_UID" touch "$WS/.git/objects/0c/x"; then
    pass "(8) a new sandbox object dir inherits the runtime uid entry"
  else
    fail "(8) a new sandbox object dir is not writable by the runtime uid"
  fi
fi

echo "---"
if (( FAILURES != 0 )); then
  echo "FAILURES: ${FAILURES}" >&2
  exit 1
fi
echo "All workspace .git ACL assertions passed (${PASS}; skipped ${SKIPPED})."
exit 0
