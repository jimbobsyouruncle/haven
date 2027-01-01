#!/usr/bin/env bash
# Run the repository's offline pre-push checks in one command.
#
# WHY THIS EXISTS
#   PR #139 reached an open pull request with a repo-gate finding. The builder
#   had run ShellCheck, Semgrep and `bash -n` by hand, which is a DIFFERENT set
#   of checks from the ones the repository owns. This runner is the single
#   documented local entry point for the offline checks CI also runs.
#
# HOW IT WORKS
#   It calls each check directly. It does not read workflow files, parse step
#   bodies or classify step names, so renaming or reordering a workflow step
#   cannot break it. The check bodies that used to live inline in validate.yml
#   are in scripts/check-repo-static.sh, which CI and this runner both call.
#
#   When you add an offline check to validate.yml or agent-context.yml, add it
#   to the GATES below too. Checks that need docker, sudo, network installs or
#   CI event metadata stay CI-only (listed at the end of this header).
#
# LOCAL GATES (each runs from the root; a failure never stops the run early)
#   Shell syntax check            scripts/check-repo-static.sh shell-syntax
#   Python syntax check           scripts/check-repo-static.sh python-syntax
#   Component selection tests     scripts/test-ci-components.py
#   PR update train tests         scripts/test-pr-update-train.py (needs jq)
#   Identity inventory tests      docs/haven/identity/test_inventory.py
#   Generated pipe in sync        openwebui/build_pipe.py --check
#   Private Backups socket tests  status/test_backup_socket.py
#   GPU pod wake-readiness tests  status/test_pod_probe.py
#   Desired-state deploy tests    scripts/test-deploy-host.py
#   Status hub URL tests          status/test_hub_urls.py
#   Proxy allowlist               scripts/check-repo-static.sh proxy-allowlist
#   secure_headers coverage       scripts/check-repo-static.sh secure-headers
#   Hermes gateway autostart pin  scripts/check-repo-static.sh hermes-autostart
#   WebUI /opt agent pin          scripts/check-repo-static.sh webui-pin
#   Matrix server files           scripts/check-repo-static.sh matrix-server
#   Kanidm login server           scripts/test-kanidm.py (offline; CI adds --real)
#   No tracked secrets            scripts/check-repo-static.sh no-tracked-secrets
#   No display-masked literals    scripts/check-no-masked-literals.sh
#   IP literals (warn only)       scripts/check-no-ip-literals.sh
#   Agent-context maps fresh      scripts/check-agent-context.sh GENERATOR
#
# CI-ONLY (run by sast-checks.yml / validate.yml / agent-context.yml, not here)
#   ShellCheck, Semgrep and CodeQL (sast-checks.yml); run ShellCheck and
#     Semgrep by hand as openhands/AGENTS.md describes.
#   The scripts/test-*.sh fixture suites in validate.yml and agent-context.yml;
#     run an affected suite directly, e.g. `bash scripts/test-backup.sh`.
#   Pipe behavioural tests and Auth service tests (pip installs httpx and the auth pins).
#   Canvas retirement firewall case (sudo unshare --net).
#   Validate rendered Caddyfiles with real Caddy, Compose schema check and
#     Validate status/Caddyfile parses (docker).
#   Component selection and PR checkout verification (CI event metadata).
#
# USAGE
#   bash scripts/ci-parity.sh [--root DIR] [--generator PATH]
#
#   --root DIR        run the checks against the git work tree at DIR
#                     (default: .). Used by scripts/test-ci-parity.sh to point
#                     at a throwaway fixture tree. The checks are the ones
#                     tracked in DIR, run from DIR.
#   --generator PATH  the pinned agent-context generate.py. Resolution order:
#                     this flag, HAVEN_AGENT_CONTEXT_GENERATOR, then
#                     <root>/.shared-actions/agent-context/generate.py (the
#                     checkout path agent-context.yml uses). The generator is
#                     NEVER fetched from the network.
#
# PREREQUISITES: git, bash, python3, and the pinned agent-context generator.
# Clone it outside the tree, at the ref agent-context.yml pins:
#   git clone https://github.com/jimbobsyouruncle/shared-actions /tmp/shared-actions
#   git -C /tmp/shared-actions checkout 3156ad16725e149a9baebeb71862a8d1d341418c
#   bash scripts/ci-parity.sh --generator /tmp/shared-actions/agent-context/generate.py
#
# EXIT CODES
#   0  every local gate passed
#   1  at least one gate failed (each failure is named)
#   2  usage error or a missing prerequisite (tool, generator, work tree)
set -Eeuo pipefail

SHARED_CHECKOUT_REL=".shared-actions/agent-context/generate.py"

usage() {
  cat >&2 <<'EOF'
usage: bash scripts/ci-parity.sh [--root DIR] [--generator PATH]

  --root DIR        git work tree to check (default: .)
  --generator PATH  pinned agent-context generate.py
EOF
}

ROOT="."
GENERATOR=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --root)
      if [ "$#" -lt 2 ]; then
        usage
        exit 2
      fi
      ROOT="$2"
      shift 2
      ;;
    --root=*)
      ROOT="${1#*=}"
      shift
      ;;
    --generator)
      if [ "$#" -lt 2 ]; then
        usage
        exit 2
      fi
      GENERATOR="$2"
      shift 2
      ;;
    --generator=*)
      GENERATOR="${1#*=}"
      shift
      ;;
    --full)
      echo "error: --full was removed. CI runs the scripts/test-*.sh fixture" >&2
      echo "suites; run an affected suite directly, e.g. bash scripts/test-backup.sh" >&2
      usage
      exit 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if [ ! -d "$ROOT" ]; then
  echo "error: root directory not found: $ROOT" >&2
  exit 2
fi

ROOT_ABS="$(cd "$ROOT" && pwd)"

if ! git -C "$ROOT_ABS" rev-parse --git-dir >/dev/null 2>&1; then
  echo "error: not a git work tree: $ROOT_ABS" >&2
  echo "The repo gates read tracked files, so they need a real work tree." >&2
  exit 2
fi

for tool in git bash python3; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "error: missing prerequisite: $tool is not on PATH" >&2
    exit 2
  fi
done

# Transitional installed-process alias; unequal values refuse before action.
if [[ -v HAVEN_AGENT_CONTEXT_GENERATOR && -v HYBRID_AI_AGENT_CONTEXT_GENERATOR &&
      "$HAVEN_AGENT_CONTEXT_GENERATOR" != "$HYBRID_AI_AGENT_CONTEXT_GENERATOR" ]]; then
  printf 'haven-env: conflicting aliases for HAVEN_AGENT_CONTEXT_GENERATOR\n' >&2
  exit 2
fi
HAVEN_AGENT_CONTEXT_GENERATOR="${HAVEN_AGENT_CONTEXT_GENERATOR-${HYBRID_AI_AGENT_CONTEXT_GENERATOR-}}"
if [ -z "$GENERATOR" ] && [ -n "${HAVEN_AGENT_CONTEXT_GENERATOR:-}" ]; then
  GENERATOR="$HAVEN_AGENT_CONTEXT_GENERATOR"
fi
if [ -z "$GENERATOR" ] && [ -f "$ROOT_ABS/$SHARED_CHECKOUT_REL" ]; then
  GENERATOR="$ROOT_ABS/$SHARED_CHECKOUT_REL"
fi
if [ -z "$GENERATOR" ] || [ ! -f "$GENERATOR" ]; then
  echo "error: missing prerequisite: agent-context generator not found." >&2
  echo "Pass --generator PATH, set HAVEN_AGENT_CONTEXT_GENERATOR, or check" >&2
  echo "the pinned generator out to $SHARED_CHECKOUT_REL inside the tree." >&2
  echo "Get it with:" >&2
  echo "  git clone https://github.com/jimbobsyouruncle/shared-actions /tmp/shared-actions" >&2
  echo "  git -C /tmp/shared-actions checkout 3156ad16725e149a9baebeb71862a8d1d341418c" >&2
  exit 2
fi
GENERATOR_ABS="$(cd "$(dirname "$GENERATOR")" && pwd)/$(basename "$GENERATOR")"

PYCACHE_DIR="$(mktemp -d)"
trap 'rm -rf "${PYCACHE_DIR:-}"' EXIT
export PYTHONPYCACHEPREFIX="$PYCACHE_DIR"

GATE_FAILURES=0
GATE_COUNT=0

# run_gate LABEL COMMAND [ARGS...]: run one check from the root and record its
# status. A failure is counted, never discarded, and never stops the run, so
# one invocation reports every failure. Only GATE_FAILURES decides the exit.
run_gate() {
  local label="$1" rc=0
  shift
  echo "==> GATE: $label ($*)"
  ( cd "$ROOT_ABS" && "$@" ) || rc=$?
  GATE_COUNT=$((GATE_COUNT + 1))
  if [ "$rc" -ne 0 ]; then
    echo "FAIL: gate '$label' exited $rc" >&2
    GATE_FAILURES=$((GATE_FAILURES + 1))
    return 0
  fi
  echo "PASS: gate '$label'"
}

echo "ci-parity: root=$ROOT_ABS"
echo "ci-parity: generator=$GENERATOR_ABS"

STATIC=(bash scripts/check-repo-static.sh)

run_gate "Shell syntax check" "${STATIC[@]}" shell-syntax
run_gate "Python syntax check" "${STATIC[@]}" python-syntax
run_gate "Component selection regression tests" python3 scripts/test-ci-components.py
run_gate "PR update train tests" python3 scripts/test-pr-update-train.py
run_gate "Identity inventory safety tests" python3 docs/haven/identity/test_inventory.py
run_gate "Generated pipe is in sync with its sources" python3 openwebui/build_pipe.py --check
run_gate "Private Backups socket tests" python3 status/test_backup_socket.py
run_gate "GPU pod wake-readiness tile tests" python3 status/test_pod_probe.py
run_gate "Desired-state deployment tests" python3 scripts/test-deploy-host.py
run_gate "Status hub URL / domain-cutover tests" python3 status/test_hub_urls.py
run_gate "Assert proxy allowlist is intact" "${STATIC[@]}" proxy-allowlist
run_gate "Assert secure_headers coverage" "${STATIC[@]}" secure-headers
run_gate "Assert Hermes gateway autostart is pinned" "${STATIC[@]}" hermes-autostart
run_gate "Assert the WebUI is pinned to the /opt agent" "${STATIC[@]}" webui-pin
run_gate "Matrix server file tests" "${STATIC[@]}" matrix-server
run_gate "Kanidm login server tests" python3 -B scripts/test-kanidm.py
run_gate "Assert no secrets are tracked" "${STATIC[@]}" no-tracked-secrets
run_gate "Assert no display-masked literals" bash scripts/check-no-masked-literals.sh
run_gate "Report IP literals (warn only)" bash scripts/check-no-ip-literals.sh
run_gate "Check the maps are fresh" bash scripts/check-agent-context.sh "$GENERATOR_ABS"

echo "ci-parity: ran $GATE_COUNT gate(s), $GATE_FAILURES failure(s)"

if [ "$GATE_FAILURES" -ne 0 ]; then
  echo "FAIL: $GATE_FAILURES gate(s) failed; CI would reject this tree." >&2
  exit 1
fi

echo "OK: every local gate passed. CI-only checks are listed in this script's header."
exit 0
