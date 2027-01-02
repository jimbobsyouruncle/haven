#!/usr/bin/env bash
# Offline static repository checks shared by CI and the local pre-push runner.
#
# validate.yml calls one check per step (keeping each step's name and its
# component-selection condition); scripts/ci-parity.sh calls every check. The
# check bodies live here, once, so CI and the local runner cannot diverge and
# neither has to read workflow text.
#
# Usage:
#   bash scripts/check-repo-static.sh CHECK [CHECK ...]
#   bash scripts/check-repo-static.sh all
#
# Checks (run from the repository root; they read tracked files only):
#   shell-syntax        bash -n over every tracked *.sh; no comment that switches
#                       a ShellCheck finding off, in any file the ShellCheck job
#                       lints (#706)
#   python-syntax       py_compile over every tracked *.py
#   proxy-allowlist     sensitive status/Caddyfile routes keep trusted_only;
#                       the friendly aliases exist and redirect
#   secure-headers      the (secure_headers) snippet is intact and imported by
#                       every site and handle; trusted_proxies stays absent
#   hermes-autostart    hermes/Dockerfile pins the gateway to the default profile
#   webui-pin           hermes/Dockerfile pins the WebUI to the /opt agent,
#                       fails closed, installs shellcheck, disables runtime
#                       dependency installs, runs the dependency guard and
#                       verifies the [all] extra at build; their offline
#                       fixtures (hermes/test_dependency_guard.py,
#                       hermes/test_verify_pinned_extras.py,
#                       hermes/test_webui_agent_guard.py,
#                       hermes/test_matrix_lock.py,
#                       hermes/test_matrix_guard.py) must pass; the WebUI
#                       agent guard patch (#401) is copied and applied; the
#                       managed secret-guard layer (#365) is copied, installed
#                       root-owned and checked as the runtime uid at build
#   matrix-server       the Matrix server's module, config and Compose overlay
#                       pass their offline tests (matrix/test_matrix.py, #629)
#   no-tracked-secrets  .env, local data, backup credentials and staging are
#                       not tracked
#
# Every requested check runs even after a failure, and each failure is named.
# Exit 0 when all pass, 1 when any fails, 2 on a usage error.
set -Eeuo pipefail

CHECKS=(
  shell-syntax
  python-syntax
  proxy-allowlist
  secure-headers
  hermes-autostart
  webui-pin
  matrix-server
  no-tracked-secrets
)

usage() {
  echo "usage: bash scripts/check-repo-static.sh CHECK [CHECK ...] | all" >&2
  echo "checks: ${CHECKS[*]}" >&2
}

check_shell_syntax() {
  # "bash -n" parses a script without running it. Every shell script in the
  # repo is found rather than listed, so new files are covered automatically.
  local fail=0 f
  while IFS= read -r f; do
    bash -n "$f" || fail=1
  done < <(git ls-files '*.sh')
  check_shellcheck_exceptions || fail=1
  return "$fail"
}

# A comment that switches a ShellCheck finding off, or hides a sourced file from
# it. Written so that it does not match its own text.
EXCEPTION_PATTERN="#[[:space:]]*shellcheck[[:space:]](.*[[:space:]])?(disable=|source=[\"']?/dev/null)"

# The file names and first lines that the ShellCheck job in sast-checks.yml lints.
is_shell_file() {
  [[ -f "$1" ]] || return 1
  case "$1" in
    *.sh|*.bash|*.ksh|*.zsh|*.shlib|*bashrc|*profile|*.bash_*|*zshrc|*zlogin|*zlogout|*zsenv) return 0 ;;
  esac
  [[ "${1##*/}" != *.* ]] && grep -aEq '^#! */[^ ]*/(env *)?[abk]*sh' < <(head -n1 -- "$1")
}

check_shellcheck_exceptions() {
  local fail=0 seen=0 f rc m='#' w=shellcheck sample
  # Prove the pattern first: one that matched nothing would pass every tree.
  for sample in "$m $w disable=SC2086" "$m$w disable=SC2086,SC2016" \
      "  $m   $w"$'\t'"disable=all" "true  $m $w disable=SC2034 $m reason" \
      "$m $w source=lib.sh disable=SC1090" "$m $w source=/dev/null" \
      ". x  $m $w source=\"/dev/null\""; do
    if ! grep -Eq -- "$EXCEPTION_PATTERN" <<< "$sample"; then
      echo "::error::The ShellCheck exception pattern misses: ${sample}"
      fail=1
    fi
  done
  while IFS= read -r -d '' f; do
    is_shell_file "$f" || continue
    seen=1
    rc=0
    grep -aHnE -- "$EXCEPTION_PATTERN" "$f" || rc=$?
    # 1 is "no match"; a match or a read error fails.
    if (( rc != 1 )); then fail=1; fi
  done < <(git ls-files -z)
  if (( ! seen )); then
    echo "::error::No tracked shell file was found to check for ShellCheck exceptions."
    fail=1
  elif (( fail )); then
    echo "::error::Fix the code so ShellCheck does not flag it, instead of switching the finding off."
  fi
  return "$fail"
}

check_python_syntax() {
  # status/app.py is bind-mounted straight into the container with no build
  # step, so a syntax error there would otherwise ship undetected.
  local fail=0 f
  while IFS= read -r f; do
    python3 -m py_compile "$f" || fail=1
  done < <(git ls-files '*.py')
  return "$fail"
}

check_proxy_allowlist() {
  python3 - <<'EOF'
import re, sys
cfg = open('status/Caddyfile').read()
must_protect = {'/hub*', '/status*', '/ollama/*'}
must_redirect = {'/openwebui*', '/chat*'}
found = {}
for m in re.finditer(r'handle(?:_path)?\s+(\S+)\s*\{(.*?)\n\t\}', cfg, re.S):
    found[m.group(1)] = m.group(2)
missing = [r for r in must_protect if 'trusted_only' not in found.get(r, '')]
if missing:
    print(f"::error::Routes missing the IP allowlist: {missing}")
    sys.exit(1)
absent = [r for r in must_redirect if r not in found]
if absent:
    print(f"::error::Friendly alias routes missing: {absent}")
    sys.exit(1)
no_redir = [r for r in must_redirect if 'redir' not in found[r]]
if no_redir:
    print(f"::error::Friendly alias routes do not redirect: {no_redir}")
    sys.exit(1)
print(f"All sensitive routes protected: {sorted(must_protect)}")
print(f"All friendly aliases redirect: {sorted(must_redirect)}")
EOF
}

check_secure_headers() {
  python3 - status/Caddyfile <<'EOF'
import re, sys

cfg = open(sys.argv[1]).read()

def blocks(lines, prefix):
    """Yield (header, body_lines) for blocks whose header line starts
    with `prefix` and sits at that indentation level."""
    indent = '\t' * prefix[1]
    start = prefix[0]
    out = []
    i = 0
    while i < len(lines):
        if lines[i].startswith(indent + start) and lines[i].rstrip().endswith('{'):
            j = i + 1
            while j < len(lines) and not lines[j].startswith(indent + '}'):
                j += 1
            out.append((lines[i].strip(), lines[i + 1:j]))
            i = j + 1
        else:
            i += 1
    return out

lines = cfg.splitlines()

expected_header = [
    'header {',
    'X-Content-Type-Options nosniff',
    'X-Frame-Options DENY',
    'Referrer-Policy no-referrer',
    '-Server',
    '}',
]

problems = []

snippets = {h: b for h, b in blocks(lines, ('(', 0))}
if '(secure_headers) {' not in snippets:
    problems.append('(secure_headers) snippet is missing')
else:
    body = [ln.strip() for ln in snippets['(secure_headers) {']]
    if body != expected_header:
        problems.append(
            '(secure_headers) snippet does not contain exactly the four '
            f'expected header operations; found: {body!r}')

if 'trusted_proxies' in cfg:
    problems.append('trusted_proxies must not be present')

def require(where, body, label, snippet):
    if not any(ln.strip() == f'import {snippet}' for ln in body):
        problems.append(f'{where} ({label}) is missing import {snippet}')

sites = blocks(lines, ('http://', 0))
for name, body in sites:
    if 'status.{$LOCAL_DOMAIN}' in name or 'hermes.{$LOCAL_DOMAIN}' in name:
        require(name, body, name, 'secure_headers')

main = [b for h, b in sites if h == 'http://{$LOCAL_DOMAIN} {']
if not main:
    problems.append('http://{$LOCAL_DOMAIN} site block is missing')
else:
    handles = blocks(main[0], ('handle', 1))
    wanted = {'/status*', '/hub*', '/health', '/ollama/*',
              '/openwebui*', '/chat*'}
    seen = set()
    for header, body in handles:
        m = re.match(r'handle(?:_path)?\s+(\S+)\s*\{', header)
        label = m.group(1) if m else 'catch-all handle'
        if m:
            seen.add(m.group(1))
        require('http://{$LOCAL_DOMAIN}', body, label, 'secure_headers')
    missing = sorted(wanted - seen)
    if missing:
        problems.append(f'handles missing from the main site: {missing}')
    if not any(re.match(r'handle\s*\{', h) for h, _ in handles):
        problems.append('catch-all handle is missing')

if problems:
    for p in problems:
        print(f'::error::{p}')
    sys.exit(1)

print('secure_headers snippet is intact.')
print(f'Every site and handle imports secure_headers: {sorted(seen)}')
print('trusted_proxies occurs zero times.')
EOF
}

check_hermes_autostart() {
  # The start command lives only in the image CMD; a bare `hermes gateway run`
  # would be captured by a sticky named profile in the data volume.
  if ! grep -Fq 'hermes -p default gateway run --replace' hermes/Dockerfile; then
    echo "::error::Hermes gateway CMD is not pinned to the default profile. Use: hermes -p default gateway run --replace"
    return 1
  fi
  echo "Hermes gateway autostart is pinned to the default profile."
}

# The Dockerfile needles are literal text, not shell.
check_webui_pin() {
  local fail=0 needle
  for needle in \
    "ENV HERMES_WEBUI_AGENT_DIR=\"\${HERMES_INSTALL_DIR}\"" \
    "ENV HERMES_WEBUI_PYTHON=\"\${HERMES_INSTALL_DIR}/.hermes/venv/bin/python\"" \
    'ENV HERMES_WEBUI_SERVER_CWD="/root/.hermes/webui"' \
    'ENV HERMES_WEBUI_DISABLE_LOCAL_VENV=1' \
    'ENV HERMES_DISABLE_LAZY_INSTALLS=1' \
    'COPY dependency-guard.py /usr/local/lib/haven/hermes-dependency-guard.py' \
    'COPY verify-pinned-extras.py /usr/local/lib/haven/hermes-verify-pinned-extras.py' \
    "/usr/local/lib/haven/hermes-verify-pinned-extras.py \"\${HERMES_INSTALL_DIR}\" all" \
    '-I -B /usr/local/lib/haven/hermes-dependency-guard.py /opt/hermes-agent || exit 1; hermes -p default gateway run' \
    'ENV HERMES_HOME="/root/.hermes"' \
    'ARG HERMES_WEBUI_COMMIT=1e2e4dde6520e5d96bb5b20dfb2f65aa890eeb5e' \
    'COPY patches/webui/0001-haven-agent-guard.patch /tmp/webui-patch/0001-haven-agent-guard.patch' \
    'git -C /app apply /tmp/webui-patch/0001-haven-agent-guard.patch' \
    "grep -q '_haven_install(AIAgent)' /app/api/agent_runtime.py" \
    'COPY patches/0002-haven-managed-scope-dir.patch /tmp/haven-layer/0002-haven-managed-scope-dir.patch' \
    'COPY agent-hooks/secret-guard.py /tmp/haven-layer/secret-guard.py' \
    'COPY managed/config.yaml /tmp/haven-layer/config.yaml' \
    'COPY managed/managed.env /tmp/haven-layer/managed.env' \
    'install -o 0 -g 0 -m 0555 /tmp/haven-layer/secret-guard.py /opt/haven/agent-hooks/secret-guard.py' \
    'install -o 0 -g 0 -m 0644 /tmp/haven-layer/config.yaml /etc/hermes/config.yaml' \
    'install -o 0 -g 0 -m 0644 /tmp/haven-layer/managed.env /etc/hermes/.env' \
    "HERMES_HOME=\"\$home\" hermes -p \"\$profile\" config get hooks.pre_tool_call --json"; do
    if ! grep -Fq -- "$needle" hermes/Dockerfile; then
      echo "::error::hermes/Dockerfile is missing: ${needle}"
      fail=1
    fi
  done
  if ! grep -Fq -- '--skip-agent-install' hermes/Dockerfile; then
    echo "::error::the WebUI CMD does not pass --skip-agent-install (must fail closed instead of auto-installing)"
    fail=1
  fi
  # The apt layer must install shellcheck, not merely name it in a
  # comment: the container has no root at runtime and the apt lists are
  # cleaned, so a dropped package cannot be added back later.
  if ! grep -Fq "shellcheck && \\" hermes/Dockerfile; then
    echo "::error::hermes/Dockerfile does not install shellcheck in its apt package list"
    fail=1
  fi
  # The guard decides whether Hermes starts on data-volume code (#331).
  local fixture
  for fixture in hermes/test_dependency_guard.py hermes/test_verify_pinned_extras.py \
                 hermes/test_webui_agent_guard.py hermes/test_matrix_lock.py hermes/test_matrix_guard.py; do
    if ! python3 -B "$fixture" >/dev/null 2>&1; then
      echo "::error::${fixture} failed; run it for details"
      fail=1
    fi
  done
  return "$fail"
}

check_matrix_server() {
  python3 -B matrix/test_matrix.py || return
  python3 -B scripts/test-matrix-admin.py || return
  python3 -B scripts/test-matrix-cleanup.py || return
  python3 -B scripts/test-matrix-erase.py || return
  python3 -B scripts/test-persona-matrix.py || return
  python3 -B scripts/test-persona-owner.py || return
  python3 -B scripts/test-haven-users.py || return
  bash scripts/test-matrix-server.sh
}

check_no_tracked_secrets() {
  # Last line of defence. If .env or a data folder ever got committed, this
  # stops the build and tells you to clean up git history.
  local tracked
  if git ls-files --error-unmatch .env >/dev/null 2>&1; then
    echo "::error::.env is tracked in git. Remove it from history immediately."
    return 1
  fi
  # Read the list once: `git ls-files | grep -q` can lose a match to SIGPIPE
  # under pipefail.
  tracked="$(git ls-files)"
  if grep -Eq '(^|/)(webui_data|ollama_data)/' <<<"$tracked"; then
    echo "::error::Local database state is tracked in git."
    return 1
  fi
  # Backup credentials and plaintext staging must never be tracked.
  if grep -Eq '(r2\.env|repo-password|\.backup-staging/|\.restore-work/)' <<<"$tracked"; then
    echo "::error::Backup credentials or staged plaintext are tracked in git."
    return 1
  fi
  echo "No secrets or local state tracked."
}

if [ "$#" -eq 0 ]; then
  usage
  exit 2
fi

requested=()
for arg in "$@"; do
  if [ "$arg" = all ]; then
    requested+=("${CHECKS[@]}")
    continue
  fi
  known=0
  for check in "${CHECKS[@]}"; do
    [ "$arg" = "$check" ] && known=1
  done
  if [ "$known" -ne 1 ]; then
    echo "error: unknown check: $arg" >&2
    usage
    exit 2
  fi
  requested+=("$arg")
done

failures=0
for check in "${requested[@]}"; do
  rc=0
  # A subshell keeps one check's state out of the next; the status is recorded,
  # never discarded, and decides the exit code below.
  ( "check_${check//-/_}" ) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "FAIL: check-repo-static $check exited $rc" >&2
    failures=$((failures + 1))
  fi
done

if [ "$failures" -ne 0 ]; then
  exit 1
fi
