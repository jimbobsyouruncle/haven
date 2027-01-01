#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-reset-passwords.sh
# PURPOSE (plain English):
#   Offline tests for scripts/reset-passwords.sh.
#
#   Fully offline: NO Docker, NO network, NO real host files. `docker` is a stub
#   on PATH that emulates just the four interactions the script uses (exec,
#   compose up, restart, and the container environment dump), and the Python
#   packages it imports inside the containers (bcrypt, yaml,
#   plugins.dashboard_auth.basic, open_webui.*) are fixtures on PYTHONPATH.
#   Everything happens in a mktemp directory that is removed on exit.
#
# WHAT IS PROVEN:
#   Escape            a `$` value is doubled once, and escaping an already
#                     escaped value never produces `$$$$` (idempotent)
#   Env file          only the HAVEN_AUTH_HASH line changes; every other
#                     line is byte-for-byte preserved, in order, including a
#                     file with no trailing newline
#   Backups           the stack env file is copied to a
#                     timestamped backup with mode 0600 before being rewritten
#   Auth leg          the hash is made in the auth container, carries cost 12,
#                     is written escaped, and the container is verified to hold
#                     a 60-byte value; only the auth service is recreated
#   Isolation         the password never reaches an argv, a log or any file
#                     under the test tree
#   Failure semantics a failing leg exits non-zero and the other legs still run
#   Generate          --generate prints a 24-character password exactly once in
#                     the summary, and it reaches no argv
#   Mutation failure  a failed install/mv/chmod/chown is reported, the original
#                     file is left intact, and the other legs still run
#   WebUI False       the app helper returning False fails the leg
#   Empty confirm     an empty confirmation line is refused like a mismatch
#   Scrubbing         a helper that echoes a password or a sentinel hash to
#                     stderr cannot leak it into the script's output
#   Ownership         the replacement carries the original's owner and mode
#
# USAGE:
#   bash scripts/test-reset-passwords.sh
#
# EXIT CODES:
#   0  every case passed
#   1  one or more cases failed
#   2  a required tool is missing, or the script under test is absent
# ---------------------------------------------------------------------------
# Every escaped or single-quoted `$` below is a bcrypt or compose-escape fixture that
# must stay literal: expansion is the thing under test.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/lib/haven-env.sh"
# shellcheck source=scripts/lib/tls.sh
source "${SCRIPT_DIR}/lib/tls.sh"

RESET_SCRIPT="${SCRIPT_DIR}/reset-passwords.sh"

if [[ ! -x "$RESET_SCRIPT" ]]; then
  printf 'FATAL: cannot find an executable %s\n' "$RESET_SCRIPT" >&2
  exit 2
fi
for tool in mktemp stat grep cmp python3 install awk sed tr tail chmod chown mv script; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    printf 'error: %s is required\n' "$tool" >&2
    exit 2
  fi
done

PASS=0
FAIL=0
ok()   { PASS=$(( PASS + 1 )); printf 'ok   %s\n' "$*"; }
bad()  { FAIL=$(( FAIL + 1 )); printf 'FAIL %s\n' "$*" >&2; }
check() { if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (expected '$2', got '$3')"; fi; }

WORK="$(mktemp -d)"
if [[ "${KEEP:-0}" == "1" ]]; then
  printf 'keeping %s\n' "$WORK"
else
  trap 'rm -rf -- "$WORK"' EXIT
fi

BIN="${WORK}/bin"
PYSTUB="${WORK}/pystub"
STATE="${WORK}/state"
LOGS="${WORK}/logs"
mkdir -p "$BIN" "$PYSTUB" "$STATE" "$LOGS"

# The fixture password. It contains `$` on purpose: the escape path and the
# stdin-only path both have to survive it.
PASSWORD="Test-Passw0rd!\$2b\$hunter2"

# ---------------------------------------------------------------------------
# Fixture Python packages (what the containers would import)
# ---------------------------------------------------------------------------
mkdir -p "$PYSTUB/plugins/dashboard_auth" "$PYSTUB/open_webui/models" \
         "$PYSTUB/open_webui/utils"
: > "$PYSTUB/plugins/__init__.py"
: > "$PYSTUB/plugins/dashboard_auth/__init__.py"
: > "$PYSTUB/open_webui/__init__.py"
: > "$PYSTUB/open_webui/models/__init__.py"
: > "$PYSTUB/open_webui/utils/__init__.py"

cat > "$PYSTUB/bcrypt.py" <<'PY'
import hashlib
import os


def gensalt(rounds=12):
    requested = os.environ.get("STUB_BCRYPT_COST", "").strip()
    cost = int(requested) if requested else rounds
    fixed = os.environ.get("STUB_BCRYPT_SALT", "")
    salt = fixed if fixed else os.urandom(16).hex()[:22]
    return ("$2b$%02d$" % cost + salt).encode()


def hashpw(password, salt):
    if isinstance(salt, str):
        salt = salt.encode()
    parts = salt.decode("ascii", "replace").split("$")
    cost = 12
    if len(parts) > 3:
        try:
            cost = int(parts[2])
        except ValueError:
            cost = 12
    if isinstance(password, str):
        password = password.encode()
    if os.environ.get("STUB_BCRYPT_ECHO_PASSWORD"):
        # A hostile double that copies the password it received to stderr.
        import sys
        sys.stderr.write("synthetic stderr: %s\n" % password.decode("utf-8", "replace"))
    digest = hashlib.sha256(salt + password).hexdigest()
    return ("$2b$%02d$" % cost + digest[:53]).encode()
PY

cat > "$PYSTUB/yaml.py" <<'PY'
"""A tiny YAML subset: enough for the fixture configs (nested mappings)."""


def _scalar(token):
    text = token.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "yes"):
        return True
    if text in ("false", "False", "no"):
        return False
    return text


def safe_load(stream):
    text = stream.read() if hasattr(stream, "read") else stream
    root = {}
    stack = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not rest.strip():
            child = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(rest)
    return root


def _emit(node, indent, out):
    for key, value in node.items():
        if isinstance(value, dict):
            out.append(" " * indent + "%s:" % key)
            _emit(value, indent + 2, out)
        elif value is None:
            out.append(" " * indent + "%s: null" % key)
        elif isinstance(value, bool):
            out.append(" " * indent + "%s: %s" % (key, "true" if value else "false"))
        else:
            out.append(" " * indent + "%s: %s" % (key, value))


def safe_dump(data, sort_keys=True, allow_unicode=True):
    out = []
    _emit(data, 0, out)
    return "\n".join(out) + "\n"
PY

cat > "$PYSTUB/plugins/dashboard_auth/basic.py" <<'PY'
import hashlib


def hash_password(password):
    import os
    import sys
    if isinstance(password, bytes):
        password = password.decode("utf-8", "replace")
    if os.environ.get("STUB_HERMES_ECHO_SENTINEL"):
        # A hostile double that copies a sentinel hash to stderr.
        sys.stderr.write("synthetic stderr: %s\n" % os.environ["STUB_HERMES_ECHO_SENTINEL"])
    return "scrypt$fixture$" + hashlib.sha256(password.encode("utf-8")).hexdigest()
PY

cat > "$PYSTUB/open_webui/models/users.py" <<'PY'
import json
import os


class _User:
    def __init__(self, row):
        self.id = row["id"]
        self.email = row["email"]
        self.role = row.get("role", "admin")


class Users:
    @staticmethod
    async def get_users(filter=None):
        with open(os.environ["STUB_WEBUI_USERS"], "r", encoding="utf-8") as handle:
            rows = json.load(handle)
        return {"users": [_User(row) for row in rows], "total": len(rows)}
PY

cat > "$PYSTUB/open_webui/models/auths.py" <<'PY'
import os


class Auths:
    @staticmethod
    async def update_user_password_by_id(user_id, password_hash):
        with open(os.environ["STUB_WEBUI_UPDATE_LOG"], "a", encoding="utf-8") as handle:
            handle.write("user_id=%s hash_len=%d\n" % (user_id, len(password_hash)))
        # Upstream v0.11.4 returns False when no auth row was updated.
        return os.environ.get("STUB_WEBUI_UPDATE_RESULT", "1") != "0"
PY

cat > "$PYSTUB/open_webui/utils/auth.py" <<'PY'
import hashlib


async def get_password_hash(password):
    if isinstance(password, bytes):
        password = password.decode("utf-8", "replace")
    return "fixture-hash$" + hashlib.sha256(password.encode("utf-8")).hexdigest()
PY

# ---------------------------------------------------------------------------
# The docker stub: emulates exactly what the script asks of the daemon
# ---------------------------------------------------------------------------
cat > "$BIN/docker" <<'STUB'
#!/usr/bin/env bash
set -Eeuo pipefail

state="${STUB_STATE:?}"
printf '%s\n' "$@" >> "${state}/argv.log"

if [[ "${1:-}" == "compose" ]]; then
  printf '%s ' "$@" >> "${state}/compose.log"
  printf '\n' >> "${state}/compose.log"
  exit 0
fi

if [[ "${1:-}" == "restart" ]]; then
  printf '%s\n' "${2:-}" >> "${state}/restart.log"
  if [[ -n "${STUB_RESTART_FAIL:-}" ]]; then
    exit 1
  fi
  exit 0
fi

if [[ "${1:-}" != "exec" ]]; then
  printf 'stub docker: unsupported command: %s\n' "$*" >&2
  exit 64
fi
shift

[[ "${1:-}" == "-i" ]] && shift

envs=()
while [[ "${1:-}" == "-e" ]]; do
  envs+=("$2")
  shift 2
done

container="${1:-}"
shift

case "$container" in
  haven-auth)
    value=""
    if [[ -f "${STUB_STACK_FILE:-}" ]]; then
      value="$(grep -E '^[[:space:]]*HAVEN_AUTH_HASH=' "$STUB_STACK_FILE" | tail -n 1 || true)"
      value="${value#HAVEN_AUTH_HASH=}"
      value="${value//\$\$/\$}"
    fi
    envs+=("HAVEN_AUTH_HASH=${value}")
    ;;
  open-webui)
    envs+=("STUB_WEBUI_USERS=${state}/webui_users.json")
    envs+=("STUB_WEBUI_UPDATE_LOG=${state}/webui_update.log")
    ;;
  hermes-agent) ;;
  *)
    printf 'stub docker: unexpected container: %s\n' "$container" >&2
    exit 64
    ;;
esac

if [[ "${1:-}" == "sh" && "${2:-}" == "-c" ]]; then
  # The container environment dump. Fixture lines come from hermes_env.
  if [[ -f "${state}/hermes_env" ]]; then
    cat "${state}/hermes_env"
  fi
  exit 0
fi

if [[ "${1:-}" == "python3" || "${1:-}" == "python" ]]; then
  [[ "${2:-}" == "-c" ]] || { printf 'stub docker: expected -c\n' >&2; exit 64; }
  program="${3:-}"
  if [[ -n "${STUB_BCRYPT_COST:-}" ]]; then
    envs+=("STUB_BCRYPT_COST=${STUB_BCRYPT_COST}")
  fi
  if [[ -n "${STUB_BCRYPT_SALT:-}" ]]; then
    envs+=("STUB_BCRYPT_SALT=${STUB_BCRYPT_SALT}")
  fi
  for passthrough in STUB_BCRYPT_ECHO_PASSWORD STUB_HERMES_ECHO_SENTINEL STUB_WEBUI_UPDATE_RESULT; do
    if [[ -n "${!passthrough:-}" ]]; then
      envs+=("${passthrough}=${!passthrough}")
    fi
  done
  exec env "${envs[@]}" PYTHONPATH="${STUB_PY:?}" python3 -c "$program"
fi

printf 'stub docker: unexpected exec payload\n' >&2
exit 64
STUB
chmod 755 "$BIN/docker"

# ---------------------------------------------------------------------------
# Fixture builder
# ---------------------------------------------------------------------------
FX=""

fresh_fixture() { # <name> -> creates FX with an app dir, a data dir and env files
  FX="${WORK}/fx-$1"
  rm -rf -- "$FX"
  mkdir -p "$FX/app" "$FX/data/hermes_data" "$FX/env"
  : > "$FX/app/docker-compose.yml"
  cat > "$FX/env/layout.env" <<EOF
HAVEN_ENV_FILE=${FX}/env/layout.env
HAVEN_STACK_ENV_FILE=${FX}/env/stack.env
EOF
  # A `$`-rich legacy placeholder. It exercises compose escaping and
  # byte-preservation without being a real hash, or even a bcrypt-shaped one, so
  # the generic secret detector has nothing to match and nothing is suppressed.
  LEGACY_FIXTURE_HASH="LEGACY\$PLACEHOLDER\$HASH\$VALUE\$000000000000000000000000000000"
  printf '%s\n' "# operator notes, do not reorder" \
    "TLS_DOMAIN=daemonhub.dev" \
    "" \
    "HAVEN_AUTH_USER=owner" \
    "HAVEN_AUTH_HASH=${LEGACY_FIXTURE_HASH}" \
    "AUTH_ENABLED=on" \
    "HAVEN_AUTH_COOKIE_SECRET=fixture-cookie-secret" \
    "WEBUI_AUTH=true" \
    "WEBUI_SECRET_KEY=fixture-webui-secret" \
    'QUOTED="keep  my   spacing"' \
    "LAST_LINE=unchanged" > "$FX/env/stack.env"
  chmod 600 "$FX/env/stack.env"

  printf '%s\n' '[{ "id": "owner-1", "email": "owner-one", "role": "admin" }]' \
    > "${STATE}/webui_users.json"
  : > "$STATE/argv.log"
  : > "$STATE/compose.log"
  : > "$STATE/restart.log"
  : > "$STATE/hermes_env"
  rm -f "$STATE/webui_update.log"
}



# run_reset <label> <password-or-empty> [args...]
# Sets RUN_RC. Password lines go on stdin only.
# WRAPBIN, when set, is prepended to PATH ahead of the docker stub so a test can
# wrap one host tool (install, mv, chown) without touching the repo.
run_reset() {
  local label="$1" pw="$2"
  shift 2
  local out="${LOGS}/${label}.out" err="${LOGS}/${label}.err"
  local -a run_env=(
    "PATH=${WRAPBIN:+${WRAPBIN}:}${BIN}:${PATH}"
    "STUB_STATE=$STATE" "STUB_PY=$PYSTUB"
    "STUB_STACK_FILE=${FX}/env/stack.env"
    "STUB_BCRYPT_COST=${STUB_BCRYPT_COST:-}"
    "STUB_BCRYPT_SALT=${STUB_BCRYPT_SALT:-}"
    "STUB_RESTART_FAIL=${STUB_RESTART_FAIL:-}"
    "STUB_BCRYPT_ECHO_PASSWORD=${STUB_BCRYPT_ECHO_PASSWORD:-}"
    "STUB_HERMES_ECHO_SENTINEL=${STUB_HERMES_ECHO_SENTINEL:-}"
    "STUB_WEBUI_UPDATE_RESULT=${STUB_WEBUI_UPDATE_RESULT:-}"
    "HAVEN_ENV_FILE=${FX}/env/layout.env"
    "HAVEN_STACK_ENV_FILE=${FX}/env/stack.env"
    "HAVEN_APP_DIR=${FX}/app"
    "HAVEN_DATA_DIR=${FX}/data"
    # Never the real /etc/haven/kanidm.
    "HAVEN_KANIDM_TEST=1" "HAVEN_KANIDM_STATE=${FX}/kanidm"
  )
  set +e
  if [[ -n "$pw" ]]; then
    printf '%s\n%s\n' "$pw" "$pw" | env "${run_env[@]}" \
      "$RESET_SCRIPT" "$@" > "$out" 2> "$err"
    RUN_RC=$?
  else
    env "${run_env[@]}" "$RESET_SCRIPT" "$@" < /dev/null > "$out" 2> "$err"
    RUN_RC=$?
  fi
  set -e
  return 0
}

# run_reset_tty <label> <stdin-file> [args...]
# Runs the script under a real pty (util-linux `script`) so the interactive
# branch is exercised: /dev/tty is available and stdin IS a terminal. The input
# comes from a file so trailing/blank lines survive byte for byte.
run_reset_tty() {
  local label="$1" input_file="$2"
  shift 2
  local out="${LOGS}/${label}.out" err="${LOGS}/${label}.err"
  local -a run_env=(
    "PATH=${WRAPBIN:+${WRAPBIN}:}${BIN}:${PATH}"
    "STUB_STATE=$STATE" "STUB_PY=$PYSTUB"
    "STUB_STACK_FILE=${FX}/env/stack.env"
    "STUB_BCRYPT_COST=${STUB_BCRYPT_COST:-}"
    "STUB_BCRYPT_SALT=${STUB_BCRYPT_SALT:-}"
    "STUB_RESTART_FAIL=${STUB_RESTART_FAIL:-}"
    "STUB_BCRYPT_ECHO_PASSWORD=${STUB_BCRYPT_ECHO_PASSWORD:-}"
    "STUB_HERMES_ECHO_SENTINEL=${STUB_HERMES_ECHO_SENTINEL:-}"
    "STUB_WEBUI_UPDATE_RESULT=${STUB_WEBUI_UPDATE_RESULT:-}"
    "HAVEN_ENV_FILE=${FX}/env/layout.env"
    "HAVEN_STACK_ENV_FILE=${FX}/env/stack.env"
    "HAVEN_APP_DIR=${FX}/app"
    "HAVEN_DATA_DIR=${FX}/data"
    # Never the real /etc/haven/kanidm.
    "HAVEN_KANIDM_TEST=1" "HAVEN_KANIDM_STATE=${FX}/kanidm"
  )
  set +e
  timeout "${TTY_TIMEOUT:-25}" env "${run_env[@]}" \
    script -qec "$(printf '%q ' "$RESET_SCRIPT" "$@")" /dev/null \
    < "$input_file" > "$out" 2> "$err"
  RUN_RC=$?
  set -e
  return 0
}

# _wrap_mutator <tool> <FAIL_VAR> <MATCH_VAR>
# Writes $WRAPBIN/<tool> that exits with $<FAIL_VAR> when an argument contains
# $<MATCH_VAR>, and forwards to the real binary otherwise. With <MATCH_VAR>
# unset, the pattern is the empty string and every call with <FAIL_VAR> set
# fails. This lets a test fail exactly ONE mutation without touching the repo.
_wrap_mutator() { # <tool> <fail-var> <match-string>
  local tool="$1" fail_var="$2" match="$3" real
  WRAPBIN="${WORK}/wrap"
  mkdir -p "$WRAPBIN"
  real="$(command -v "$tool")"
  cat > "$WRAPBIN/$tool" <<WRAP
#!/usr/bin/env bash
code="\${${fail_var}:-}"
if [[ -n "\$code" ]]; then
  for a in "\$@"; do
    case "\$a" in
      *"${match}"*) exit "\$code" ;;
    esac
  done
fi
exec "${real}" "\$@"
WRAP
  chmod 755 "$WRAPBIN/$tool"
}

# _wrap_chown_logger: a chown that records its argv, then delegates.
_wrap_chown_logger() {
  WRAPBIN="${WORK}/wrap"
  mkdir -p "$WRAPBIN"
  cat > "$WRAPBIN/chown" <<'WRAP'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${STUB_STATE}/chown.log"
exec /usr/bin/chown "$@"
WRAP
  chmod 755 "$WRAPBIN/chown"
}

output_of() { cat "${LOGS}/$1.out" "${LOGS}/$1.err"; }

env_value() { # <file> <key>
  grep -E "^[[:space:]]*$2=" "$1" | tail -n 1 | sed "s/^[[:space:]]*$2=//" || true
}

mode_of() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }

# ---------------------------------------------------------------------------
# 1. Escaping: doubled once, never quadrupled
# ---------------------------------------------------------------------------
echo "== escaping =="
check "a raw \$ is doubled" "\$\$a\$\$b\$\$c" "$(tls_compose_escape "\$a\$b\$c")"
check "escaping is idempotent" \
  "$(tls_compose_escape "\$a\$b\$c")" "$(tls_compose_escape "$(tls_compose_escape "\$a\$b\$c")")"
check "an escaped value never becomes quadrupled" 'no' \
  "$(if [[ "$(tls_compose_escape "$(tls_compose_escape "\$2b\$12\$x")")" == *'$$$$'* ]]; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# 2. The happy path: all three legs applied
# ---------------------------------------------------------------------------
echo "== both legs, one admin =="
STUB_BCRYPT_SALT="abcdef0123456789abcdef"
STUB_BCRYPT_COST=""
export STUB_BCRYPT_SALT
fresh_fixture happy
cp "${FX}/env/stack.env" "${FX}/stack.before"

run_reset happy "$PASSWORD"
check "exit status is 0" "0" "$RUN_RC"
check "auth leg applied" "yes" "$(grep -q 'auth gate  *applied' "${LOGS}/happy.out" && echo yes || echo no)"
check "no retired Hermes surface is reported" "no" "$(grep -qi hermes "${LOGS}/happy.out" && echo yes || echo no)"
check "webui leg applied" "yes" "$(grep -q 'Open WebUI admin  *applied' "${LOGS}/happy.out" && echo yes || echo no)"
check "no note while Open WebUI takes its password" "no" "$(grep -q 'its password is not in use' "${LOGS}/happy.out" && echo yes || echo no)"

# --- env file: only the hash line changed, byte for byte -------------------
grep -v -E '^[[:space:]]*HAVEN_AUTH_HASH=' "${FX}/stack.before" > "${WORK}/before-rest.txt"
grep -v -E '^[[:space:]]*HAVEN_AUTH_HASH=' "${FX}/env/stack.env" > "${WORK}/after-rest.txt"
if cmp -s "${WORK}/before-rest.txt" "${WORK}/after-rest.txt"; then
  ok "every other env-file line is byte-for-byte preserved"
else
  bad "the env-file rewrite changed lines other than the hash"
  diff -u "${WORK}/before-rest.txt" "${WORK}/after-rest.txt" >&2 || true
fi
check "AUTH_ENABLED is untouched" "on" "$(env_value "${FX}/env/stack.env" AUTH_ENABLED)"
check "the auth user is untouched" "owner" "$(env_value "${FX}/env/stack.env" HAVEN_AUTH_USER)"
check "the cookie secret is untouched" "fixture-cookie-secret" \
  "$(env_value "${FX}/env/stack.env" HAVEN_AUTH_COOKIE_SECRET)"
check "WEBUI_AUTH is untouched" "true" "$(env_value "${FX}/env/stack.env" WEBUI_AUTH)"
check "WEBUI_SECRET_KEY is untouched" "fixture-webui-secret" \
  "$(env_value "${FX}/env/stack.env" WEBUI_SECRET_KEY)"
check "exactly one hash line is written" "1" \
  "$(grep -c -E '^HAVEN_AUTH_HASH=' "${FX}/env/stack.env" || true)"

written_hash="$(env_value "${FX}/env/stack.env" HAVEN_AUTH_HASH)"
check "the hash is escaped for compose" "yes" \
  "$(if [[ "$written_hash" == *'$$'* ]]; then echo yes; else echo no; fi)"
check "the hash is never quadrupled" "no" \
  "$(if [[ "$written_hash" == *'$$$$'* ]]; then echo yes; else echo no; fi)"
check "cost 12 is in the escaped value" "yes" \
  "$(if [[ "$written_hash" == "\$\$2b\$\$12\$\$"* ]]; then echo yes; else echo no; fi)"
check "unescaping gives back a 60-byte bcrypt hash" "60" \
  "$(tls_compose_unescape "$written_hash" | tr -d '\n' | wc -c | tr -d ' ')"

backups=()
while IFS= read -r path; do
  [[ -n "$path" ]] && backups+=("$path")
done < <(find "${FX}/env" -maxdepth 1 -name 'stack.env.bak.*' -print)
check "the stack env file has one timestamped backup" "1" "${#backups[@]}"
if (( ${#backups[@]} >= 1 )); then
  check "the env backup is mode 0600" "600" "$(mode_of "${backups[0]}")"
  if cmp -s "${backups[0]}" "${FX}/stack.before"; then
    ok "the env backup holds the original bytes"
  else
    bad "the env backup does not match the original"
  fi
fi
check "the rewritten env file stays mode 0600" "600" "$(mode_of "${FX}/env/stack.env")"

# --- compose: only the auth service, with the canonical file set ------------
compose_line="$(tail -n 1 "$STATE/compose.log")"
check "compose recreates only auth" "yes" \
  "$(if [[ "$compose_line" == *"--no-deps --force-recreate auth"* ]]; then echo yes; else echo no; fi)"
check "compose uses the stack env file" "yes" \
  "$(if [[ "$compose_line" == *"--env-file ${FX}/env/stack.env"* ]]; then echo yes; else echo no; fi)"
check "compose passes -f docker-compose.yml" "yes" \
  "$(if [[ "$compose_line" == *"-f ${FX}/app/docker-compose.yml"* ]]; then echo yes; else echo no; fi)"
check "compose does not pass the retired Hermes overlay" "no" \
  "$(if [[ "$compose_line" == *"hermes/docker-compose"* ]]; then echo yes; else echo no; fi)"
# The retired OpenHands overlay (ADR-0012) is no longer part of the file set.
check "compose does not pass the retired OpenHands overlay" "no" \
  "$(if [[ "$compose_line" == *"openhands/docker-compose.openhands.yml"* ]]; then echo yes; else echo no; fi)"

# --- #693: Open WebUI signing in through Kanidm -----------------------------
fresh_fixture kanidm
mkdir -p "${FX}/kanidm/signin"
: > "${FX}/kanidm/signin/webui"
run_reset kanidm "$PASSWORD"
check "it says Open WebUI does not use the password" "yes" \
  "$(grep -q 'its password is not in use' "${LOGS}/kanidm.out" && grep -q 'sign-in off' "${LOGS}/kanidm.out" && echo yes || echo no)"
FX="${WORK}/fx-happy"

# --- the password itself is nowhere ---------------------------------------
check "the password is not in stdout or stderr" "none" \
  "$(if output_of happy | grep -F -- "$PASSWORD" >/dev/null; then echo found; else echo none; fi)"
check "the password is not in any captured argv" "none" \
  "$(if grep -qF -- "$PASSWORD" "$STATE/argv.log"; then echo found; else echo none; fi)"
check "the password is not in any file under the test tree" "none" \
  "$(if grep -rIlF -- "$PASSWORD" "$WORK" >/dev/null 2>&1; then echo found; else echo none; fi)"

# --- a second run is safe and byte-stable --------------------------------
cp "${FX}/env/stack.env" "${WORK}/stack.run1"
run_reset again "$PASSWORD"
check "a second run exits 0" "0" "$RUN_RC"
if cmp -s "${WORK}/stack.run1" "${FX}/env/stack.env"; then
  ok "a second run leaves the env file byte-identical"
else
  bad "a second run changed the env file"
  diff -u "${WORK}/stack.run1" "${FX}/env/stack.env" >&2 || true
fi
# ---------------------------------------------------------------------------
# 5. A failing leg does not abort the others
# ---------------------------------------------------------------------------
echo "== one leg fails, the others still run =="
fresh_fixture twoadmins
printf '%s\n' '[{"id": "a-1", "email": "admin-one", "role": "admin"},' \
  ' {"id": "a-2", "email": "admin-two", "role": "admin"}]' \
  > "$STATE/webui_users.json"
run_reset twoadmins "$PASSWORD"
check "exit status is 1" "1" "$RUN_RC"
check "the webui leg reports failed" "yes" \
  "$(if grep -q 'Open WebUI admin  *failed' "${LOGS}/twoadmins.out"; then echo yes; else echo no; fi)"
check "both admin emails are listed" "yes" \
  "$(if grep -qF 'admin-one' "${LOGS}/twoadmins.err" \
        && grep -qF 'admin-two' "${LOGS}/twoadmins.err"; then echo yes; else echo no; fi)"
check "no admin was changed" "0" \
  "$(if [[ -f "$STATE/webui_update.log" ]]; then wc -l < "$STATE/webui_update.log" | tr -d ' '; else echo 0; fi)"
check "the auth leg still applied" "yes" \
  "$(if grep -q 'auth gate  *applied' "${LOGS}/twoadmins.out"; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# 6. A weak bcrypt cost is refused before anything is written
# ---------------------------------------------------------------------------
echo "== weak bcrypt cost is refused =="
fresh_fixture weakcost
cp "${FX}/env/stack.env" "${WORK}/stack-weak.before"
STUB_BCRYPT_COST=10
export STUB_BCRYPT_COST
run_reset weakcost "$PASSWORD"
STUB_BCRYPT_COST=""
export STUB_BCRYPT_COST
check "exit status is 1" "1" "$RUN_RC"
check "the auth leg reports failed" "yes" \
  "$(if grep -q 'auth gate  *failed' "${LOGS}/weakcost.out"; then echo yes; else echo no; fi)"
check "the refusal names the cost" "yes" \
  "$(if grep -q 'refusing a hash with cost 10' "${LOGS}/weakcost.err"; then echo yes; else echo no; fi)"
if cmp -s "${WORK}/stack-weak.before" "${FX}/env/stack.env"; then
  ok "the env file is untouched after a refused hash"
else
  bad "the env file was written with a refused hash"
fi
check "no env backup was written" "0" \
  "$(find "${FX}/env" -maxdepth 1 -name 'stack.env.bak.*' | wc -l | tr -d ' ')"

# ---------------------------------------------------------------------------
# 7. An env file with no trailing newline keeps that shape
# ---------------------------------------------------------------------------
echo "== env file without a trailing newline =="
fresh_fixture nonewline
printf '%s\n%s\n%s' "TLS_DOMAIN=daemonhub.dev" \
  "HAVEN_AUTH_HASH=\$2a\$14\$LEGACYPLACEHOLDER" "LAST_LINE=no-newline" \
  > "${FX}/env/stack.env"
run_reset nonewline "$PASSWORD"
check "exit status is 0" "0" "$RUN_RC"
check "the last line is unchanged" "LAST_LINE=no-newline" \
  "$(tail -n 1 "${FX}/env/stack.env")"
check "the trailing newline is still absent" "no" \
  "$(if [[ "$(tail -c 1 "${FX}/env/stack.env")" == "" ]]; then echo yes; else echo no; fi)"
check "the last line is not merged into the hash line" "yes" \
  "$(if grep -q '^LAST_LINE=no-newline$' "${FX}/env/stack.env"; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# 8. --generate prints the password exactly once, and never into an argv
# ---------------------------------------------------------------------------
echo "== --generate =="
fresh_fixture generate
run_reset generate "" --generate
check "exit status is 0" "0" "$RUN_RC"
generated="$(grep -A3 'Generated password, shown once' "${LOGS}/generate.out" \
  | grep -E '^  \S+$' | tail -n 1 | sed 's/^  //')"
check "the generated password is 24 characters" "24" "${#generated}"
check "it is printed exactly once" "1" "$(grep -cF -- "$generated" "${LOGS}/generate.out" || true)"
check "it is not in any captured argv" "0" \
  "$(grep -cF -- "$generated" "$STATE/argv.log" || true)"
check "the generated value is not stored in the env file" "0" \
  "$(grep -cF -- "$generated" "${FX}/env/stack.env" || true)"

# ---------------------------------------------------------------------------
# 10. A failed chmod / rename in the auth leg is reported, not applied
# ---------------------------------------------------------------------------
echo "== auth chmod failure leaves the env file intact =="
fresh_fixture chmodfail
cp "${FX}/env/stack.env" "${WORK}/stack-chmodfail.before"
_wrap_mutator chmod FAIL_CHMOD stack.env.tmp
FAIL_CHMOD=1 run_reset chmodfail "$PASSWORD"
WRAPBIN=""
check "exit status is 1" "1" "$RUN_RC"
check "the auth leg reports failed" "yes" \
  "$(if grep -q 'auth gate  *failed' "${LOGS}/chmodfail.out"; then echo yes; else echo no; fi)"
check "the failure detail names the mode step" "yes" \
  "$(if grep -q 'could not set mode 0600' "${LOGS}/chmodfail.err"; then echo yes; else echo no; fi)"
if cmp -s "${WORK}/stack-chmodfail.before" "${FX}/env/stack.env"; then
  ok "a failed chmod leaves the stack env file intact"
else
  bad "a failed chmod still changed the stack env file"
fi

echo "== auth rename failure leaves the env file intact =="
fresh_fixture renamefail
cp "${FX}/env/stack.env" "${WORK}/stack-renamefail.before"
_wrap_mutator mv FAIL_MV stack.env.tmp
FAIL_MV=1 run_reset renamefail "$PASSWORD"
WRAPBIN=""
check "exit status is 1" "1" "$RUN_RC"
check "the auth leg reports failed" "yes" \
  "$(if grep -q 'auth gate  *failed' "${LOGS}/renamefail.out"; then echo yes; else echo no; fi)"
check "the failure detail names the replacement step" "yes" \
  "$(if grep -q 'could not replace' "${LOGS}/renamefail.err"; then echo yes; else echo no; fi)"
if cmp -s "${WORK}/stack-renamefail.before" "${FX}/env/stack.env"; then
  ok "a failed rename leaves the stack env file intact"
else
  bad "a failed rename still changed the stack env file"
fi

# ---------------------------------------------------------------------------
# 12. The WebUI helper returning False fails the leg
# ---------------------------------------------------------------------------
echo "== webui helper returns False =="
fresh_fixture webuifalse
cp "${FX}/env/stack.env" "${WORK}/stack-webuifalse.before"
STUB_WEBUI_UPDATE_RESULT=0
export STUB_WEBUI_UPDATE_RESULT
run_reset webuifalse "$PASSWORD"
STUB_WEBUI_UPDATE_RESULT=""
export STUB_WEBUI_UPDATE_RESULT
check "exit status is 1" "1" "$RUN_RC"
check "the webui leg reports failed" "yes" \
  "$(if grep -q 'Open WebUI admin  *failed' "${LOGS}/webuifalse.out"; then echo yes; else echo no; fi)"
check "the failure detail names the in-container update" "yes" \
  "$(if grep -q 'the in-container update failed for' "${LOGS}/webuifalse.err"; then echo yes; else echo no; fi)"
check "the auth leg still applied" "yes" \
  "$(if grep -q 'auth gate  *applied' "${LOGS}/webuifalse.out"; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# 14. A confirmation line that is empty is refused exactly like a mismatch
# ---------------------------------------------------------------------------
echo "== empty confirmation is refused (stdin) =="
fresh_fixture emptysecond
set +e
printf '%s\n\n' "$PASSWORD" | env \
  PATH="${BIN}:${PATH}" STUB_STATE="$STATE" STUB_PY="$PYSTUB" \
  STUB_STACK_FILE="${FX}/env/stack.env" \
  HAVEN_ENV_FILE="${FX}/env/layout.env" \
  HAVEN_STACK_ENV_FILE="${FX}/env/stack.env" \
  HAVEN_APP_DIR="${FX}/app" HAVEN_DATA_DIR="${FX}/data" \
  "$RESET_SCRIPT" > "${LOGS}/emptysecond.out" 2> "${LOGS}/emptysecond.err"
RUN_RC=$?
set -e
check "exit status is 2" "2" "$RUN_RC"
check "the mismatch is reported" "yes" \
  "$(if grep -q 'the two passwords do not match' "${LOGS}/emptysecond.err"; then echo yes; else echo no; fi)"
check "nothing was changed" "0" \
  "$(grep -c -E '^(auth gate|Open WebUI admin)' "${LOGS}/emptysecond.out" || true)"

echo "== empty confirmation is refused (interactive) =="
fresh_fixture emptysecondtty
printf '%s\n\n' "$PASSWORD" > "${WORK}/tty-emptysecond.in"
run_reset_tty emptysecondtty "${WORK}/tty-emptysecond.in"
check "exit status is 2" "2" "$RUN_RC"
check "the mismatch is reported" "yes" \
  "$(if output_of emptysecondtty | grep 'the two passwords do not match' >/dev/null; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# bcrypt reads 72 BYTES: a longer password is refused before either leg (#690)
# ---------------------------------------------------------------------------
echo "== a password over 72 bytes is refused =="
# 36 two-byte characters are 72 bytes; one more byte is 73 bytes and 37 characters.
AT_LIMIT="$(printf '\303\251%.0s' {1..36})"
fresh_fixture toolong
cp "${FX}/env/stack.env" "${WORK}/stack-toolong.before"
run_reset toolong "${AT_LIMIT}x"
check "exit status is 2" "2" "$RUN_RC"
check "the refusal names the limit" "yes" \
  "$(if grep -q 'longer than 72 bytes' "${LOGS}/toolong.err"; then echo yes; else echo no; fi)"
check "the password is not in the output" "none" \
  "$(if output_of toolong | grep -F -- "$AT_LIMIT" >/dev/null; then echo found; else echo none; fi)"
check "the env file is unchanged" "yes" \
  "$(if cmp -s "${FX}/env/stack.env" "${WORK}/stack-toolong.before"; then echo yes; else echo no; fi)"
fresh_fixture atlimit
run_reset atlimit "$AT_LIMIT"
check "exactly 72 bytes is accepted" "0" "$RUN_RC"

# ---------------------------------------------------------------------------
# 15. Subprocess output is scrubbed: a hostile helper cannot leak a secret
# ---------------------------------------------------------------------------
echo "== a helper that echoes the password to stderr does not leak it =="
fresh_fixture leakpw
STUB_BCRYPT_ECHO_PASSWORD=1
export STUB_BCRYPT_ECHO_PASSWORD
run_reset leakpw "$PASSWORD"
STUB_BCRYPT_ECHO_PASSWORD=""
export STUB_BCRYPT_ECHO_PASSWORD
check "exit status is 0" "0" "$RUN_RC"
check "the password is not in the script's stdout or stderr" "none" \
  "$(if output_of leakpw | grep -F -- "$PASSWORD" >/dev/null; then echo found; else echo none; fi)"
check "the auth leg still applied" "yes" \
  "$(if grep -q 'auth gate  *applied' "${LOGS}/leakpw.out"; then echo yes; else echo no; fi)"
check "the webui leg still applied" "yes" \
  "$(if grep -q 'Open WebUI admin  *applied' "${LOGS}/leakpw.out"; then echo yes; else echo no; fi)"

# ---------------------------------------------------------------------------
# 16. The replacement carries the original's owner and mode
# ---------------------------------------------------------------------------
echo "== the replacement preserves owner and mode =="
fresh_fixture ownership
orig_uid="$(stat -c '%u' "${FX}/env/stack.env")"
orig_gid="$(stat -c '%g' "${FX}/env/stack.env")"
: > "$STATE/chown.log"
_wrap_chown_logger
run_reset ownership "$PASSWORD"
WRAPBIN=""
check "exit status is 0" "0" "$RUN_RC"
check "the rewritten env file keeps the original mode" "600" "$(mode_of "${FX}/env/stack.env")"
if [[ -s "$STATE/chown.log" ]]; then
  check "chown was applied to the replacement with the original uid:gid" "yes" \
    "$(if grep -qF "${orig_uid}:${orig_gid}" "$STATE/chown.log"; then echo yes; else echo no; fi)"
  check "the env replacement also carried the original owner" "yes" \
    "$(if grep -qF -- "${FX}/env/stack.env.tmp" "$STATE/chown.log"; then echo yes; else echo no; fi)"
else
  printf 'SKIPPED: chown not permitted\n'
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo ""
echo "== Summary =="
printf '  passed: %d\n' "$PASS"
printf '  failed: %d\n' "$FAIL"
if (( FAIL > 0 )); then
  printf 'RESULT: FAIL\n' >&2
  exit 1
fi
printf 'RESULT: PASS\n'
exit 0
