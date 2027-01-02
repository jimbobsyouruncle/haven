#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-backup.sh
# Fixture test for backup/backup.sh.
#
# Fully OFFLINE: restic, docker and systemctl are stubbed on PATH. sqlite3 is a
# thin wrapper that logs its argv and then delegates to the real sqlite3, so the
# paused-capture path is exercised for real (checkpoint + quick_check) while the
# test can also assert that an untrusted name never reaches sqlite3 at all.
#
# The real repository is never modified: the script finds its repo from the
# backup.sh directory, so a copy of backup/ is placed inside a scratch git
# repository under a temp dir and the copy is run there.
#
# Cases:
#   a) a discovered name containing a single quote is REJECTED, nothing is
#      created outside staging, and the name never reaches sqlite3
#   a2) glob-char, leading-dash and newline names are rejected too
#   b) a WAL fixture with uncheckpointed frames keeps every row through a
#      paused copy
#   c) a missing/unreadable directory gives NO backup_failed, emits
#      hermes_data_unreadable, and exits with the incomplete code (3)
#   d) a plain text file named *.db is skipped with its reason
#   e) a clean fixture gives backup_success
#   f) the online path (BACKUP_NO_PAUSE=1) uses SQLite .backup, never VACUUM INTO
#   g) a SPLIT app/data/log/work layout backs up and restores with relocation
#   h) an uncapturable hermes_data DB with BACKUP_ALLOW_AGENT_STOP unset: the
#      cold copy declines to stop hermes-agent, exits 3, stops nothing
#   i) the same with BACKUP_ALLOW_AGENT_STOP=1: hermes-agent IS stopped, the
#      cold copy still cannot capture the DB, cold_copy_failed, exit 3
#   j) an uncapturable webui_data DB: only open-webui is stopped, exit 3
#   k) a cold-copy stop failure: no backup_failed, exit 3
#   t1/t2) a systemd LoadCredential copy under $CREDENTIALS_DIRECTORY at 0400 or
#      0440 passes the mode check
#   t3/t4) a HAVEN_BACKUP_CRED_DIR file at 0644 or 0400 still dies, with the
#      chmod 600 advice
#   t5) a systemd-path file at a bad mode dies with NO impossible chmod advice
#   u1/u2) the backup log's mode is 0600 in user mode, 0640 in system mode
#   v2) --dry-run reaches its staged report and exits 0
#   w1-w3) a real --stage-only capture stages nothing from a top-level or nested
#      backups/ outside a workspace (file and database traversals), keeps similarly
#      named directories and their content, and still captures ordinary state.
#      Inside hermes_data/workspace and profiles/*/workspace a project's own
#      backups/, tools/, logs/, .git/, *.lock, *.log and *-journal are captured;
#      only rebuildable content and live SQLite files are left out (w4-w6)
#   x1) the retired OpenHands state (ADR-0012) is no longer staged at all, and
#      the state directory on the host is left exactly as it was
#   y2) a staging tree far larger than 40 entries still reaches "Repository:"
#      and exits 0 (no SIGPIPE abort under pipefail)
#   z1-z3) a dry run never pauses the live stack; a real run issues exactly the
#      expected docker argv stream (pause open-webui then hermes-agent, unpause
#      both); external dry run issues no docker command at all and reports the
#      helper's consistency
#   l1-l6) the Kanidm login database (#682): nothing while Kanidm was never on;
#      only its own newest scheduled and pre-upgrade backups, never its live
#      files; incomplete when it is on and has none; a full restore never
#      downloads them and stops if they arrive anyway
#
# Every case runs the CURRENT backup/backup.sh only. No historical revision is
# read from Git history, so the suite needs no particular clone depth.
#
# Exit 0 when every case passes, non-zero otherwise. Exit 2 on usage error.
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_SRC="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
BACKUP_SRC="${REPO_SRC}/backup/backup.sh"

REAL_SQLITE3="$(command -v sqlite3 2>/dev/null || true)"
if [[ -z "$REAL_SQLITE3" ]]; then
  echo "error: sqlite3 is required to run these tests" >&2
  exit 2
fi
for t in mktemp find rsync head cp script; do
  command -v "$t" >/dev/null 2>&1 || { echo "error: $t is required" >&2; exit 2; }
done
[[ -f "$BACKUP_SRC" ]] || { echo "error: backup.sh not found at $BACKUP_SRC" >&2; exit 2; }

TMPROOT=""
trap '[[ -z "$TMPROOT" || ! -d "$TMPROOT" ]] || rm -rf "$TMPROOT"' EXIT

TMPROOT="$(mktemp -d)"
STUB="$TMPROOT/stub"
SQLITE_LOG="$TMPROOT/sqlite.log"
DOCKER_LOG="$TMPROOT/docker.log"
mkdir -p "$STUB"
: > "$SQLITE_LOG"
: > "$DOCKER_LOG"

# --- stubs -----------------------------------------------------------------
cat > "$STUB/restic" <<'EOF'
#!/usr/bin/env bash
# Assume the repository exists and every operation succeeds. On "backup" the
# staging directory (still present) is copied aside so the test can inspect the
# exact artifact that would have been uploaded. On "restore" it lays down a
# fixture snapshot given in SNAPSHOT_SRC, so restore.sh --test has something
# real to verify.
[[ -z "${RESTIC_CALLS:-}" ]] || printf '%s\n' "$*" >> "$RESTIC_CALLS"
# Like restic: everything but --no-cache writes into the cache it was given.
if [[ "$1" == --no-cache ]]; then shift; elif [[ -n "${RESTIC_CACHE_DIR:-}" ]]; then
  [[ -z "${RESTIC_ENV:-}" ]] || printf '%s cache=%s tmp=%s sqlite=%s\n' "$1" "$RESTIC_CACHE_DIR" "${TMPDIR:-}" "${SQLITE_TMPDIR:-}" >> "$RESTIC_ENV"
  [[ ! -d "$RESTIC_CACHE_DIR" ]] || : > "$RESTIC_CACHE_DIR/stub-$1"
fi
case "$1" in
  snapshots)
    if [[ " $* " == *" --json "* ]]; then printf '[{"short_id":"abcd1234","id":"abcd1234ffff"}]\n'; exit 0; fi
    if [[ "${RESTIC_PROBE_RC:-0}" != 0 ]]; then
      printf '%s\n' 'synthetic-probe-secret https://probe.invalid/private?signature=fixture' >&2
      printf '%s\n' '/synthetic/private/path'
    fi
    exit "${RESTIC_PROBE_RC:-0}" ;;
  init) touch "${CAPTURE_DIR}.unexpected-init"; exit 1 ;;
  backup)
    if [[ -n "${CAPTURE_DIR:-}" && -d "${2:-}" ]]; then
      rm -rf "$CAPTURE_DIR"
      cp -a "$2" "$CAPTURE_DIR" 2>/dev/null || true
    fi
    exit 0 ;;
  restore)
    [[ "${2:-}" != invalid-id && "${RESTORE_EXTRACT_FAIL:-0}" != 1 ]] || exit 1
    if [[ -n "${RESTORE_ARGS:-}" ]]; then printf '%s\n' "$@" > "$RESTORE_ARGS"; fi
    if [[ -n "${SNAPSHOT_SRC:-}" && -d "${SNAPSHOT_SRC:-}" ]]; then
      target=""; prev=""
      for a in "$@"; do
        [[ "$prev" == "--target" ]] && target="$a"
        prev="$a"
      done
      if [[ -n "$target" ]]; then
        mkdir -p "$target"
        cp -a "$SNAPSHOT_SRC/." "$target/" 2>/dev/null || true
        # Like real restic: an --exclude of the persona tree is honoured, unless a
        # case sets RESTORE_IGNORE_EXCLUDE=1 to prove restore.sh fails closed.
        if [[ " $* " == *" --exclude /**/files/personas "* && "${RESTORE_IGNORE_EXCLUDE:-0}" != 1 ]]; then
          find "$target" -path '*/files/personas' -prune -exec rm -rf {} + 2>/dev/null
        fi
        if [[ " $* " == *" --exclude /**/files/kanidm "* && "${RESTORE_IGNORE_EXCLUDE:-0}" != 1 ]]; then
          find "$target" -path '*/files/kanidm' -prune -exec rm -rf {} + 2>/dev/null
        fi
      fi
    fi
    [[ -z "${RESTORE_SLEEP:-}" ]] || sleep "$RESTORE_SLEEP"
    exit 0 ;;
  stats)   printf '{"total_size":%s}\n' "${STATS_SIZE:-1000}"; exit 0 ;;
  # Real restic prints the chosen snapshot first. "latest" is the newest one, which
  # 'snapshots --latest 1' above does not list first when backup paths changed.
  ls)      id="${3:-}"; case "$id" in latest) id=beef5678 ;; *[!0-9a-f]*) id=cafe0001 ;; esac
           [[ -n "${RESTIC_LS_NO_HEADER:-}" ]] || printf '{"time":"2026-01-02T03:04:05Z","paths":["/x"],"id":"%sffff","short_id":"%s","struct_type":"snapshot"}\n' "$id" "$id"
           printf '{"path":"/x/files/personas/alpha/a.txt"}\n{"path":"/x/files/personas/alpha/b.txt"}\n{"path":"/x/databases/a.db"}\n'; exit "${RESTIC_LS_RC:-0}" ;;
  check)   exit "${RESTIC_CHECK_RC:-0}" ;;
  forget)  exit 0 ;;
  version) echo "restic 0.0.0 (test stub)"; exit 0 ;;
  *)       exit 0 ;;
esac
EOF

cat > "$STUB/docker" <<EOF
#!/usr/bin/env bash
# Log every invocation (argv) so a case can assert exactly which containers
# were stopped. When DOCKER_FAIL_STOP names a container, a 'stop' of it fails.
printf '%s\n' "\$*" >> '${DOCKER_LOG}'
case "\$1" in
  inspect)
    if [[ "\${4:-}" == "\${DOCKER_STOPPED:-}" ]]; then echo exited; else echo running; fi
    exit 0 ;;
  pause)
    if [[ "\${2:-}" == "\${DOCKER_INTERRUPT_PAUSE:-}" ]]; then kill -TERM "\$PPID"; fi
    if [[ "\${2:-}" == "\${DOCKER_FAIL_PAUSE:-}" ]]; then
      echo 'sensitive daemon error' >&2
      exit 1
    fi
    exit 0 ;;
  stop)
    if [[ -n "\${DOCKER_FAIL_STOP:-}" && "\${2:-}" == "\$DOCKER_FAIL_STOP" ]]; then
      exit 1
    fi
    exit 0 ;;
  unpause|start|exec|version) exit 0 ;;
  compose) exit 0 ;;
  *) exit 0 ;;
esac
EOF

cat > "$STUB/systemctl" <<'EOF'
#!/usr/bin/env bash
# `show -p ActiveState --value UNIT` answers FAKE_UNIT_STATE (default inactive);
# every other call succeeds silently.
for a in "$@"; do
  if [[ "$a" == show ]]; then echo "${FAKE_UNIT_STATE:-inactive}"; exit 0; fi
done
exit 0
EOF

cat > "$STUB/df" <<'EOF'
#!/usr/bin/env bash
# DF_AVAIL (bytes) fakes the free space `df -B1 --output=avail DIR`; otherwise the real df.
if [[ -n "${DF_AVAIL:-}" ]]; then printf 'Avail\n%s\n' "$DF_AVAIL"; exit 0; fi
exec /usr/bin/env -i PATH=/usr/bin:/bin df "$@"
EOF

cat > "$STUB/sqlite3" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> '${SQLITE_LOG}'
# A path containing the marker (default 'boom.db') is uncapturable: every
# invocation for it fails. This simulates a database no capture path can read,
# without relying on file permissions (CI runs the suite as a non-root user
# too). SQLITE_FAIL_MARKER lets a case target a fixed path such as the Open
# WebUI database, which is not discovered by name.
marker="\${SQLITE_FAIL_MARKER:-boom.db}"
for a in "\$@"; do
  case "\$a" in
    *"\$marker"*) exit 1 ;;
  esac
done
exec '${REAL_SQLITE3}' "\$@"
EOF

chmod +x "$STUB/restic" "$STUB/docker" "$STUB/systemctl" "$STUB/sqlite3" "$STUB/df"

# --- scratch repository ----------------------------------------------------
REPO="$TMPROOT/repo"
mkdir -p "$REPO"
cp -a "${REPO_SRC}/backup" "$REPO/backup"
# backup.sh and restore.sh source the shared path helper from
# <repo>/scripts/lib/. A scratch repo needs its own copy of it.
cp -a "${REPO_SRC}/scripts" "$REPO/scripts"
chmod +x "$REPO/backup/backup.sh" "$REPO/backup/restore.sh"
mkdir -p "$REPO/webui_data/vector_db" "$REPO/hermes_data" "$REPO/home"

# Credentials live outside the repo; the script only checks mode 0600.
CONF="$TMPROOT/conf"
mkdir -p "$CONF"
chmod 700 "$CONF"
printf 'RESTIC_REPOSITORY=s3:https://example.invalid/bucket\nAWS_ACCESS_KEY_ID=test\nAWS_SECRET_ACCESS_KEY=test\n' > "$CONF/r2.env"
chmod 600 "$CONF/r2.env"
printf 'test-password\n' > "$CONF/repo-password"
chmod 600 "$CONF/repo-password"

LOG="$TMPROOT/backup.log"
VS_DIR="$TMPROOT/vs/.validation"
VS_CONTROL="$TMPROOT/vs-control"
VS_STUB="$TMPROOT/vs-state"
mkdir -p "$TMPROOT/vs" "$VS_STUB"
cat > "$TMPROOT/vs-keys.py" <<'EOF'
import os, shutil, sys
verb, directory, record = sys.argv[1:4]
state = os.environ['VS_STUB']
def flag(name):
    return os.path.exists(os.path.join(state, name))
if verb == 'staging-create':
    if flag('no-encrypt'):
        sys.exit(1)
    os.mkdir(directory, 0o700)
    open(record, 'w').write('stub\n')
elif verb == 'staging-status':
    print('absent' if not os.path.isdir(directory) else
          'encrypted' if os.path.exists(record) else 'unencrypted')
elif verb == 'staging-destroy':
    if flag('fail-destroy') and os.path.exists(record):
        sys.exit(1)
    shutil.rmtree(directory, ignore_errors=True)
    if os.path.exists(record):
        os.unlink(record)
EOF
VS_ENV=(HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_KEYS_TOOL="$TMPROOT/vs-keys.py"
        HAVEN_VALIDATION_DIR="$VS_DIR" HAVEN_BACKUP_CONTROL_DIR="$VS_CONTROL" VS_STUB="$VS_STUB")

CAPTURE="$TMPROOT/capture"
# The fixtures own their paths. A caller's layout variables must not leak in and
# move database discovery or the log path somewhere else.
unset HAVEN_DATA_DIR HAVEN_LOG_DIR HAVEN_BACKUP_MODE BACKUP_GROUP_GID
export BACKUP_CONF_DIR="$CONF" BACKUP_LOG="$LOG" HOME="$REPO/home" SQLITE_LOG DOCKER_LOG
export CAPTURE_DIR="$CAPTURE"
export PATH="$STUB:$PATH"
export BACKUP_NO_PAUSE=1

BACKUP="$REPO/backup/backup.sh"

# A healthy Open WebUI database is part of every clean fixture: a run without
# webui.db is incomplete (#560). Cases that need it absent remove it.
sqlite3 "$REPO/webui_data/webui.db" 'CREATE TABLE base(k); INSERT INTO base VALUES (1);'
# Persona declarations live outside the repository. Never read the host's.
PERSONA_DECL="$TMPROOT/persona-declarations"
mkdir -p "$PERSONA_DECL"
export HAVEN_PERSONA_DECLARATIONS="$PERSONA_DECL"

mkwal() {  # mkwal <path> <rows>
  python3 - "$1" "$2" <<'PY'
import sqlite3, os, sys
db, n = sys.argv[1], int(sys.argv[2])
c = sqlite3.connect(db)
c.execute("PRAGMA journal_mode=WAL")
c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("CREATE TABLE t(a)")
c.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(1, n + 1)])
c.commit()
os._exit(0)
PY
}

run_backup() {  # run_backup <label>; sets RUN_RC, writes stdout/stderr to $TMPROOT/out
  : > "$LOG"
  : > "$DOCKER_LOG"
  rm -rf "$CAPTURE"
  RUN_RC=0
  bash "$BACKUP" --non-interactive > "$TMPROOT/out" 2>&1 || RUN_RC=$?
}

# Run backup.sh with extra arguments and a caller-supplied environment. Used by
# the stage/upload/external-mode cases below. Does NOT touch CAPTURE_DIR.
run_backup_env() {  # run_backup_env <env K=V...> -- <backup args...>
  local -a envs=() args=()
  local seen_sep=0
  for a in "$@"; do
    if [[ "$a" == "--" ]]; then seen_sep=1; continue; fi
    if (( seen_sep )); then args+=("$a"); else envs+=("$a"); fi
  done
  : > "$LOG"
  : > "$DOCKER_LOG"
  RUN_RC=0
  env "${envs[@]}" bash "$BACKUP" "${args[@]}" > "$TMPROOT/out" 2>&1 || RUN_RC=$?
}

FAILURES=0
check() {  # check <description> <expected-rc> <actual-rc>
  if [[ "$3" == "$2" ]]; then
    echo "PASS: $1 (exit $3)"
  else
    echo "FAIL: $1 (expected exit $2, got $3)"
    sed 's/^/      /' "$TMPROOT/out" || true
    FAILURES=$(( FAILURES + 1 ))
  fi
}
assert() {  # assert <description> <condition...>
  local desc="$1"; shift
  if "$@"; then
    echo "PASS: $desc"
  else
    echo "FAIL: $desc"
    sed 's/^/      /' "$TMPROOT/out" || true
    FAILURES=$(( FAILURES + 1 ))
  fi
}
# verdict <description>: assert the status of the command just before it, on the
# same line. For this script's own helpers, so that ShellCheck sees the calls.
verdict() { local status=$?; assert "$1" test "$status" -eq 0; }
log_has()    { grep -q "event=$1" "$LOG"; }
log_lacks()  { ! grep -q "event=$1" "$LOG"; }
sqlite_log_has()   { grep -qF -- "$1" "$SQLITE_LOG"; }
sqlite_log_lacks() { ! grep -qF -- "$1" "$SQLITE_LOG"; }
docker_log_has()   { grep -qF -- "stop $1" "$DOCKER_LOG"; }

# ---------------------------------------------------------------------------
# Case a: a single-quote name is rejected; it is never copied and never reaches
# sqlite3. The name must end in .db so discovery finds it; the quote is exactly
# the character that used to break out of VACUUM INTO's SQL string.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
EVIL="evil'x.db"
: > "$SQLITE_LOG"
printf 'SQLite format 3\0not really' > "$REPO/hermes_data/${EVIL}"
run_backup "case-a"
check "case a: incomplete exit code" 3 "$RUN_RC"
log_has 'db_path_rejected'; verdict "case a: db_path_rejected emitted"
log_lacks 'backup_failed'; verdict "case a: backup_failed NOT emitted"
log_has 'backup_incomplete'; verdict "case a: backup_incomplete emitted"
assert "case a: raw name never logged"           bash -c "! grep -qF \"evil'x\" '$LOG'"
assert "case a: no database staged"              bash -c "[[ -z \"\$(find '$CAPTURE/databases/hermes_data' -type f 2>/dev/null)\" ]]"
assert "case a: name never reached sqlite3"      bash -c "! grep -qF 'ATTACH DATABASE' '$SQLITE_LOG'"
rm -f "$REPO/hermes_data/${EVIL}"

# ---------------------------------------------------------------------------
# Case a2: other hostile components -- glob chars, a leading dash and an
# embedded newline -- are rejected too, and none reaches sqlite3 or staging.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
: > "$SQLITE_LOG"
printf 'SQLite format 3\0' > "$REPO/hermes_data/star*.db"
printf 'SQLite format 3\0' > "$REPO/hermes_data/q?.db"
printf 'SQLite format 3\0' > "$REPO/hermes_data/-dash.db"
printf 'SQLite format 3\0' > "$REPO/hermes_data/$(printf 'new\nline').db"
run_backup "case-a2"
check "case a2: incomplete exit code" 3 "$RUN_RC"
log_has 'db_path_rejected'; verdict "case a2: db_path_rejected emitted"
log_lacks 'backup_failed'; verdict "case a2: backup_failed NOT emitted"
assert "case a2: no database staged"        bash -c "[[ -z \"\$(find '$CAPTURE/databases/hermes_data' -type f 2>/dev/null)\" ]]"
assert "case a2: no copy was ever opened"   bash -c "! grep -qE '(star|q\\?|dash)' '$SQLITE_LOG'"
rm -rf "$REPO/hermes_data"

# ---------------------------------------------------------------------------
# Case b: WAL fixture with uncheckpointed frames survives a paused copy
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
unset BACKUP_NO_PAUSE
mkwal "$REPO/hermes_data/wal.db" 5
run_backup "case-b"
check "case b: success exit code" 0 "$RUN_RC"
STAGED="$CAPTURE/databases/hermes_data/wal.db"
assert "case b: staged database exists"          test -f "$STAGED"
assert "case b: all rows kept through the copy"  bash -c "[[ \"\$( '$REAL_SQLITE3' '$STAGED' 'select count(*) from t;' 2>/dev/null )\" == 5 ]]"
log_has 'backup_success'; verdict "case b: backup_success emitted"
assert "case b: paused capture reported"         grep -qF 'Paused for point-in-time capture' "$TMPROOT/out"
assert "case b: no NUL warning"                  bash -c "! grep -q 'ignored null byte' '$TMPROOT/out'"
DOCKER_STOPPED=open-webui run_backup "case-b-stopped"
check "case b: stopped writer permits online backup" 0 "$RUN_RC"
assert "case b: stopped writer diagnosed" grep -qF 'Cannot confirm open-webui is running' "$TMPROOT/out"
assert "case b: no pause with a stopped writer" bash -c "! grep -q '^pause ' '$DOCKER_LOG'"
DOCKER_FAIL_PAUSE=open-webui run_backup "case-b-pause-failure"
check "case b: failed pause permits online backup" 0 "$RUN_RC"
assert "case b: failed pause diagnosed" grep -qF 'Docker pause failed for open-webui' "$TMPROOT/out"
assert "case b: first writer resumed on partial pause" grep -qx 'unpause open-webui' "$DOCKER_LOG"
assert "case b: fallback uses online capture" grep -qF 'Capturing SQLite databases online' "$TMPROOT/out"
assert "case b: daemon output is suppressed" bash -c "! grep -q 'sensitive daemon error' '$TMPROOT/out'"
DOCKER_INTERRUPT_PAUSE=open-webui run_backup "case-b-interrupt"
check "case b: TERM interrupts the backup" 143 "$RUN_RC"
assert "case b: TERM resumes first writer" grep -qx 'unpause open-webui' "$DOCKER_LOG"
assert "case b: TERM resumes in-flight pause" grep -qx 'unpause open-webui' "$DOCKER_LOG"
export BACKUP_NO_PAUSE=1

# ---------------------------------------------------------------------------
# Case c: unreadable directory -> no backup_failed, hermes_data_unreadable,
# exit 3. A permission case is only meaningful as a non-root user.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data/sub"
sqlite3 "$REPO/hermes_data/sub/ok.db" 'CREATE TABLE t(a);'
chmod 000 "$REPO/hermes_data/sub"
if [[ "$(id -u)" == "0" ]]; then
  echo "SKIP: case c (permission denied) cannot be exercised as root"
  chmod 755 "$REPO/hermes_data/sub"
else
  run_backup "case-c"
  chmod 755 "$REPO/hermes_data/sub"
  check "case c: incomplete exit code" 3 "$RUN_RC"
  log_has 'hermes_data_unreadable'; verdict "case c: hermes_data_unreadable emitted"
  log_lacks 'backup_failed'; verdict "case c: NO backup_failed emitted"
  assert "case c: no container was stopped"        bash -c "! grep -q '^stop ' '$DOCKER_LOG'"
fi

# ---------------------------------------------------------------------------
# Case d: a plain text file named *.db is skipped, with its reason
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
printf 'this is not a database\n' > "$REPO/hermes_data/notes.db"
printf 'SQLite format 3' > "$REPO/hermes_data/truncated.db"
printf 'SQLite format 3\377\0' > "$REPO/hermes_data/binary.db"
sqlite3 "$TMPROOT/outside.db" 'CREATE TABLE t(a);'
ln -s "$TMPROOT/outside.db" "$REPO/hermes_data/link.db"
: > "$SQLITE_LOG"
run_backup "case-d"
check "case d: success exit code" 0 "$RUN_RC"
log_has 'non_sqlite_db_skipped'; verdict "case d: non_sqlite_db_skipped emitted"
log_has 'backup_success'; verdict "case d: backup_success emitted"
assert "case d: notes.db not staged"            bash -c "[[ ! -e '$CAPTURE/databases/hermes_data/notes.db' ]]"
assert "case d: near-magic files not staged"     bash -c "[[ ! -e '$CAPTURE/databases/hermes_data/truncated.db' && ! -e '$CAPTURE/databases/hermes_data/binary.db' ]]"
sqlite_log_lacks 'link.db'; verdict "case d: database symlink never reaches SQLite"
assert "case d: database symlink not staged"     test ! -e "$CAPTURE/databases/hermes_data/link.db"

# ---------------------------------------------------------------------------
# Case e: a clean fixture gives backup_success
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/webui_data/webui.db" 'CREATE TABLE chat(id); INSERT INTO chat VALUES (1);'
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
for n in {1..20}; do cp "$REPO/hermes_data/state.db" "$REPO/hermes_data/state-$n.db"; done
run_backup "case-e"
check "case e: success exit code" 0 "$RUN_RC"
log_has 'backup_success'; verdict "case e: backup_success emitted"
log_lacks 'backup_incomplete'; verdict "case e: backup_incomplete NOT emitted"
check "case e: all 22 databases staged" 22 "$(find "$CAPTURE/databases" -type f | wc -l)"
assert "case e: no NUL warning"               bash -c "! grep -q 'ignored null byte' '$TMPROOT/out'"
assert "case e: intentional opt-out diagnosed" grep -qF 'Container pause disabled by BACKUP_NO_PAUSE=1' "$TMPROOT/out"

# ---------------------------------------------------------------------------
# Case f: online capture (pause impossible / BACKUP_NO_PAUSE=1) uses SQLite's
# .backup and preserves rows; VACUUM INTO is never invoked.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/online.db" 'CREATE TABLE t(a); INSERT INTO t VALUES (1),(2),(3);'
export BACKUP_NO_PAUSE=1
: > "$SQLITE_LOG"
run_backup "case-f"
check "case f: success exit code" 0 "$RUN_RC"
STAGED_ON="$CAPTURE/databases/hermes_data/online.db"
assert "case f: online database staged"   test -f "$STAGED_ON"
assert "case f: online rows preserved"    bash -c "[[ \"\$( '$REAL_SQLITE3' '$STAGED_ON' 'select count(*) from t;' 2>/dev/null )\" == 3 ]]"
sqlite_log_has '.backup "'; verdict "case f: .backup path used"
sqlite_log_lacks 'VACUUM INTO'; verdict "case f: VACUUM INTO never used"

# ---------------------------------------------------------------------------
# Case h: a database in the retained hermes_data tree cannot be captured. The
# tree has no writer (#565), so it is retried cold without stopping anything; it
# still fails, stays out of the snapshot and exits 3 -- never 1.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/keep.db" 'CREATE TABLE t(a); INSERT INTO t VALUES (1);'
printf 'SQLite format 3\0' > "$REPO/hermes_data/boom.db"
rm -f "$REPO/webui_data/webui.db"; mkdir -p "$REPO/webui_data"
sqlite3 "$REPO/webui_data/webui.db" 'CREATE TABLE chat(id); INSERT INTO chat VALUES (1);'
run_backup "case-h"
check "case h: incomplete exit code" 3 "$RUN_RC"
log_lacks 'backup_failed'; verdict "case h: NO backup_failed"
log_has 'backup_incomplete'; verdict "case h: backup_incomplete logged"
log_has 'cold_copy_failed'; verdict "case h: cold_copy_failed logged"
assert "case h: no container stopped"          bash -c "! grep -q '^stop ' '$DOCKER_LOG'"
assert "case h: boom.db not staged"            bash -c "[[ ! -e '$CAPTURE/databases/hermes_data/boom.db' ]]"
assert "case h: other hermes db still staged"  bash -c "[[ -f '$CAPTURE/databases/hermes_data/keep.db' ]]"
assert "case h: webui db still staged"         bash -c "[[ -f '$CAPTURE/databases/webui_data/webui.db' ]]"

# ---------------------------------------------------------------------------
# Case j: a webui_data database cannot be captured. Only open-webui may be
# stopped. Exit 3.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
export SQLITE_FAIL_MARKER=webui.db
run_backup "case-j"
unset SQLITE_FAIL_MARKER
check "case j: incomplete exit code" 3 "$RUN_RC"
docker_log_has 'open-webui'; verdict "case j: open-webui IS stopped"
log_lacks 'backup_failed'; verdict "case j: NO backup_failed"

# ---------------------------------------------------------------------------
# Case k: stopping open-webui fails. The cold copy is skipped (nothing may be
# copied while the database is still written) and the run is INCOMPLETE, not a
# failure. Exit 3, no backup_failed.
# ---------------------------------------------------------------------------
export SQLITE_FAIL_MARKER=webui.db
export DOCKER_FAIL_STOP=open-webui
run_backup "case-k"
unset SQLITE_FAIL_MARKER DOCKER_FAIL_STOP
check "case k: incomplete exit code" 3 "$RUN_RC"
log_lacks 'backup_failed'; verdict "case k: NO backup_failed"
log_has 'backup_incomplete'; verdict "case k: backup_incomplete logged"
assert "case k: stop failure recorded as incomplete reason" bash -c "grep -q 'cold_copy_stop_failed:open-webui' '$LOG'"
assert "case k: webui db not staged"                       bash -c "[[ ! -e '$CAPTURE/databases/webui_data/webui.db' ]]"

# ---------------------------------------------------------------------------
# Case g: SPLIT layout. APP, DATA, LOG and WORK are four separate temp dirs
# (plus a separate HOME). backup stages from DATA_DIR, writes nothing under
# APP_DIR, and restore --test restores a snapshot made with the DEFAULT layout.
# This exercises the shared path helper's relocation, not just the defaults.
# ---------------------------------------------------------------------------
SPLIT="$TMPROOT/split"
APP2="$SPLIT/app";  DATA2="$SPLIT/data"; LOG2="$SPLIT/log"; WORK2="$SPLIT/work"
HOME2="$SPLIT/home"
mkdir -p "$APP2/openhands" "$APP2/hermes" "$APP2/scripts" "$DATA2" "$LOG2" "$WORK2" "$HOME2"
# A minimal APP_DIR: compose files, the helper, and the backup/restore scripts.
cp -a "${REPO_SRC}/scripts/." "$APP2/scripts/"
cp -a "${REPO_SRC}/backup" "$APP2/backup"
: > "$APP2/docker-compose.yml"
sqlite3 "$DATA2/webui_data/webui.db" 'CREATE TABLE chat(id); INSERT INTO chat VALUES (1);' 2>/dev/null \
  || { mkdir -p "$DATA2/webui_data"; sqlite3 "$DATA2/webui_data/webui.db" 'CREATE TABLE chat(id); INSERT INTO chat VALUES (1);'; }
sqlite3 "$DATA2/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);' 2>/dev/null \
  || { mkdir -p "$DATA2/hermes_data"; sqlite3 "$DATA2/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'; }

# Snapshot the APP_DIR contents before the split run so we can prove it is
# untouched afterwards.
APP_BEFORE="$(find "$APP2" -mindepth 1 | sort)"

: > "$LOG"
rm -rf "$CAPTURE"
RUN_RC=0
env -u BACKUP_LOG HOME="$HOME2" \
    HAVEN_APP_DIR="$APP2" \
    HAVEN_DATA_DIR="$DATA2" \
    HAVEN_LOG_DIR="$LOG2" \
    HAVEN_WORK_DIR="$WORK2" \
    BACKUP_CONF_DIR="$CONF" \
    BACKUP_NO_PAUSE=1 \
    CAPTURE_DIR="$CAPTURE" \
    PATH="$STUB:$PATH" \
  bash "$APP2/backup/backup.sh" --non-interactive > "$TMPROOT/out" 2>&1 || RUN_RC=$?
check "case g: split-layout backup exit code" 0 "$RUN_RC"
assert "case g: database staged from DATA_DIR" \
  test -f "$CAPTURE/databases/webui_data/webui.db"
assert "case g: hermes db staged from DATA_DIR" \
  test -f "$CAPTURE/databases/hermes_data/state.db"
assert "case g: backup.log written under LOG_DIR" test -f "$LOG2/backup.log"
APP_AFTER="$(find "$APP2" -mindepth 1 | sort)"
assert "case g: nothing written under APP_DIR" test "$APP_BEFORE" = "$APP_AFTER"

# restore --test reads a DEFAULT-layout snapshot (CAPTURE) and writes only
# under WORK_DIR. The restic stub lays the snapshot down at --target.
RESTORE_RC=0
env -u BACKUP_LOG HOME="$HOME2" \
    HAVEN_APP_DIR="$APP2" \
    HAVEN_DATA_DIR="$DATA2" \
    HAVEN_LOG_DIR="$LOG2" \
    HAVEN_WORK_DIR="$WORK2" \
    BACKUP_CONF_DIR="$CONF" \
    SNAPSHOT_SRC="$CAPTURE" \
    PATH="$STUB:$PATH" "${VS_ENV[@]}" \
  bash "$APP2/backup/restore.sh" --test > "$TMPROOT/out" 2>&1 || RESTORE_RC=$?
check "case g: restore --test exit code" 0 "$RESTORE_RC"
assert "case g: restore log has restore_test_success" \
  bash -c "grep -q 'event=restore_test_success' '$LOG2/backup.log'"
assert "case g: restore test dir is removed afterwards" \
  test ! -e "$VS_DIR"
assert "case g: restore wrote nothing under APP_DIR" \
  bash -c "[[ \"\$(find '$APP2' -mindepth 1 | sort)\" == '$APP_BEFORE' ]]"

# Both identity eras select exact IDs and restore only into scratch. The
# existing captured SQLite fixture supplies the old/new application-relative
# format; tags and host paths do not alter that format.
for era in legacy canonical; do
  args_file="$TMPROOT/restore-${era}.args"
  restore_rc=0
  env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" \
      HAVEN_DATA_DIR="$DATA2" HAVEN_LOG_DIR="$LOG2" HAVEN_WORK_DIR="$WORK2" \
      BACKUP_CONF_DIR="$CONF" SNAPSHOT_SRC="$CAPTURE" RESTORE_ARGS="$args_file" \
      PATH="$STUB:$PATH" "${VS_ENV[@]}" \
    bash "$APP2/backup/restore.sh" --test --snapshot "${era}-fixture" > "$TMPROOT/out" 2>&1 || restore_rc=$?
  check "identity restore: ${era} exact-ID scratch integrity" 0 "$restore_rc"
  assert "identity restore: ${era} ID preserved after --test" grep -Fxq "${era}-fixture" "$args_file"
  assert "identity restore: ${era} includes canonical tag" grep -Fxq haven "$args_file"
  assert "identity restore: ${era} includes historical tag" grep -Fxq hybrid-ai "$args_file"
done

# Credential import must never override parsed mode, selection, paths or tools.
cp "$CONF/r2.env" "$TMPROOT/credentials.original"
cat >> "$CONF/r2.env" <<'EOF'
MODE=direct
TEST_RESTORE=0
SNAPSHOT_ID=wrong-snapshot
RESTORE_WORK=/must-not-be-used
HAVEN_DATA_DIR=/must-not-be-used
PATH=/must-not-be-used
_k=MODE
_v=direct
EOF
LIVE_BEFORE="$(find "$DATA2" -type f -exec sha256sum {} + | sort)"
mkdir -p "$WORK2/.restore-work"
printf 'retain\n' > "$WORK2/.restore-work/sentinel"
: > "$DOCKER_LOG"
run_safety_restore() {
  restore_rc=0
  rm -f "$TMPROOT/safety.args"
  env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" \
      HAVEN_DATA_DIR="$DATA2" HAVEN_LOG_DIR="$LOG2" HAVEN_WORK_DIR="$WORK2" \
      BACKUP_CONF_DIR="$CONF" SNAPSHOT_SRC="$CAPTURE" RESTORE_ARGS="$TMPROOT/safety.args" \
      RESTORE_EXTRACT_FAIL="${EXTRACT_FAIL:-0}" PATH="$STUB:$PATH" "${VS_ENV[@]}" \
    bash "$APP2/backup/restore.sh" "$@" > "$TMPROOT/out" 2>&1 || restore_rc=$?
  assert "restore safety: no confirmation or live restore message" \
    bash -c "! grep -Eq 'Type RESTORE|replace the live|Stopping all containers' '$TMPROOT/out'"
  assert "restore safety: no container actions" test ! -s "$DOCKER_LOG"
  assert "restore safety: live data unchanged" test "$LIVE_BEFORE" = "$(find "$DATA2" -type f -exec sha256sum {} + | sort)"
  assert "restore safety: normal workspace retained" grep -qx retain "$WORK2/.restore-work/sentinel"
}
previous_target=""
for variant in test-first snapshot-first test-only latest; do
  case "$variant" in
    test-first) options=(--test --keep --snapshot chosen-id); expected=chosen-id ;;
    snapshot-first) options=(--snapshot chosen-id --test --keep); expected=chosen-id ;;
    test-only) options=(--test --keep); expected=beef5678 ;;
    latest) options=(--latest --test --keep); expected=beef5678 ;;
  esac
  run_safety_restore "${options[@]}"
  check "restore safety: $variant succeeds despite credential overrides" 0 "$restore_rc"
  assert "restore safety: requested snapshot preserved" grep -Fxq "$expected" "$TMPROOT/safety.args"
  target="$(grep -A1 -Fx -- --target "$TMPROOT/safety.args" | tail -n1)"
  assert "restore safety: scratch destination" test "${target%/*}" = "$VS_DIR"
  assert "restore safety: private scratch permissions" test "$(stat -c %a "$target")" = 700
  assert "restore safety: unique scratch destination" test "$target" != "$previous_target"
  previous_target="$target"
done
for variant in invalid-id unknown missing-id empty-id flag-as-id; do
  case "$variant" in
    invalid-id) options=(--test --snapshot invalid-id) ;;
    unknown) options=(--test --unknown) ;;
    missing-id) options=(--test --snapshot) ;;
    empty-id) options=(--snapshot '' --test) ;;
    flag-as-id) options=(--snapshot --test) ;;
  esac
  run_safety_restore "${options[@]}"
  assert "restore safety: $variant fails" test "$restore_rc" -ne 0
done
EXTRACT_FAIL=1 run_safety_restore --test
assert "restore safety: extraction failure fails" test "$restore_rc" -ne 0
GOOD_CAPTURE="$CAPTURE"
CAPTURE="$TMPROOT/corrupt-snapshot"
mkdir -p "$CAPTURE/databases"
printf 'not a database\n' > "$CAPTURE/databases/corrupt.db"
run_safety_restore --test
assert "restore safety: integrity failure fails" test "$restore_rc" -ne 0
rm "$CAPTURE/databases/corrupt.db"
run_safety_restore --test
assert "restore safety: empty database set fails" test "$restore_rc" -ne 0
CAPTURE="$GOOD_CAPTURE"
cp "$TMPROOT/credentials.original" "$CONF/r2.env"

# A real pseudo-terminal exercises normal snapshot selection and cancellation.
# It must accept the chosen ID before the destructive confirmation is declined.
interactive_rc=0
printf 'chosen-id\nCANCEL\n' | \
  env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" \
      HAVEN_DATA_DIR="$DATA2" HAVEN_LOG_DIR="$LOG2" HAVEN_WORK_DIR="$WORK2" \
      BACKUP_CONF_DIR="$CONF" SNAPSHOT_SRC="$CAPTURE" RESTORE_ARGS="$TMPROOT/interactive.args" \
      PATH="$STUB:$PATH" \
  script -q -e -c "bash '$APP2/backup/restore.sh'" /dev/null \
    > "$TMPROOT/interactive.out" 2>&1 || interactive_rc=$?
assert "interactive restore: selected snapshot downloaded" grep -Fxq chosen-id "$TMPROOT/interactive.args"
assert "interactive restore: confirmation reached" grep -Fq 'Type RESTORE to proceed' "$TMPROOT/interactive.out"
assert "interactive restore: cancellation fails" test "$interactive_rc" -ne 0
assert "interactive restore: cancellation reported" grep -Fq 'Aborted by user' "$TMPROOT/interactive.out"
assert "interactive restore: cancellation stops no containers" test ! -s "$DOCKER_LOG"
assert "interactive restore: cancellation preserves live files" test "$LIVE_BEFORE" = "$(find "$DATA2" -type f -exec sha256sum {} + | sort)"

# #561: a full restore never downloads persona trees into the unencrypted
# .restore-work (it never uses them). The stub honours --exclude as restic does.
PERSONA_SNAP="$TMPROOT/persona-snapshot"
rm -rf "$PERSONA_SNAP"; cp -a "$CAPTURE" "$PERSONA_SNAP"
mkdir -p "$PERSONA_SNAP/files/personas/alpha/projects"
persona_restore_marker="haven-561-restore-marker-$RANDOM$RANDOM"
printf '%s\n' "$persona_restore_marker" > "$PERSONA_SNAP/files/personas/alpha/projects/secret.txt"
persona_restore() { # persona_restore <extra env...>; sets persona_restore_rc
  persona_restore_rc=0
  rm -rf "$WORK2/.restore-work"
  printf 'chosen-id\nCANCEL\n' | \
    env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" \
        HAVEN_DATA_DIR="$DATA2" HAVEN_LOG_DIR="$LOG2" HAVEN_WORK_DIR="$WORK2" \
        BACKUP_CONF_DIR="$CONF" SNAPSHOT_SRC="$PERSONA_SNAP" RESTORE_ARGS="$TMPROOT/persona-restore.args" \
        PATH="$STUB:$PATH" "$@" \
    script -q -e -c "bash '$APP2/backup/restore.sh'" /dev/null \
      > "$TMPROOT/persona-restore.out" 2>&1 || persona_restore_rc=$?
}
persona_restore
# Arguments are passed to the child shell.
assert "#561 full restore: the download excludes the persona trees" \
  bash -c 'grep -Fxq -- --exclude "$1" && grep -Fxq -- "/**/files/personas" "$1"' _ "$TMPROOT/persona-restore.args"
# Arguments are passed to the child shell.
assert "#561 full restore: no persona data reaches the unencrypted restore directory" \
  bash -c '[[ ! -e "$1" ]] || { ! grep -rqF "$2" "$1" && [[ -z "$(find "$1" -path "*/files/personas" -print -quit)" ]]; }' _ "$WORK2/.restore-work" "$persona_restore_marker"
assert "#561 full restore: it still reached the confirmation" grep -Fq 'Type RESTORE to proceed' "$TMPROOT/persona-restore.out"
persona_restore RESTORE_IGNORE_EXCLUDE=1
assert "#561 full restore: a persona tree that arrives anyway stops the restore" test "$persona_restore_rc" -ne 0
assert "#561 full restore: that stop is explained" grep -Fq 'unencrypted scratch storage' "$TMPROOT/persona-restore.out"
assert "#561 full restore: and the downloaded copy is removed" test ! -e "$WORK2/.restore-work"
# Arguments are passed to the child shell.
assert "#561 full restore: and nothing was confirmed" bash -c '! grep -Fq "Type RESTORE to proceed" "$1"' _ "$TMPROOT/persona-restore.out"

# ---------------------------------------------------------------------------
# Cases l-p: the stage/upload split (system-mode units call these flags).
# Everything stays offline: an empty CONF proves --stage-only loads no
# credentials, and the restic stub stands in for the network.
# ---------------------------------------------------------------------------
STAGE_WORK="$TMPROOT/stage-work"; mkdir -p "$STAGE_WORK"
STAGE="$STAGE_WORK/.backup-staging"
EMPTYCONF="$TMPROOT/emptyconf"; mkdir -p "$EMPTYCONF"

# Case l: --stage-only KEEPS the staging directory, writes STATUS complete,
# loads NO credentials (CONF points at an empty dir) and exits 0.
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/webui_data/webui.db" 'CREATE TABLE chat(id); INSERT INTO chat VALUES (1);'
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case l: --stage-only exit code" 0 "$RUN_RC"
assert "case l: staging directory kept"        test -d "$STAGE"
assert "case l: STATUS file written"           test -f "$STAGE/STATUS"
assert "case l: STATUS is complete"            bash -c "grep -qx 'status=complete' '$STAGE/STATUS'"
assert "case l: STATUS has a consistency word" bash -c "grep -qE '^consistency=(paused|online|cold)$' '$STAGE/STATUS'"
assert "case l: stage-only loaded no credentials" bash -c "! grep -q 'No credentials' '$TMPROOT/out'"

# Case l3: the owner record and the files beside it are staged, private (#684, #687).
rm -rf "$STAGE"; mkdir -p "$TMPROOT/owners"
for name in state limits resets ended relinks locks; do printf '{"file": "%s"}\n' "$name" > "$TMPROOT/owners/$name.json"; done
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 \
  HAVEN_OWNER_TEST=1 HAVEN_OWNER_STATE="$TMPROOT/owners/state.json" -- --non-interactive --stage-only
check "case l3: exit code" 0 "$RUN_RC"
for pair in state:owners limits:limits resets:resets ended:ended relinks:relinks locks:locks; do
  assert "case l3: ${pair%:*}.json is staged" cmp -s "$TMPROOT/owners/${pair%:*}.json" "$STAGE/env/persona-${pair#*:}.json"
  assert "case l3: ${pair%:*}.json is private" test "$(stat -c %a "$STAGE/env/persona-${pair#*:}.json")" = 600
done
rm -rf "$STAGE"; rm "$TMPROOT/owners/limits.json"; ln -s state.json "$TMPROOT/owners/limits.json"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 \
  HAVEN_OWNER_TEST=1 HAVEN_OWNER_STATE="$TMPROOT/owners/state.json" -- --non-interactive --stage-only
check "case l3: a linked limits file makes the run incomplete" 3 "$RUN_RC"
assert "case l3: and it is not followed" test ! -e "$STAGE/env/persona-limits.json"

# Case m: --stage-only with an uncapturable db leaves the run INCOMPLETE: STATUS
# says incomplete with a fixed reason code, and the exit is 3 (never 1).
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/keep.db" 'CREATE TABLE t(a); INSERT INTO t VALUES (1);'
printf 'SQLite format 3\0' > "$REPO/hermes_data/boom.db"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case m: incomplete --stage-only exit code" 3 "$RUN_RC"
assert "case m: staging kept"                       test -d "$STAGE"
assert "case m: STATUS is incomplete"               bash -c "grep -qx 'status=incomplete' '$STAGE/STATUS'"
assert "case m: STATUS carries a fixed reason code" bash -c "grep -qE '^reason=[A-Za-z_]+[:A-Za-z_]*$' '$STAGE/STATUS'"
assert "case m: raw db name never in STATUS"        bash -c "! grep -q 'boom' '$STAGE/STATUS'"

# Both upload entry points fail closed and keep raw probe output private.
for probe_case in 1:repository_access_unknown 10:repository_missing \
                  11:repository_lock_failed 12:repository_password_incorrect; do
  probe_rc="${probe_case%%:*}"
  reason="${probe_case#*:}"
  run_backup_env HAVEN_WORK_DIR="$STAGE_WORK" RESTIC_PROBE_RC="$probe_rc" -- --upload-only
  check "upload probe $probe_rc: backup fails" 1 "$RUN_RC"
  assert "upload probe $probe_rc: fixed reason and Restic status are logged" \
    grep -q "event=backup_failed .*reason=$reason restic_exit=$probe_rc" "$LOG"
  assert "upload probe $probe_rc: no secret, init advice or success" bash -c \
    "! grep -Ei 'synthetic|probe\.invalid|initializ|--init|backup_success' '$TMPROOT/out' '$LOG'"
done

run_backup_env RESTIC_PROBE_RC=1 --
check "combined probe: backup fails" 1 "$RUN_RC"
assert "combined probe: unknown access failure is logged" \
  grep -q 'event=backup_failed .*reason=repository_access_unknown restic_exit=1' "$LOG"
assert "combined probe: no secret, init advice or success" bash -c \
  "! grep -Ei 'synthetic|probe\.invalid|initializ|--init|backup_success' '$TMPROOT/out' '$LOG'"
assert "probe failures: Restic init was never called" test ! -e "${CAPTURE_DIR}.unexpected-init"

# Case n: --upload-only refuses when the staging directory / STATUS is missing.
rm -rf "$STAGE"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$STAGE_WORK" -- --non-interactive --upload-only
check "case n: --upload-only refuses without staging" 1 "$RUN_RC"
assert "case n: refusal names the missing staging" bash -c "grep -qi 'staging' '$TMPROOT/out'"

# Case n2: staging exists but STATUS is missing -- also refused.
rm -rf "$STAGE"; mkdir -p "$STAGE"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$STAGE_WORK" -- --non-interactive --upload-only
check "case n2: --upload-only refuses without STATUS" 1 "$RUN_RC"
assert "case n2: refusal names the missing STATUS" bash -c "grep -qi 'STATUS' '$TMPROOT/out'"

# Case o: a complete --stage-only run followed by --upload-only: the upload
# succeeds, the staging directory is removed, and the exit is 0.
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case o: stage complete" 0 "$RUN_RC"
assert "case o: staging present before upload" test -d "$STAGE"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$STAGE_WORK" -- --non-interactive --upload-only
check "case o: --upload-only exit code" 0 "$RUN_RC"
assert "case o: staging REMOVED after successful upload" bash -c "[[ ! -d '$STAGE' ]]"
log_has 'backup_success'; verdict "case o: complete:true tag used"

# Case p: --upload-only of an INCOMPLETE capture still uploads but exits 3, and
# the snapshot is tagged complete:false.
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/keep.db" 'CREATE TABLE t(a); INSERT INTO t VALUES (1);'
printf 'SQLite format 3\0' > "$REPO/hermes_data/boom.db"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case p: stage incomplete exit code" 3 "$RUN_RC"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$STAGE_WORK" -- --non-interactive --upload-only
check "case p: --upload-only incomplete exit code" 3 "$RUN_RC"
assert "case p: staging removed after upload" bash -c "[[ ! -d '$STAGE' ]]"
log_has 'backup_incomplete'; verdict "case p: backup_incomplete emitted"

# ---------------------------------------------------------------------------
# Case q: CREDENTIALS_DIRECTORY. When systemd sets it, backup.sh reads r2.env
# and repo-password from there and NOT from BACKUP_CONF_DIR.
# ---------------------------------------------------------------------------
CRED="$TMPROOT/cred"; mkdir -p "$CRED"
cp "$CONF/r2.env" "$CRED/r2.env"; chmod 600 "$CRED/r2.env"
cp "$CONF/repo-password" "$CRED/repo-password"; chmod 600 "$CRED/repo-password"
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" CREDENTIALS_DIRECTORY="$CRED" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case q: credentials-directory run exit code" 0 "$RUN_RC"
log_has 'backup_success'; verdict "case q: credentials read from CREDENTIALS_DIRECTORY"

# ---------------------------------------------------------------------------
# Case r: BACKUP_CONTAINER_CONTROL=external. backup.sh must issue NO docker
# command at all; it reads the paused list and host facts from the runtime dir.
# ---------------------------------------------------------------------------
CONTROL_RUN="$TMPROOT/control-run"; mkdir -p "$CONTROL_RUN/host-info"
printf 'open-webui\n' > "$CONTROL_RUN/paused"
chmod 600 "$CONTROL_RUN/paused"
printf '27.0.0\n' > "$CONTROL_RUN/host-info/platform-docker.txt"
printf 'llama3:latest\n' > "$CONTROL_RUN/host-info/ollama-models.txt"
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_CONTAINER_CONTROL=external BACKUP_CONTROL_RUN_DIR="$CONTROL_RUN" -- --non-interactive --stage-only
check "case r: external-control --stage-only exit code" 0 "$RUN_RC"
assert "case r: NO docker command was called in external mode" bash -c "[[ ! -s '$DOCKER_LOG' ]]"
assert "case r: CONSISTENCY is paused from the runtime file" bash -c "grep -qx 'consistency=paused' '$STAGE/STATUS'"
assert "case r: host facts copied into staging/host" bash -c "[[ -f '$STAGE/host/platform-docker.txt' ]]"
assert "case r: docker version came from the helper file" bash -c "grep -qx 'docker=27.0.0' '$STAGE/host/platform.txt'"
# os= is read from os-release as text, and matches what sourcing it gave.
eval "$(sed -n '/^os_pretty_name() {/,/^}/p' "$BACKUP")"
OS_FIX="$TMPROOT/os-release"
os_case() {  # DESCRIPTION EXPECTED FILE-CONTENT
  printf '%s\n' "$3" > "$OS_FIX"
  assert "case r: os-release $1" test "$(os_pretty_name "$OS_FIX")" = "$2"
}
os_case "double-quoted" 'Debian GNU/Linux 13 (trixie)' $'NAME=x\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian'
os_case "single-quoted" "Fixture \$HOME OS" "PRETTY_NAME='Fixture \$HOME OS'"
os_case "unquoted" 'Fixture' 'PRETTY_NAME=Fixture'
cat > "$OS_FIX.escaped" <<'EOF'
PRETTY_NAME="a \"b\" \$c \\d \`e\`"
EOF
os_case "escapes" "a \"b\" \$c \\d \`e\`" "$(cat "$OS_FIX.escaped")"
os_case "is never executed" "\$(touch $TMPROOT/os-ran)" "PRETTY_NAME=\"\$(touch $TMPROOT/os-ran)\""
assert "case r: os-release ran nothing" test ! -e "$TMPROOT/os-ran"
os_case "without PRETTY_NAME" unknown 'NAME=x'
os_case "with an empty value" unknown 'PRETTY_NAME=""'
os_case "oversized" unknown $'PRETTY_NAME=x\n'"$(head -c 70000 /dev/zero | tr '\0' '#')"
assert "case r: os-release missing" test "$(os_pretty_name "$TMPROOT/none")" = unknown
assert "case r: platform.txt names this host's os" grep -qxF \
  "os=$(os_pretty_name /etc/os-release)" "$STAGE/host/platform.txt"
: > "$CONTROL_RUN/paused"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_CONTAINER_CONTROL=external BACKUP_CONTROL_RUN_DIR="$CONTROL_RUN" -- --non-interactive --stage-only
check "case r: external backup with an empty pause record succeeds" 0 "$RUN_RC"
assert "case r: an empty record is not a pause" grep -qx 'consistency=online' "$STAGE/STATUS"
assert "case r: external online backup issues no Docker command" test ! -s "$DOCKER_LOG"

# ---------------------------------------------------------------------------
# Cases s1-s3: the capture guard regression. On a bootstrapped host the
# haven-backup account's HOME is its work directory, so with
# CREDENTIALS_DIRECTORY and both credential-dir settings unset the default
# HAVEN_BACKUP_CRED_DIR lands INSIDE HAVEN_WORK_DIR. The capture
# (--stage-only) reads no credential, so it must run clean; every phase that
# DOES read a credential must still refuse that placement.
# ---------------------------------------------------------------------------
# Case s1: --stage-only with HOME inside the work tree exits 0, writes
# status=complete, and never prints the guard message. This is the exact shape
# of the live failure; it FAILS on unpatched main with "BACKUP_CONF_DIR is
# inside". BACKUP_CONF_DIR and HAVEN_BACKUP_CRED_DIR are unset, so the
# credential dir defaults to $HOME/.config/haven-backup, inside WORK_DIR.
rm -rf "$REPO/hermes_data" "$STAGE"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env -u BACKUP_CONF_DIR -u HAVEN_BACKUP_CRED_DIR HOME="$STAGE_WORK" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case s1: capture on a bootstrapped host exit code" 0 "$RUN_RC"
assert "case s1: STATUS is complete"         bash -c "grep -qx 'status=complete' '$STAGE/STATUS'"
assert "case s1: guard message NOT printed"  bash -c "! grep -q 'is inside' '$TMPROOT/out'"

# Case s2: the SAME placement still REFUSES (exit 1, guard message) for every
# phase that reads a credential: --upload-only, no phase flag, and --dry-run.
for _phase_args in "--upload-only" "" "--dry-run"; do
  rm -rf "$STAGE"; mkdir -p "$STAGE"
  # word-splitting the phase args is intended
  run_backup_env -u BACKUP_CONF_DIR -u HAVEN_BACKUP_CRED_DIR HOME="$STAGE_WORK" HAVEN_WORK_DIR="$STAGE_WORK" -- --non-interactive $_phase_args
  check "case s2: guard fires for '${_phase_args:-<none>}'" 1 "$RUN_RC"
  assert "case s2: guard message for '${_phase_args:-<none>}'" \
    bash -c "grep -q 'HAVEN_BACKUP_CRED_DIR is inside' '$TMPROOT/out'"
done
unset _phase_args

# ---------------------------------------------------------------------------
# Cases s3-s6: defect 4 -- a manual SYSTEM-mode run must read credentials from
# HAVEN_BACKUP_CRED_DIR, not BACKUP_CONF_DIR. Fixtures are ordinary 0600
# files with dummy values (not permission tests), so these pass as root or as an
# unprivileged uid.
# ---------------------------------------------------------------------------
SYSCONF="$TMPROOT/sysconf"; mkdir -p "$SYSCONF"
SYSCRED="$TMPROOT/syscred"; mkdir -p "$SYSCRED"
printf 'RESTIC_REPOSITORY=s3:https://example.invalid/bucket\nAWS_ACCESS_KEY_ID=test\nAWS_SECRET_ACCESS_KEY=test\n' > "$SYSCRED/r2.env"
printf 'test-password\n' > "$SYSCRED/repo-password"
chmod 600 "$SYSCRED/r2.env" "$SYSCRED/repo-password"

# Case s3: backup.sh full run reads ${HAVEN_BACKUP_CRED_DIR} and logs
# backup_success, with the files ONLY there (BACKUP_CONF_DIR is empty).
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCRED" BACKUP_CONF_DIR="$SYSCONF" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case s3: system-mode backup exit code" 0 "$RUN_RC"
log_has 'backup_success'; verdict "case s3: backup_success logged"

# Case s4: with the files ONLY in BACKUP_CONF_DIR (empty cred dir), backup.sh
# dies naming the HAVEN_BACKUP_CRED_DIR path.
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
run_backup_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCONF" BACKUP_CONF_DIR="$SYSCRED" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case s4: backup refuses without cred-dir files" 1 "$RUN_RC"
assert "case s4: refusal names the cred-dir path" \
  bash -c "grep -qF 'No credentials at ${SYSCONF}/r2.env' '$TMPROOT/out'"

# Case s5: restore.sh gets PAST its credential checks when the files are in
# HAVEN_BACKUP_CRED_DIR. The restic stub reports snapshots successfully, so
# an EMPTY snapshot list is the earliest observable point the harness reaches;
# the credential checks must not have killed it.
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
run_restore_env() {  # run_restore_env <env K=V...> -- <restore args...>
  local -a envs=() args=()
  local seen_sep=0
  for a in "$@"; do
    if [[ "$a" == "--" ]]; then seen_sep=1; continue; fi
    if (( seen_sep )); then args+=("$a"); else envs+=("$a"); fi
  done
  RUN_RC=0
  env "${VS_ENV[@]}" "${envs[@]}" bash "$REPO/backup/restore.sh" "${args[@]}" > "$TMPROOT/out" 2>&1 || RUN_RC=$?
}
run_restore_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCRED" BACKUP_CONF_DIR="$SYSCONF" -- --list
assert "case s5: restore did not die with 'No credentials'" bash -c "! grep -q 'No credentials' '$TMPROOT/out'"
assert "case s5: restore did not die with 'No repository password'" bash -c "! grep -q 'No repository password' '$TMPROOT/out'"

# Case s6: with the files ONLY in BACKUP_CONF_DIR, restore.sh dies naming the
# HAVEN_BACKUP_CRED_DIR path.
run_restore_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCONF" BACKUP_CONF_DIR="$SYSCRED" -- --list
check "case s6: restore refuses without cred-dir files" 1 "$RUN_RC"
assert "case s6: refusal names the cred-dir path" \
  bash -c "grep -qF 'No credentials at ${SYSCONF}/r2.env' '$TMPROOT/out'"

# Case s7: a HAVEN_BACKUP_CRED_DIR inside HAVEN_DATA_DIR is refused by
# BOTH scripts (backup.sh non-stage, restore.sh) with exit 1.
INSIDE_CRED="$DATA2/cred-inside"; mkdir -p "$INSIDE_CRED"
cp "$SYSCRED/r2.env" "$INSIDE_CRED/r2.env"; chmod 600 "$INSIDE_CRED/r2.env"
cp "$SYSCRED/repo-password" "$INSIDE_CRED/repo-password"; chmod 600 "$INSIDE_CRED/repo-password"
run_backup_env HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" HAVEN_WORK_DIR="$WORK2" HAVEN_BACKUP_CRED_DIR="$INSIDE_CRED" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case s7: backup refuses a cred dir inside DATA_DIR" 1 "$RUN_RC"
assert "case s7: backup guard names the setting" \
  bash -c "grep -q 'HAVEN_BACKUP_CRED_DIR is inside' '$TMPROOT/out'"
run_restore_env HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" HAVEN_WORK_DIR="$WORK2" HAVEN_BACKUP_CRED_DIR="$INSIDE_CRED" -- --list
check "case s7: restore refuses a cred dir inside DATA_DIR" 1 "$RUN_RC"
assert "case s7: restore guard names the setting" \
  bash -c "grep -q 'HAVEN_BACKUP_CRED_DIR is inside' '$TMPROOT/out'"

# ---------------------------------------------------------------------------
# Cases t1-t5: defect D4 -- the credential mode check. A systemd
# LoadCredential= copy under $CREDENTIALS_DIRECTORY is materialised 0400/0440
# root-owned and recreated each start; it can never be chmod 600. Accept 0400
# and 0440 there, while a file sourced from HAVEN_BACKUP_CRED_DIR still has
# to be exactly 0600. The failure message is mode-aware: no impossible chmod
# advice on the systemd path.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'

# Case t1: a systemd credential copy at 0400 PASSES (fails on base with
# "expected 600", exit 1).
CRED400="$TMPROOT/cred400"; mkdir -p "$CRED400"
cp "$CONF/r2.env" "$CRED400/r2.env"; chmod 400 "$CRED400/r2.env"
cp "$CONF/repo-password" "$CRED400/repo-password"; chmod 400 "$CRED400/repo-password"
run_backup_env CREDENTIALS_DIRECTORY="$CRED400" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case t1: systemd copy at 0400 passes" 0 "$RUN_RC"
log_has 'backup_success'; verdict "case t1: backup_success logged"

# Case t2: a systemd credential copy at 0440 PASSES (fails on base, exit 1).
CRED440="$TMPROOT/cred440"; mkdir -p "$CRED440"
cp "$CONF/r2.env" "$CRED440/r2.env"; chmod 440 "$CRED440/r2.env"
cp "$CONF/repo-password" "$CRED440/repo-password"; chmod 440 "$CRED440/repo-password"
run_backup_env CREDENTIALS_DIRECTORY="$CRED440" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case t2: systemd copy at 0440 passes" 0 "$RUN_RC"
log_has 'backup_success'; verdict "case t2: backup_success logged"

# Case t3: a USER-MODE (HAVEN_BACKUP_CRED_DIR) file at 0644 still dies, and
# the message keeps the chmod advice.
chmod 644 "$SYSCRED/r2.env"
run_backup_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCRED" BACKUP_CONF_DIR="$SYSCONF" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case t3: user-mode file at 0644 refused" 1 "$RUN_RC"
assert "case t3: refusal keeps the chmod advice" \
  bash -c "grep -q 'expected 600. Fix with: chmod 600' '$TMPROOT/out'"
chmod 600 "$SYSCRED/r2.env"

# Case t4: a USER-MODE file at 0400 also dies -- the 0400/0440 relaxation is
# ONLY for the systemd path.
chmod 400 "$SYSCRED/r2.env"
run_backup_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSCRED" BACKUP_CONF_DIR="$SYSCONF" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case t4: user-mode file at 0400 refused" 1 "$RUN_RC"
assert "case t4: refusal keeps the chmod advice" \
  bash -c "grep -q 'expected 600. Fix with: chmod 600' '$TMPROOT/out'"
chmod 600 "$SYSCRED/r2.env"

# Case t5: a systemd-path file whose mode is neither accepted (0644) dies with a
# message that contains NO impossible chmod advice.
CRED644="$TMPROOT/cred644"; mkdir -p "$CRED644"
cp "$CONF/r2.env" "$CRED644/r2.env"; chmod 644 "$CRED644/r2.env"
cp "$CONF/repo-password" "$CRED644/repo-password"; chmod 644 "$CRED644/repo-password"
run_backup_env CREDENTIALS_DIRECTORY="$CRED644" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case t5: systemd-path bad mode refused" 1 "$RUN_RC"
assert "case t5: systemd-path message has no chmod advice" \
  bash -c "! grep -q 'chmod' '$TMPROOT/out'"
assert "case t5: systemd-path message names the real rule" \
  bash -c "grep -q 'must be 0400 or 0440' '$TMPROOT/out'"

# Cases u1/u2: the backup log's mode follows the backup mode. The status
# container reads this file as a NON-owner, so system mode must be group
# readable (0640) and user mode must stay exactly 0600 -- never 0644 either way.
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup "case-u1"
check "case u1: user-mode run succeeds" 0 "$RUN_RC"
assert "case u1: user-mode log is 0600" \
  bash -c "[[ \"\$(stat -c '%a' '$LOG')\" == 600 ]]"
SYSU="$TMPROOT/cred-u"; mkdir -p "$SYSU"
cp "$CONF/r2.env" "$SYSU/r2.env"; chmod 600 "$SYSU/r2.env"
cp "$CONF/repo-password" "$SYSU/repo-password"; chmod 600 "$SYSU/repo-password"
run_backup_env HAVEN_BACKUP_MODE=system HAVEN_BACKUP_CRED_DIR="$SYSU" BACKUP_NO_PAUSE=1 -- --non-interactive
check "case u2: system-mode run succeeds" 0 "$RUN_RC"
assert "case u2: system-mode log is 0640" \
  bash -c "[[ \"\$(stat -c '%a' '$LOG')\" == 640 ]]"
assert "case u2: system-mode log is NOT world-readable" \
  bash -c "[[ \"\$(stat -c '%a' '$LOG')\" != 644 ]]"

# ---------------------------------------------------------------------------
# Case v2: --dry-run must exercise the capture path and report, not abort.
#
# Regression guarded: the dry-run report once ran BEFORE stage_backup(), while
# STAGED_MB is assigned only inside stage_backup(), so under `set -Eeuo
# pipefail` the report aborted with "STAGED_MB: unbound variable". v2 requires
# exit 0, the rendered staged size and tree, and no unbound-variable error.
# ---------------------------------------------------------------------------
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'

rm -rf "$CAPTURE"
run_backup_env BACKUP_NO_PAUSE=1 -- --non-interactive --dry-run
check "case v2: fixed --dry-run exits 0" 0 "$RUN_RC"
assert "case v2: no unbound-variable abort" \
  bash -c "! grep -q 'unbound variable' '$TMPROOT/out'"
assert "case v2: fixed run prints the dry-run line" \
  bash -c "grep -qF 'Dry run -- nothing will be uploaded.' '$TMPROOT/out'"
assert "case v2: fixed run prints the staged size" \
  bash -c "grep -qE 'Staged [0-9?]+ MB:' '$TMPROOT/out'"
assert "case v2: fixed run lists the staged tree" \
  bash -c "grep -qE '^    [df] ' '$TMPROOT/out'"
assert "case v2: fixed run names the repository" \
  bash -c "grep -qF 'Repository: s3:https://example.invalid/bucket' '$TMPROOT/out'"
# Nothing was uploaded: this harness's restic stub copies the staging dir aside
# on 'backup', so an empty CAPTURE proves upload_backup() never ran.
assert "case v2: fixed --dry-run uploaded nothing" \
  bash -c "[[ ! -d '$CAPTURE' ]]"

# ---------------------------------------------------------------------------
# Cases w1-w3: backups/ is never captured into backups (self-recursion).
#
# Behaviour, not source text: the REAL capture entry point (--stage-only) runs
# over a synthetic hermes_data tree and the staged tree is inspected. The tree
# has a top-level and two nested backups/ directories, plus similarly named
# directories that MUST survive. Each backups/ holds a plain file AND a SQLite
# database, because hermes_data is captured by two independent traversals:
#   - rsync stages ordinary files under files/hermes_data/ (*.db excluded)
#   - find discovers databases, snapshotted under databases/hermes_data/
# so disabling the exclusion in either traversal leaks into the staged tree.
# ---------------------------------------------------------------------------
W_WORK="$TMPROOT/w-work"
W_STAGE="$W_WORK/.backup-staging"
W_DATA="$REPO/hermes_data"
rm -rf "$W_DATA" "$W_WORK"
mkdir -p "$W_WORK" "$W_DATA/backups" "$W_DATA/profiles/p1/backups" \
  "$W_DATA/workspace/proj/backups" "$W_DATA/backups-notes" "$W_DATA/profiles/p1/my-backups"
for d in backups profiles/p1/backups workspace/proj/backups; do
  printf 'archived copy\n' > "$W_DATA/$d/old.txt"
  sqlite3 "$W_DATA/$d/snap.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
done
printf 'keep me\n' > "$W_DATA/backups-notes/keep.txt"
printf 'keep me too\n' > "$W_DATA/profiles/p1/my-backups/keep.txt"
sqlite3 "$W_DATA/backups-notes/notes.db" 'CREATE TABLE n(k); INSERT INTO n VALUES (42);'
sqlite3 "$W_DATA/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'

run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$W_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case w1: capture over a tree with backups/ exits 0" 0 "$RUN_RC"
W_FILES="$W_STAGE/files/hermes_data"
W_DBS="$W_STAGE/databases/hermes_data"
# w1: nothing from any backups/ directory is staged, by either traversal.
for d in backups profiles/p1/backups; do
  assert "case w1: file traversal does not stage $d/" test ! -e "$W_FILES/$d"
  assert "case w1: database discovery does not stage $d/" test ! -e "$W_DBS/$d"
done
# A workspace holds the user's own projects: its backups/ is user data (#560).
assert "case w1: a workspace project's backups/ file is staged" \
  cmp -s "$W_DATA/workspace/proj/backups/old.txt" "$W_FILES/workspace/proj/backups/old.txt"
assert "case w1: a workspace project's backups/ database is snapshotted" \
  bash -c "[[ \"\$('$REAL_SQLITE3' '$W_DBS/workspace/proj/backups/snap.db' 'SELECT k FROM s')\" == 1 ]]"
assert "case w1: no backups directory outside a workspace in staging" \
  bash -c "[[ -z \"\$(find '$W_STAGE' -name backups -not -path '*/workspace/*' -print -quit)\" ]]"
# w2: similarly named directories survive both traversals, with their content.
assert "case w2: backups-notes/keep.txt is staged intact" \
  cmp -s "$W_DATA/backups-notes/keep.txt" "$W_FILES/backups-notes/keep.txt"
assert "case w2: nested my-backups/keep.txt is staged intact" \
  cmp -s "$W_DATA/profiles/p1/my-backups/keep.txt" "$W_FILES/profiles/p1/my-backups/keep.txt"
assert "case w2: backups-notes/notes.db is snapshotted with its row" \
  bash -c "[[ \"\$('$REAL_SQLITE3' '$W_DBS/backups-notes/notes.db' 'SELECT k FROM n')\" == 42 ]]"
# w3: ordinary durable state alongside is still captured.
assert "case w3: state.db is snapshotted" test -f "$W_DBS/state.db"
assert "case w3: STATUS is complete" bash -c "grep -qx 'status=complete' '$W_STAGE/STATUS'"

# w4: inside a workspace only rebuildable content and live SQLite files are
# left out. Everything a project may own is captured, at any depth, in the shared
# workspace and in a profile workspace.
rm -rf "$W_DATA" "$W_WORK"; mkdir -p "$W_WORK"
for ws in workspace profiles/p1/workspace; do
  for d in tools cache runtime logs installs lsp backups .git deep/nested/tools; do
    mkdir -p "$W_DATA/$ws/proj/$d"
    printf 'user data %s\n' "$d" > "$W_DATA/$ws/proj/$d/keep.txt"
  done
  printf 'lock\n' > "$W_DATA/$ws/proj/Cargo.lock"
  printf 'poetry\n' > "$W_DATA/$ws/proj/deep/poetry.lock"
  printf 'log\n' > "$W_DATA/$ws/proj/build.log"
  printf 'notes\n' > "$W_DATA/$ws/proj/work-journal"
  # rebuildable content and live SQLite files stay out
  mkdir -p "$W_DATA/$ws/proj/node_modules/x" "$W_DATA/$ws/proj/venv" "$W_DATA/$ws/proj/.venv" \
    "$W_DATA/$ws/proj/__pycache__" "$W_DATA/$ws/proj/.cache"
  for d in node_modules/x venv .venv __pycache__ .cache; do
    printf 'rebuild\n' > "$W_DATA/$ws/proj/$d/junk.txt"
    sqlite3 "$W_DATA/$ws/proj/$d/junk.db" 'CREATE TABLE j(k);'
  done
  printf 'bytecode\n' > "$W_DATA/$ws/proj/mod.pyc"
  # databases at the same places the files sit: logs/, tools/, backups/
  for d in logs tools backups; do
    sqlite3 "$W_DATA/$ws/proj/$d/app.db" "CREATE TABLE a(k); INSERT INTO a VALUES ('$ws-$d');"
  done
done
sqlite3 "$W_DATA/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
# Outside a workspace today's list still applies, including *.lock and logs/.
mkdir -p "$W_DATA/logs" "$W_DATA/profiles/p1/logs"
printf 'x\n' > "$W_DATA/logs/a.txt"; printf 'x\n' > "$W_DATA/profiles/p1/logs/a.txt"
printf 'x\n' > "$W_DATA/outside.lock"; printf 'x\n' > "$W_DATA/outside.log"
sqlite3 "$W_DATA/logs/out.db" 'CREATE TABLE o(k);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$W_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case w4: capture over workspaces exits 0" 0 "$RUN_RC"
W_FILES="$W_STAGE/files/hermes_data"
W_DBS="$W_STAGE/databases/hermes_data"
for ws in workspace profiles/p1/workspace; do
  for d in tools cache runtime logs installs lsp backups .git deep/nested/tools; do
    assert "case w4: $ws/proj/$d/ is staged" cmp -s "$W_DATA/$ws/proj/$d/keep.txt" "$W_FILES/$ws/proj/$d/keep.txt"
  done
  for f in Cargo.lock deep/poetry.lock build.log work-journal; do
    assert "case w4: $ws/proj/$f is staged" cmp -s "$W_DATA/$ws/proj/$f" "$W_FILES/$ws/proj/$f"
  done
  for d in logs tools backups; do
    assert "case w4: $ws/proj/$d/app.db is snapshotted (find follows rsync)" \
      bash -c "[[ \"\$('$REAL_SQLITE3' '$W_DBS/$ws/proj/$d/app.db' 'SELECT k FROM a')\" == '$ws-$d' ]]"
  done
  for d in node_modules venv .venv __pycache__ .cache; do
    assert "case w4: $ws/proj/$d/ rebuildable content is not staged" \
      bash -c "[[ ! -e '$W_FILES/$ws/proj/$d' && ! -e '$W_DBS/$ws/proj/$d' ]]"
  done
  assert "case w4: $ws/proj/mod.pyc is not staged" test ! -e "$W_FILES/$ws/proj/mod.pyc"
  # live SQLite files come only from the database step, never as a raw copy
  assert "case w4: no raw database file under files/ for $ws" \
    bash -c "[[ -z \"\$(find '$W_FILES/$ws' -name '*.db' -print -quit)\" ]]"
done
assert "case w4: outside a workspace logs/ is still dropped" \
  bash -c "[[ ! -e '$W_FILES/logs' && ! -e '$W_FILES/profiles/p1/logs' && ! -e '$W_DBS/logs' ]]"
assert "case w4: outside a workspace *.lock and *.log are still dropped" \
  bash -c "[[ ! -e '$W_FILES/outside.lock' && ! -e '$W_FILES/outside.log' ]]"
assert "case w4: STATUS is complete" bash -c "grep -qx 'status=complete' '$W_STAGE/STATUS'"

# w5: a non-SQLite file with a database name is copied as a plain file (it is
# excluded from rsync by name and skipped by the database step).
printf 'plain text, not sqlite\n' > "$W_DATA/notes.db"
printf 'plain too\n' > "$W_DATA/workspace/proj/export.db"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$W_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case w5: capture with non-SQLite *.db exits 0" 0 "$RUN_RC"
assert "case w5: outside file copied as a plain file" cmp -s "$W_DATA/notes.db" "$W_FILES/notes.db"
assert "case w5: workspace file copied as a plain file" \
  cmp -s "$W_DATA/workspace/proj/export.db" "$W_FILES/workspace/proj/export.db"
assert "case w5: not staged as a database snapshot" test ! -e "$W_DBS/notes.db"
log_has 'non_sqlite_db_skipped'; verdict "case w5: skipped-as-database event is still logged"
rm -f "$W_DATA/notes.db" "$W_DATA/workspace/proj/export.db"

# w6: the rest of webui_data is captured by exclusion. Model caches and the
# legacy caddy tree stay out; other SQLite databases are snapshotted.
WU="$REPO/webui_data"
mkdir -p "$WU/uploads" "$WU/vector_db/u1" "$WU/cache/embedding" "$WU/models" "$WU/caddy/caddy" "$WU/docs" "$WU/extra"
printf 'upload\n' > "$WU/uploads/a file.txt"
printf 'bin\n' > "$WU/vector_db/u1/data.bin"
printf 'model\n' > "$WU/cache/embedding/m.bin"
printf 'model\n' > "$WU/models/m.bin"
printf 'acme\n' > "$WU/caddy/caddy/key.pem"
printf 'doc\n' > "$WU/docs/readme.md"
printf 'secret-looking\n' > "$WU/.webui_secret_key"
sqlite3 "$WU/extra/other.db" 'CREATE TABLE o(k); INSERT INTO o VALUES (7);'
sqlite3 "$WU/vector_db/chroma.sqlite3" 'CREATE TABLE c(k);'
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$W_WORK" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case w6: capture with a full webui_data exits 0" 0 "$RUN_RC"
W_WF="$W_STAGE/files/webui_data"
assert "case w6: uploads are staged" cmp -s "$WU/uploads/a file.txt" "$W_WF/uploads/a file.txt"
assert "case w6: vector data is staged" cmp -s "$WU/vector_db/u1/data.bin" "$W_WF/vector_db/u1/data.bin"
assert "case w6: other durable webui_data is staged" cmp -s "$WU/docs/readme.md" "$W_WF/docs/readme.md"
assert "case w6: the dot files are staged" cmp -s "$WU/.webui_secret_key" "$W_WF/.webui_secret_key"
assert "case w6: model caches are not staged" bash -c "[[ ! -e '$W_WF/cache' && ! -e '$W_WF/models' ]]"
assert "case w6: the legacy caddy tree is not staged" bash -c "[[ ! -e '$W_WF/caddy' && ! -e '$W_STAGE/databases/webui_data/caddy' ]]"
assert "case w6: webui.db is snapshotted" test -f "$W_STAGE/databases/webui_data/webui.db"
assert "case w6: chroma.sqlite3 is snapshotted" test -f "$W_STAGE/databases/webui_data/vector_db/chroma.sqlite3"
assert "case w6: another webui_data database is snapshotted" \
  bash -c "[[ \"\$('$REAL_SQLITE3' '$W_STAGE/databases/webui_data/extra/other.db' 'SELECT k FROM o')\" == 7 ]]"
assert "case w6: no raw database under files/webui_data" \
  bash -c "[[ -z \"\$(find '$W_WF' -name '*.db' -o -name '*.sqlite3' | head -n1)\" ]]"
rm -rf "$WU/uploads" "$WU/cache" "$WU/models" "$WU/caddy" "$WU/docs" "$WU/extra" "$WU/.webui_secret_key" "$WU/vector_db/u1" "$WU/vector_db/chroma.sqlite3"
rm -rf "$W_WORK"
unset W_WORK W_STAGE W_DATA W_FILES W_DBS W_WF WU

# ---------------------------------------------------------------------------
# Cases x1, y2, z1-z3: the b87 follow-up defects, asserted against the
# current script only.
# ---------------------------------------------------------------------------
# Case x1: the legacy OpenHands runtime is retired (ADR-0012), so its state is
# no longer captured: nothing from OPENHANDS_STATE_DIR -- not .keys,
# openhands.db, settings.json nor v1_conversations/ -- reaches the staging
# tree, and the directory itself stays untouched in place. The real capture
# path is driven with --stage-only, which keeps the staging tree for
# inspection.
OH_STATE="$TMPROOT/oh-state"
rm -rf "$OH_STATE"; mkdir -p "$OH_STATE/v1_conversations" "$OH_STATE/.keys"
printf 'legacy conversation\n' > "$OH_STATE/v1_conversations/conv-1.jsonl"
# Built at run time: host/ stages a copy of this very script, so a literal
# marker here would be found in the staging tree.
OH_KEY_MARKER="oh-retired-key-$$-$RANDOM-$(date +%s%N)"
printf '%s\n' "$OH_KEY_MARKER" > "$OH_STATE/.keys/key1"
printf 'SQLite format 3\0' > "$OH_STATE/openhands.db"
printf '{}\n' > "$OH_STATE/settings.json"
rm -rf "$REPO/hermes_data"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
OH_WORK="$TMPROOT/oh-work"; mkdir -p "$OH_WORK"
OH_STAGE="$OH_WORK/.backup-staging"

run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$OH_WORK" \
  OPENHANDS_STATE_DIR="$OH_STATE" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
check "case x1: a capture with OpenHands state present exits 0" 0 "$RUN_RC"
assert "case x1: the capture did stage (hermes state.db is there)" \
  bash -c "find '$OH_STAGE/databases' -name state.db | grep -q ."
assert "case x1: no openhands/ tree is staged" bash -c "[[ ! -e '$OH_STAGE/openhands' ]]"
assert "case x1: no OpenHands key material is staged anywhere" \
  bash -c "! grep -rqF '$OH_KEY_MARKER' '$OH_STAGE' 2>/dev/null"
assert "case x1: the state directory is left in place" \
  bash -c "[[ -f '$OH_STATE/.keys/key1' && -f '$OH_STATE/openhands.db' && -f '$OH_STATE/settings.json' && -f '$OH_STATE/v1_conversations/conv-1.jsonl' ]]"

# Case y2: a `find ... | head -40` render once failed under pipefail when head
# closed early, aborting the dry run before the "Repository:" line. The entry
# count alone is not what crosses the pipe buffer: each name below is padded to
# 198 characters, so the render is ~120 KB, several times past the 64 KiB
# buffer, and such a pipeline reliably receives SIGPIPE on any runner. y2
# requires the script to reach the report and exit 0.
# The large tree is staged as the .hermes home (hermes/ in the staging tree,
# inside the report's depth): the OpenHands state that used to carry it is no
# longer captured (ADR-0012).
BIG_STATE="$TMPROOT/oh-big"
BIG_HOME="$TMPROOT/hermes-home-big"
rm -rf "$BIG_STATE" "$BIG_HOME"; mkdir -p "$BIG_STATE" "$BIG_HOME"
for _i in $(seq 1 600); do
  : > "$BIG_HOME/entry-$(printf '%04d' "$_i")-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding-padding.txt"
done
unset _i
BIG_WORK="$TMPROOT/big-work"; mkdir -p "$BIG_WORK"
rm -rf "$BIG_WORK/.backup-staging"

rm -rf "$BIG_WORK/.backup-staging"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$BIG_WORK" \
  HAVEN_HERMES_HOME_DIR="$BIG_HOME" \
  OPENHANDS_STATE_DIR="$BIG_STATE" BACKUP_NO_PAUSE=1 -- --non-interactive --dry-run
check "case y2: large staging tree --dry-run exits 0" 0 "$RUN_RC"
assert "case y2: the large tree really reached the staging report" \
  bash -c "grep -qE '^    f hermes/entry-' '$TMPROOT/out'"
assert "case y2: report reaches the Repository line" \
  bash -c "grep -qF 'Repository: s3:https://example.invalid/bucket' '$TMPROOT/out'"
assert "case y2: report is capped at 40 entries" \
  bash -c "[[ \"\$(grep -cE '^    [df] ' '$TMPROOT/out')\" -le 40 ]]"

# Case z1: a LOCAL dry run must never pause the stack. The harness exports
# BACKUP_NO_PAUSE=1 globally, so pass 0 explicitly to prove the MODE guard does
# the work, not the escape hatch.
rm -rf "$REPO/hermes_data" "$BIG_WORK/.backup-staging"; mkdir -p "$REPO/hermes_data"
sqlite3 "$REPO/hermes_data/state.db" 'CREATE TABLE s(k); INSERT INTO s VALUES (1);'
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$BIG_WORK" \
  OPENHANDS_STATE_DIR="$BIG_STATE" BACKUP_NO_PAUSE=0 -- --non-interactive --dry-run
check "case z1: dry run exits 0" 0 "$RUN_RC"
assert "case z1: no pause/unpause argv at all" \
  bash -c "! grep -qE '^(un)?pause ' '$DOCKER_LOG'"
assert "case z1: no app-container inspect from the pause path" \
  bash -c "! grep -qE '^inspect -f \{\{\.State\.Status\}\} open-webui$' '$DOCKER_LOG'"
assert "case z1: report still reached the Repository line" \
  bash -c "grep -qF 'Repository: s3:https://example.invalid/bucket' '$TMPROOT/out'"

# Case z2: the non-dry-run path is unchanged by the dry-run fix. The pause
# is exactly open-webui, an unpause follows, and the
# whole docker argv stream matches the expected sequence exactly, so an added,
# dropped or reordered container action fails.
rm -rf "$BIG_WORK/.backup-staging"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$BIG_WORK" \
  OPENHANDS_STATE_DIR="$BIG_STATE" BACKUP_NO_PAUSE=0 -- --non-interactive
check "case z2: real run exits 0" 0 "$RUN_RC"
FIXED_DOCKER="$TMPROOT/docker-fixed.log"
cp "$DOCKER_LOG" "$FIXED_DOCKER"
PAUSE_SEQ="$(grep -E '^pause ' "$FIXED_DOCKER" | awk '{print $2}' | tr '\n' ' ')"
assert "case z2: exactly open-webui is paused" \
  test "$PAUSE_SEQ" = "open-webui "
assert "case z2: unpause follows the capture" \
  bash -c "grep -qE '^unpause open-webui$' '$FIXED_DOCKER'"
Z2_EXPECTED="$TMPROOT/docker-expected.log"
cat > "$Z2_EXPECTED" <<'EOF'
inspect -f {{.State.Status}} open-webui
inspect -f {{.State.Status}} open-webui
pause open-webui
unpause open-webui
inspect -f {{.State.Status}} ollama
exec ollama ollama list
version --format {{.Server.Version}}
EOF
assert "case z2: docker argv stream matches the expected sequence" \
  diff -u "$Z2_EXPECTED" "$FIXED_DOCKER"

# Case z3: external mode keeps its contract -- backup.sh issues NO docker command
# -- and a dry run there reports the consistency the root helper produced.
CONTROL_DRY="$TMPROOT/control-dry"; mkdir -p "$CONTROL_DRY/host-info"
printf 'open-webui\n' > "$CONTROL_DRY/paused"
chmod 600 "$CONTROL_DRY/paused"
printf '27.0.0\n' > "$CONTROL_DRY/host-info/platform-docker.txt"
rm -rf "$BIG_WORK/.backup-staging"
run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$BIG_WORK" \
  OPENHANDS_STATE_DIR="$BIG_STATE" BACKUP_CONTAINER_CONTROL=external \
  BACKUP_CONTROL_RUN_DIR="$CONTROL_DRY" BACKUP_NO_PAUSE=0 -- --non-interactive --dry-run
check "case z3: external dry run exits 0" 0 "$RUN_RC"
assert "case z3: external dry run issued NO docker command" bash -c "[[ ! -s '$DOCKER_LOG' ]]"
assert "case z3: external dry run reached the Repository line" \
  bash -c "grep -qF 'Repository: s3:https://example.invalid/bucket' '$TMPROOT/out'"
run_backup_env BACKUP_CONF_DIR="$EMPTYCONF" HAVEN_WORK_DIR="$BIG_WORK" \
  OPENHANDS_STATE_DIR="$BIG_STATE" BACKUP_CONTAINER_CONTROL=external \
  BACKUP_CONTROL_RUN_DIR="$CONTROL_DRY" BACKUP_NO_PAUSE=0 -- --non-interactive --dry-run --stage-only
check "case z3: external dry-run stage exits 0" 0 "$RUN_RC"
assert "case z3: external dry run reports consistency=paused from the helper file" \
  bash -c "grep -qx 'consistency=paused' '$BIG_WORK/.backup-staging/STATUS'"
assert "case z3: external dry-run stage issued NO docker command" bash -c "[[ ! -s '$DOCKER_LOG' ]]"

# Canvas capture runs with the existing external writer controller. Simulate
# host-root ownership of the fixture directory without changing the runner's
# live permissions. Rsync and SQLite operate on the real fixture files.
export CANVAS_FIXTURE_ROOT="$REPO/canvas_data"
mkdir -m 0700 "$CANVAS_FIXTURE_ROOT" "$CANVAS_FIXTURE_ROOT/persona" "$CANVAS_FIXTURE_ROOT/projects"
fixture_key="$(openssl rand -base64 32)"
canvas_env="$TMPROOT/canvas-stack.env"
printf 'CANVAS_ENABLED=on\nCANVAS_UID=23456\nCANVAS_GID=23456\nCANVAS_STATE_KEY=%s\n' "$fixture_key" > "$canvas_env"
touch "$CONTROL_DRY/canvas-ready"
export PERSONA_FIXTURE_RECORD="$REPO/.persona-identities"
printf 'canvas:997:997\nretired:996:996\nalpha:995:995\n' > "$PERSONA_FIXTURE_RECORD"
# A declared persona with Hermes, the shared projects folder and one companion.
export PERSONA_FIXTURE_ROOT="$REPO/alpha_data"
mkdir -m 0700 "$PERSONA_FIXTURE_ROOT" "$PERSONA_FIXTURE_ROOT/persona" \
  "$PERSONA_FIXTURE_ROOT/projects" "$PERSONA_FIXTURE_ROOT/notes" "$PERSONA_FIXTURE_ROOT/canvas"
mkwal "$PERSONA_FIXTURE_ROOT/persona/state.db" 3
printf 'shared\n' > "$PERSONA_FIXTURE_ROOT/projects/shared.txt"
printf 'companion\n' > "$PERSONA_FIXTURE_ROOT/notes/app.txt"
ln -s "$CONF/repo-password" "$PERSONA_FIXTURE_ROOT/projects/outside-link"
# Root-only app secrets (#428) are captured and do not mark the run incomplete.
mkdir -m 0700 "$PERSONA_FIXTURE_ROOT/.secrets"
printf 'synthetic-old-files-password\n' > "$PERSONA_FIXTURE_ROOT/.secrets/files-admin-password"
chmod 600 "$PERSONA_FIXTURE_ROOT/.secrets/files-admin-password"
printf 'synthetic: config\n' > "$PERSONA_FIXTURE_ROOT/.secrets/files-config.yaml"
chmod 400 "$PERSONA_FIXTURE_ROOT/.secrets/files-config.yaml"
# Agent Canvas (#564) is an ordinary persona app: its private directory (state and
# its own generated Agent Server key) and its settings-encryption key are captured.
canvas_settings_key="$(openssl rand -base64 32)"
mkdir -p "$PERSONA_FIXTURE_ROOT/canvas/.openhands"
mkwal "$PERSONA_FIXTURE_ROOT/canvas/.openhands/state.sqlite" 5
printf 'synthetic-agent-key\n' > "$PERSONA_FIXTURE_ROOT/canvas/.openhands/agent-server-key"
printf '%s\n' "$canvas_settings_key" > "$PERSONA_FIXTURE_ROOT/.secrets/canvas-settings-key"
chmod 600 "$PERSONA_FIXTURE_ROOT/.secrets/canvas-settings-key"
printf "OH_SECRET_KEY='%s'\n" "$canvas_settings_key" > "$PERSONA_FIXTURE_ROOT/.secrets/canvas-env"
chmod 400 "$PERSONA_FIXTURE_ROOT/.secrets/canvas-env"
touch "$CONTROL_DRY/persona-paused"
chmod 600 "$PERSONA_FIXTURE_RECORD"
# ADR-0011: a stub key tool answers by persona from a state file (fixed state
# words only; no key material exists in this fixture). A stub path, not the
# real fscrypt tool, because CI has no encrypted filesystem.
export HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_KEYS_TOOL="$TMPROOT/persona-keys-stub.py"
export PERSONA_STATE_FILE="$TMPROOT/persona-state"
printf 'alpha=unencrypted\n' > "$PERSONA_STATE_FILE"
cat > "$HAVEN_PERSONA_KEYS_TOOL" <<'PYEOF'
import os, sys
state = dict(l.strip().split('=', 1) for l in open(os.environ['PERSONA_STATE_FILE']) if '=' in l)
if sys.argv[1] == 'staging-status':
    # #561: the state of the staging directory, one fixed word.
    word = state.get('staging', 'unverified')
    print(word)
    sys.exit(0 if word in ('absent', 'unencrypted', 'encrypted') else 3)
word = state.get(sys.argv[2], 'error')
if word == 'error':
    sys.exit(1)
print(word)
sys.exit(3 if word == 'locked' else 0)
PYEOF
cat > "$STUB/stat" <<'EOF'
#!/usr/bin/env bash
case "${*: -1}" in
  "$PERSONA_FIXTURE_RECORD") [[ "$2" == '%u:%g:%a:%h' ]] && { echo 0:0:600:1; exit; } ;;
  "$CANVAS_FIXTURE_ROOT") [[ "$2" == '%u:%a' ]] && { echo 0:700; exit; } ;;
  "$CANVAS_FIXTURE_ROOT/persona"|"$CANVAS_FIXTURE_ROOT/projects")
    [[ "$2" == '%u:%g:%a' ]] && { id=$(( 23456 + ${STUB_BASE:-0} )); echo "$id:$id:700"; exit; } ;;
  "$PERSONA_FIXTURE_ROOT"|"$PERSONA_FIXTURE_ROOT/.secrets") [[ "$2" == '%u:%g:%a' ]] && { echo 0:0:700; exit; } ;;
  "$PERSONA_FIXTURE_ROOT/persona"|"$PERSONA_FIXTURE_ROOT/projects"|"$PERSONA_FIXTURE_ROOT/notes"|"$PERSONA_FIXTURE_ROOT/canvas")
    [[ "$2" == '%u:%g:%a' ]] && { id=$(( 995 + ${STUB_BASE:-0} )); echo "$id:$id:700"; exit; } ;;
esac
exec /usr/bin/stat "$@"
EOF
chmod +x "$STUB/stat"
mkwal "$CANVAS_FIXTURE_ROOT/persona/state.sqlite" 7
canvas_workspace=persona/agent-canvas/workspaces/0123456789abcdef0123456789abcdef
mkdir -p -- "$CANVAS_FIXTURE_ROOT/$canvas_workspace"
printf 'persistent default workspace\n' > "$CANVAS_FIXTURE_ROOT/$canvas_workspace/file.txt"
git -C "$CANVAS_FIXTURE_ROOT/projects" init -q
printf 'workspace\n' > "$CANVAS_FIXTURE_ROOT/projects/worktree.txt"
ln -s worktree.txt "$CANVAS_FIXTURE_ROOT/projects/internal-link"
ln -s "$CONF/repo-password" "$CANVAS_FIXTURE_ROOT/projects/outside-link"
canvas_args=(HAVEN_STACK_ENV_FILE="$canvas_env" BACKUP_CONF_DIR="$EMPTYCONF"
             HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_CONTAINER_CONTROL=external BACKUP_CONTROL_RUN_DIR="$CONTROL_DRY")
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Canvas cold capture succeeds without backup credentials" 0 "$RUN_RC"
assert "Canvas manifest records the source persona UID/GID" grep -Eq '^canvas_owner +: 23456:23456$' "$STAGE/MANIFEST.txt"
assert "Persona reservations are captured including retired identities" \
  cmp -s "$PERSONA_FIXTURE_RECORD" "$STAGE/env/persona-identities"
assert "Staged persona reservations are private" test "$(stat -c %a "$STAGE/env/persona-identities")" = 600
assert "Persona capture status is recorded" grep -Eq '^persona_identities +: complete$' "$STAGE/MANIFEST.txt"
assert "Canvas staged key is private" test "$(stat -c %a "$STAGE/env/canvas-state-key")" = 600
assert "Canvas SQLite WAL is staged" test -f "$STAGE/files/canvas_data/persona/state.sqlite-wal"
assert "Canvas Git workspace metadata is staged" test -d "$STAGE/files/canvas_data/projects/.git"
assert "Canvas default workspace is staged" cmp -s \
  "$CANVAS_FIXTURE_ROOT/$canvas_workspace/file.txt" "$STAGE/files/canvas_data/$canvas_workspace/file.txt"
assert "Canvas confined symlinks are retained" test -L "$STAGE/files/canvas_data/projects/internal-link"
assert "Canvas symlinks cannot capture backup credentials" test ! -L "$STAGE/files/canvas_data/projects/outside-link"
assert "Canvas capture makes no Docker call" test ! -s "$DOCKER_LOG"
assert "Declared persona capture is recorded" \
  grep -Eq '^persona_capture +: complete \(alpha; paused\)$' "$STAGE/MANIFEST.txt"
assert "Declared persona Hermes state is staged" test -f "$STAGE/files/personas/alpha/persona/state.db-wal"
assert "Declared persona shared folder is staged" cmp -s \
  "$PERSONA_FIXTURE_ROOT/projects/shared.txt" "$STAGE/files/personas/alpha/projects/shared.txt"
assert "Declared persona companion app state is staged" cmp -s \
  "$PERSONA_FIXTURE_ROOT/notes/app.txt" "$STAGE/files/personas/alpha/notes/app.txt"
assert "Persona symlinks cannot capture backup credentials" test ! -L "$STAGE/files/personas/alpha/projects/outside-link"
assert "Staged persona trees are private" test "$(stat -c %a "$STAGE/files/personas/alpha/notes/app.txt")" = 600
# #695: old file browser password copies stay out of every new capture.
assert "No file browser password record is staged" test ! -e "$STAGE/files/personas/alpha/.secrets/files-admin-password"
assert "No rendered file browser config is staged" test ! -e "$STAGE/files/personas/alpha/.secrets/files-config.yaml"
assert "No file browser password value is staged" bash -c '! grep -rFq synthetic-old-files-password "$1"' _ "$STAGE/files"
assert "Staged persona secrets are private" test "$(stat -c %a "$STAGE/files/personas/alpha/.secrets")" = 700
assert "Persona Canvas state is staged (SQLite WAL included)" test -f "$STAGE/files/personas/alpha/canvas/.openhands/state.sqlite-wal"
assert "Persona Canvas keeps its own Agent Server key in the staged directory" cmp -s \
  "$PERSONA_FIXTURE_ROOT/canvas/.openhands/agent-server-key" "$STAGE/files/personas/alpha/canvas/.openhands/agent-server-key"
assert "The Canvas settings-encryption key record is staged" cmp -s \
  "$PERSONA_FIXTURE_ROOT/.secrets/canvas-settings-key" "$STAGE/files/personas/alpha/.secrets/canvas-settings-key"
assert "The staged Canvas key record and state are private" test \
  "$(stat -c %a "$STAGE/files/personas/alpha/.secrets/canvas-settings-key" "$STAGE/files/personas/alpha/canvas/.openhands/agent-server-key" | tr '\n' ' ')" = '600 600 '
# Arguments are passed to the child shell.
assert "No Canvas key value appears in the run output" bash -c '! grep -Fq -e "$1" -e synthetic-agent-key "$2"' _ "$canvas_settings_key" "$TMPROOT/out"
assert "Persona secrets capture does not mark the run incomplete" grep -Eq '^persona_capture +: complete' "$STAGE/MANIFEST.txt"
# Arguments are passed to the child shell.
assert "Persona secrets stay out of the run output" bash -c '! grep -Fq synthetic-old-files-password "$1"' _ "$TMPROOT/out"
assert "Retired personas without storage are skipped" test ! -e "$STAGE/files/personas/retired"
# Arguments are passed to the child shell.
assert "Canvas key is omitted from output" bash -c '! grep -Fq -- "$1" "$2"' _ "$fixture_key" "$TMPROOT/out"

# A persona child that the provisioner would reject is never staged silently.
mkdir -m 0700 "$PERSONA_FIXTURE_ROOT/stray"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Unexpected persona storage ownership makes the snapshot incomplete" 3 "$RUN_RC"
assert "Incomplete persona capture is recorded" grep -Eq '^persona_capture +: incomplete ' "$STAGE/MANIFEST.txt"
rmdir "$PERSONA_FIXTURE_ROOT/stray"

# ADR-0011: an unlocked encrypted persona is captured as plaintext with no key
# material; a locked or unverifiable one is skipped and recorded, never silent.
persona_marker561="haven-561-persona-marker-$RANDOM$RANDOM"
printf '%s\n' "$persona_marker561" > "$PERSONA_FIXTURE_ROOT/projects/marker561.txt"
printf 'alpha=encrypted\nstaging=encrypted\n' > "$PERSONA_STATE_FILE"
# #561: the prepared (encrypted) directory is reused, emptied, not replaced.
printf 'stale\n' > "$STAGE/stale-from-an-earlier-run"
staged_inode_before="$(stat -c %i "$STAGE")"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Unlocked encrypted persona is captured" 0 "$RUN_RC"
assert "#561: with encrypted staging the persona marker is captured (control)" grep -rqF -- "$persona_marker561" "$STAGE/files/personas/alpha"
assert "#561: backup.sh reuses the prepared staging directory" test "$(stat -c %i "$STAGE")" = "$staged_inode_before"
assert "#561: the reused staging directory started empty" test ! -e "$STAGE/stale-from-an-earlier-run"
# Arguments are passed to the child shell.
assert "#561: no quick_check copy is left beside or inside staging" \
  bash -c '[[ ! -e "$1.qcheck" && ! -e "$1/.qcheck" ]]' _ "$STAGE"
assert "Unlocked encrypted persona files are readable in the snapshot" cmp -s \
  "$PERSONA_FIXTURE_ROOT/projects/shared.txt" "$STAGE/files/personas/alpha/projects/shared.txt"
# Arguments are passed to the child shell.
assert "Snapshot holds no persona-keys directory or key files (host scripts are code)" bash -c '! find "$1" \( -type d -name persona-keys -o -path "*/persona-keys/*" -o -name "*.key" \) -print | grep -q .' _ "$STAGE"
for locked_state in locked error; do
  printf 'alpha=%s\n' "$locked_state" > "$PERSONA_STATE_FILE"
  run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
  check "Persona in state $locked_state makes the snapshot incomplete" 3 "$RUN_RC"
  assert "Persona in state $locked_state: nothing under its data is captured" test ! -e "$STAGE/files/personas/alpha"
  assert "Persona in state $locked_state: manifest records the skip" \
    grep -Eq "^persona_skipped +: alpha:(locked|unverified) " "$STAGE/MANIFEST.txt"
  assert "Persona in state $locked_state: capture event is incomplete" \
    grep -Eq 'event=persona_capture status=incomplete .*skipped=alpha:' "$LOG"
done
# #561: an encrypted persona is copied only into encrypted staging whose key is
# present. In any other state it is skipped with a fixed reason, the run is
# incomplete, everything else is still captured, and no byte of the persona is
# written to the (unencrypted) staging directory.
for staging_word in unencrypted locked unverified absent; do
  printf 'alpha=encrypted\nstaging=%s\n' "$staging_word" > "$PERSONA_STATE_FILE"
  printf 'stale\n' > "$STAGE/stale-from-an-earlier-run"
  run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
  check "#561 staging $staging_word: encrypted persona makes the run incomplete" 3 "$RUN_RC"
  # Arguments are passed to the child shell.
  assert "#561 staging $staging_word: the persona is never written to staging" \
    bash -c '[[ ! -e "$1/files/personas/alpha" ]] && ! grep -rqF -- "$2" "$1"' _ "$STAGE" "$persona_marker561"
  assert "#561 staging $staging_word: a fixed reason is recorded" grep -qx "reason=persona_staging_$staging_word" "$STAGE/STATUS"
  # Arguments are passed to the child shell.
  assert "#561 staging $staging_word: manifest and event name the skip" \
    bash -c 'grep -Eq "^persona_skipped +: alpha:unstaged " "$1/MANIFEST.txt" && grep -Eq "event=persona_capture status=incomplete .*skipped=alpha:unstaged" "$2"' _ "$STAGE" "$LOG"
  # Arguments are passed to the child shell.
  assert "#561 staging $staging_word: the rest of the capture still ran" \
    bash -c '[[ -f "$1/MANIFEST.txt" && -f "$1/env/persona-identities" ]]' _ "$STAGE"
  assert "#561 staging $staging_word: stale data from an earlier run is gone" test ! -e "$STAGE/stale-from-an-earlier-run"
done
# A plaintext persona does not depend on encrypted staging.
printf 'alpha=unencrypted\nstaging=unencrypted\n' > "$PERSONA_STATE_FILE"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "#561: an unencrypted persona is captured to plain staging" 0 "$RUN_RC"
# An upload never sends an encrypted staging directory whose key is gone.
for staging_word in locked unverified; do
  printf 'alpha=unencrypted\nstaging=%s\n' "$staging_word" > "$PERSONA_STATE_FILE"
  run_backup_env BACKUP_CONF_DIR="$CONF" HAVEN_WORK_DIR="$STAGE_WORK" BACKUP_CONTROL_RUN_DIR="$CONTROL_DRY" -- --non-interactive --upload-only
  check "#561 upload with $staging_word staging is refused" 1 "$RUN_RC"
  assert "#561 upload with $staging_word staging: the reason is fixed" grep -Fq 'reason=staging_locked' "$TMPROOT/out"
  # Arguments are passed to the child shell.
  assert "#561 upload with $staging_word staging: nothing was uploaded and the data was kept" \
    bash -c '! grep -q "event=backup_success\|event=backup_incomplete" "$1" && [[ -d "$2" ]]' _ "$LOG" "$STAGE"
done
printf 'alpha=unencrypted\n' > "$PERSONA_STATE_FILE"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Canvas cold capture succeeds again without backup credentials" 0 "$RUN_RC"

# ADR-0015 (#631): a persona's Matrix keys never reach staging or the upload.
# Every key file carries key_marker and every other file kept_marker.
key_marker="haven-631-key-$RANDOM$RANDOM" kept_marker="haven-631-kept-$RANDOM$RANDOM"
hermes_home="$PERSONA_FIXTURE_ROOT/persona"
matrix_upload="$TMPROOT/matrix-upload"
put() { mkdir -p -- "$(dirname -- "$1")"; printf '%s\n' "$2" > "$1"; }
for f in platforms/matrix/store/{access-token,recovery-key,crypto.db-wal,crypto.db-shm,crypto.db-journal,crypto.db.bak,crypto_store.pickle} \
    matrix/store/crypto.db profiles/work/platforms/matrix/store/crypto.db profiles/work/matrix/store/access-token; do
  put "$hermes_home/$f" "$key_marker"
done
sqlite3 "$hermes_home/platforms/matrix/store/crypto.db" "CREATE TABLE k(v); INSERT INTO k VALUES ('$key_marker');"
# Similar names elsewhere are ordinary data and stay in the backup.
kept=(persona/platforms/matrix/haven/files.txt persona/platforms/matrix/haven/pin.json
  persona/platforms/matrix/store-notes/a persona/platforms/matrix/crypto.db
  persona/skills/platforms/matrix/store/a persona/access-token persona/profiles/work/notes.txt
  projects/platforms/matrix/store/crypto.db notes/matrix/store/recovery-key)
for f in "${kept[@]}"; do put "$PERSONA_FIXTURE_ROOT/$f" "$kept_marker"; done
# A link elsewhere that points into the key store is copied as a link only.
ln -s platforms/matrix/store "$hermes_home/store-link"
matrix_backup() {  # a full run; the restic stub copies what would be uploaded
  rm -rf "$CAPTURE" "$matrix_upload"
  run_backup_env "${canvas_args[@]}" BACKUP_CONF_DIR="$CONF" -- --non-interactive
  if [[ -d "$CAPTURE" ]]; then cp -a "$CAPTURE" "$matrix_upload"; fi
}
no_key_bytes() { [[ -d "$matrix_upload" ]] && ! grep -rqF -- "$key_marker" "$matrix_upload" "$TMPROOT/out" "$LOG"; }
matrix_backup
check "#631: a backup without Matrix keys is complete" 0 "$RUN_RC"
log_has 'backup_success'; verdict "#631: the run is recorded as a success"
assert "#631: the manifest records complete persona data" grep -Eq '^persona_capture +: complete ' "$matrix_upload/MANIFEST.txt"
no_key_bytes; verdict "#631: no key byte is staged, uploaded or logged"
for f in "${kept[@]}"; do
  assert "#631: $f is still backed up" cmp -s "$PERSONA_FIXTURE_ROOT/$f" "$matrix_upload/files/personas/alpha/$f"
done
SNAPSHOT_SRC="$matrix_upload" run_restore_env -- --test
check "#631: the restore test accepts a snapshot without Matrix keys" 0 "$RUN_RC"
# Control: with the exclusion removed, the same fixture does leak.
cp "$BACKUP" "$TMPROOT/backup.sh.real"
sed -i 's/^MATRIX_KEY_DIRS=(.*)$/MATRIX_KEY_DIRS=()/' "$BACKUP"
matrix_backup
assert "#631: control, without the exclusion the key bytes are uploaded" \
  grep -rqF -- "$key_marker" "$matrix_upload/files/personas/alpha/persona"
cp "$TMPROOT/backup.sh.real" "$BACKUP"
# A failure elsewhere still makes the run incomplete.
mkdir -m 0700 "$PERSONA_FIXTURE_ROOT/stray"
matrix_backup
check "#631: a failure on other persona data is still incomplete" 3 "$RUN_RC"
no_key_bytes; verdict "#631: the incomplete run holds no key byte"
rmdir "$PERSONA_FIXTURE_ROOT/stray"
# A link that would carry key bytes past the exclusion: the Hermes home is not
# captured at all, the run is incomplete and the other data is still captured.
for linked in platforms platforms/matrix/store platforms/matrix/store/crypto.db matrix/store profiles profiles/work; do
  mv "$hermes_home/$linked" "$hermes_home/moved"
  ln -s "$(realpath --relative-to="$(dirname -- "$hermes_home/$linked")" "$hermes_home/moved")" "$hermes_home/$linked"
  matrix_backup
  check "#631 linked $linked: the run is incomplete" 3 "$RUN_RC"
  log_has 'persona_matrix_keys status=linked'; verdict "#631 linked $linked: a fixed event names the reason"
  no_key_bytes; verdict "#631 linked $linked: no key byte is staged or uploaded"
  assert "#631 linked $linked: the Hermes home is left out" test ! -e "$matrix_upload/files/personas/alpha/persona"
  assert "#631 linked $linked: other persona data is uploaded" test -f "$matrix_upload/files/personas/alpha/projects/shared.txt"
  rm "$hermes_home/$linked"
  mv "$hermes_home/moved" "$hermes_home/$linked"
done
rm -rf "$hermes_home"/{platforms,matrix,profiles,skills} "$hermes_home/store-link" "$hermes_home/access-token" \
  "$PERSONA_FIXTURE_ROOT/projects/platforms" "$PERSONA_FIXTURE_ROOT/notes/matrix"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Capture succeeds after the Matrix fixtures are removed" 0 "$RUN_RC"

# ADR-0013: under userns-remap the captured children belong to base + id. The
# manifest keeps plain ids, and an owner from the other mode fails closed.
run_backup_env "${canvas_args[@]}" HAVEN_USERNS_BASE=165536 STUB_BASE=165536 -- --non-interactive --stage-only
check "Mapped owners are captured under an offset" 0 "$RUN_RC"
assert "The manifest keeps the plain Canvas ids" grep -Eq '^canvas_owner +: 23456:23456$' "$STAGE/MANIFEST.txt"
run_backup_env "${canvas_args[@]}" HAVEN_USERNS_BASE=165536 -- --non-interactive --stage-only
check "Unmapped owners under an offset are incomplete" 3 "$RUN_RC"
run_backup_env "${canvas_args[@]}" STUB_BASE=165536 -- --non-interactive --stage-only
check "Mapped owners without an offset are incomplete" 3 "$RUN_RC"
run_backup_env "${canvas_args[@]}" HAVEN_USERNS_BASE=12 -- --non-interactive --stage-only
check "An invalid offset is incomplete" 3 "$RUN_RC"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Capture without an offset succeeds again" 0 "$RUN_RC"

# ---------------------------------------------------------------------------
# #560 sections 1 and 2: stack.env, persona declarations, and runs that must
# not report "complete". The fixtures are synthetic; the key store below is a
# trap that backup.sh must never open, list or stage.
# ---------------------------------------------------------------------------
status_has_reason() { grep -qx "reason=$1" "$STAGE/STATUS"; }
status_lacks_reason() { ! grep -qx "reason=$1" "$STAGE/STATUS"; }
no_secret_anywhere() {  # no value from the fixtures appears in the output, log, STATUS, manifest or staging
  local needle
  for needle in "$@"; do
    ! grep -rqF -- "$needle" "$TMPROOT/out" "$LOG" "$STAGE/STATUS" "$STAGE/MANIFEST.txt" 2>/dev/null || return 1
  done
}

# Layout file and stack file are two different files (a bootstrapped host).
STACK_LAYOUT="$TMPROOT/layout-haven.env"
printf 'HAVEN_DATA_DIR=%s\n' "$REPO" > "$STACK_LAYOUT"
chmod 644 "$STACK_LAYOUT"
STACK_SECRET="SYNTH-API-KEY-$(openssl rand -hex 8)"
STACK_FILE="$TMPROOT/stack-fixture.env"
printf 'CANVAS_ENABLED=on\nCANVAS_UID=23456\nCANVAS_GID=23456\nCANVAS_STATE_KEY=%s\nOPENAI_API_KEY=%s\n' "$fixture_key" "$STACK_SECRET" > "$STACK_FILE"
chmod 600 "$STACK_FILE"
stack_args=("${canvas_args[@]}")
for i in "${!stack_args[@]}"; do
  [[ "${stack_args[$i]}" == HAVEN_STACK_ENV_FILE=* ]] && stack_args[i]="HAVEN_STACK_ENV_FILE=$STACK_FILE"
done
run_backup_env "${stack_args[@]}" HAVEN_ENV_FILE="$STACK_LAYOUT" -- --non-interactive --stage-only
check "#560 s1: a separate stack file is captured, run complete" 0 "$RUN_RC"
assert "#560 s1: env/stack.env is staged with the stack settings" cmp -s "$STACK_FILE" "$STAGE/env/stack.env"
# Arguments are passed to the child shell.
assert "#560 s1: staged stack.env is a 0600 regular file" \
  bash -c '[[ -f "$1" && ! -L "$1" && "$(stat -c %a "$1")" == 600 ]]' _ "$STAGE/env/stack.env"
assert "#560 s1: the layout file is still staged as env/.env" cmp -s "$STACK_LAYOUT" "$STAGE/env/.env"
assert "#560 s1: manifest records the stack file as captured" grep -Eq '^stack_env +: complete$' "$STAGE/MANIFEST.txt"
no_secret_anywhere "$STACK_SECRET" "$fixture_key"; verdict "#560 s1: no stack secret in output, log, STATUS or manifest"
# A stack file that cannot be copied as a regular file makes the run incomplete.
# (haven-env canonicalises the setting, so a symlink is resolved before this
# script sees it; the staging step still refuses a link, and any non-regular
# file, as defence in depth.)
STACK_DIR_AS_FILE="$TMPROOT/stack-not-a-file.env"
mkdir -p "$STACK_DIR_AS_FILE"
stack_link_args=("${stack_args[@]}")
for i in "${!stack_link_args[@]}"; do
  [[ "${stack_link_args[$i]}" == HAVEN_STACK_ENV_FILE=* ]] && stack_link_args[i]="HAVEN_STACK_ENV_FILE=$STACK_DIR_AS_FILE"
done
run_backup_env "${stack_link_args[@]}" HAVEN_ENV_FILE="$STACK_LAYOUT" -- --non-interactive --stage-only
check "#560 s1: a stack file that is not a regular file makes the run incomplete" 3 "$RUN_RC"
assert "#560 s1: nothing is staged for it" test ! -e "$STAGE/env/stack.env"
status_has_reason stack_env_incomplete; verdict "#560 s1: fixed reason code stack_env_incomplete"
assert "#560 s1: manifest says incomplete" grep -Eq '^stack_env +: incomplete$' "$STAGE/MANIFEST.txt"
no_secret_anywhere "$STACK_SECRET"; verdict "#560 s1: no stack secret leaks on failure"
# The same file for both settings: nothing extra is staged.
run_backup_env "${stack_args[@]}" HAVEN_ENV_FILE="$STACK_FILE" -- --non-interactive --stage-only
check "#560 s1: stack file equal to the layout file is complete" 0 "$RUN_RC"
assert "#560 s1: no duplicate env/stack.env when the files are the same" test ! -e "$STAGE/env/stack.env"

# Declarations. The key store is a trap: unreadable, and never staged or listed.
ETC_FAKE="$TMPROOT/etc-haven"
mkdir -p "$ETC_FAKE/personas" "$ETC_FAKE/persona-keys"
KEY_MARK="SYNTH-PERSONA-KEY-$(openssl rand -hex 8)"
printf '%s\n' "$KEY_MARK" > "$ETC_FAKE/persona-keys/alpha.key"
printf 'PERSONA_NAME=alpha\nPERSONA_APPS=hermes\n' > "$ETC_FAKE/personas/alpha.env"
printf 'PERSONA_NAME=retired\nPERSONA_APPS=\n' > "$TMPROOT/unused-declaration.env"
chmod 600 "$ETC_FAKE/personas/alpha.env"
if (( EUID != 0 )); then chmod 000 "$ETC_FAKE/persona-keys" "$ETC_FAKE/persona-keys/alpha.key"; fi
decl_args=("${canvas_args[@]}" HAVEN_PERSONA_DECLARATIONS="$ETC_FAKE/personas")
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s1: a declared persona with data and a reservation is complete" 0 "$RUN_RC"
assert "#560 s1: the declaration is staged under env/personas" cmp -s "$ETC_FAKE/personas/alpha.env" "$STAGE/env/personas/alpha.env"
assert "#560 s1: the staged declaration is private" test "$(stat -c %a "$STAGE/env/personas/alpha.env")" = 600
assert "#560 s1: manifest counts the declarations" grep -Eq '^persona_declarations: complete \(1\)$' "$STAGE/MANIFEST.txt"
# Arguments are passed to the child shell.
assert "#560 s1: nothing from persona-keys is staged or named" \
  bash -c 'cd "$1" && ! grep -rqF -- "$2" env files databases && [[ -z "$(find env files databases \( -name "*.key" -o -name persona-keys \) | head -n1)" ]]' _ "$STAGE" "$KEY_MARK"
no_secret_anywhere "$KEY_MARK"; verdict "#560 s1: the key marker is absent from output and log"

# #629: the Matrix directory and its service key are outside the backup, even
# when they are readable. Plain sentinels stand in for the unlocked files.
MATRIX_MARK="SYNTH-MATRIX-$(openssl rand -hex 8)"
mkdir -p "$ETC_FAKE/service-keys" "$REPO/matrix-server/config" "$REPO/matrix-server/synapse/media"
for sentinel in "$ETC_FAKE/service-keys/matrix.key" "$REPO/matrix-server/config/signing.key" \
  "$REPO/matrix-server/synapse/homeserver.db" "$REPO/matrix-server/synapse/media/file"; do
  printf 'SQLite format 3\0%s\n' "$MATRIX_MARK" > "$sentinel"
done
: > "$SQLITE_LOG"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#629: a run beside Matrix data is complete" 0 "$RUN_RC"
# Arguments are passed to the child shell.
assert "#629: nothing of Matrix is staged or named" \
  bash -c 'cd "$1" && ! grep -rqaF -- "$2" env files databases && [[ -z "$(find env files databases -path "*matrix*" -print -quit)" ]]' _ "$STAGE" "$MATRIX_MARK"
sqlite_log_lacks matrix-server; verdict "#629: no Matrix database is opened"
no_secret_anywhere "$MATRIX_MARK"; verdict "#629: the sentinel is absent from output and log"
rm -rf "$REPO/matrix-server"
# A declaration that is a symlink is not followed.
ln -s "$CONF/repo-password" "$ETC_FAKE/personas/evil.env"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s1: a symlinked declaration makes the run incomplete" 3 "$RUN_RC"
assert "#560 s1: the symlinked declaration is not staged" test ! -e "$STAGE/env/personas/evil.env"
status_has_reason persona_declarations_incomplete; verdict "#560 s1: fixed reason persona_declarations_incomplete"
# Arguments are passed to the child shell.
assert "#560 s1: the repository password is not staged" bash -c 'cd "$1" && ! grep -rqF -- "test-password" env files databases' _ "$STAGE"
rm -f "$ETC_FAKE/personas/evil.env"

# Section 2: a declared persona needs storage and a reservation.
printf 'PERSONA_NAME=ghost\nPERSONA_APPS=hermes\n' > "$ETC_FAKE/personas/ghost.env"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a declared persona with no data directory and no reservation is incomplete" 3 "$RUN_RC"
status_has_reason persona_declared_no_data; verdict "#560 s2: reason persona_declared_no_data"
status_has_reason persona_declared_no_reservation; verdict "#560 s2: reason persona_declared_no_reservation"
no_secret_anywhere ghost; verdict "#560 s2: the declared name is not in the STATUS file, log or output"
# A reservation with data but no declaration is fine, as is a retired reservation.
rm -f "$ETC_FAKE/personas/ghost.env"
mkdir -m 0700 "$REPO/ghost_data"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: persona storage without a declaration stays complete" 0 "$RUN_RC"
rmdir "$REPO/ghost_data"
# A declaration with storage but no reservation.
printf 'PERSONA_NAME=beta\nPERSONA_APPS=hermes\n' > "$ETC_FAKE/personas/beta.env"
mkdir -m 0700 "$REPO/beta_data"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a declared persona with storage but no reservation is incomplete" 3 "$RUN_RC"
status_has_reason persona_declared_no_reservation; verdict "#560 s2: reason persona_declared_no_reservation (storage present)"
status_lacks_reason persona_declared_no_data; verdict "#560 s2: no_data is not reported when the data directory exists"
rm -f "$ETC_FAKE/personas/beta.env"; rmdir "$REPO/beta_data" 2>/dev/null || true

# Section 2: identity record missing while a declaration or persona storage exists.
mv "$PERSONA_FIXTURE_RECORD" "$PERSONA_FIXTURE_RECORD.away"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: missing .persona-identities with a declaration is incomplete" 3 "$RUN_RC"
status_has_reason persona_identities_missing; verdict "#560 s2: reason persona_identities_missing (declaration)"
mkdir -p "$TMPROOT/no-decl"
run_backup_env "${canvas_args[@]}" HAVEN_PERSONA_DECLARATIONS="$TMPROOT/no-decl" -- --non-interactive --stage-only
check "#560 s2: missing .persona-identities with persona storage is incomplete" 3 "$RUN_RC"
status_has_reason persona_identities_missing; verdict "#560 s2: reason persona_identities_missing (storage)"
mv "$PERSONA_FIXTURE_RECORD.away" "$PERSONA_FIXTURE_RECORD"

# Section 2: webui.db is missing.
mv "$REPO/webui_data/webui.db" "$REPO/webui_data/webui.db.away"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a run without webui.db is incomplete" 3 "$RUN_RC"
status_has_reason webui_db_missing; verdict "#560 s2: reason webui_db_missing"
log_has webui_db_missing; verdict "#560 s2: the event is logged"
mv "$REPO/webui_data/webui.db.away" "$REPO/webui_data/webui.db"

# Section 2: persona and Canvas databases are quick_checked in staging.
corrupt_db() { { printf 'SQLite format 3\0'; head -c 8192 /dev/urandom; } > "$1"; }
corrupt_db "$PERSONA_FIXTURE_ROOT/notes/broken.db"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a corrupt persona database makes the run incomplete" 3 "$RUN_RC"
status_has_reason db_quick_check_failed; verdict "#560 s2: reason db_quick_check_failed"
assert "#560 s2: event names a count and scope, never a path" grep -Eq 'event=db_quick_check_failed scope=state count=1' "$LOG"
# Arguments are passed to the child shell.
assert "#560 s2: the database name is not logged" bash -c '! grep -q "broken" "$1" "$2"' _ "$LOG" "$STAGE/STATUS"
assert "#560 s2: the staged WAL of a healthy persona database is left as captured" test -f "$STAGE/files/personas/alpha/persona/state.db-wal"
rm -f "$PERSONA_FIXTURE_ROOT/notes/broken.db"
corrupt_db "$CANVAS_FIXTURE_ROOT/persona/broken.sqlite"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a corrupt Canvas database makes the run incomplete" 3 "$RUN_RC"
status_has_reason db_quick_check_failed; verdict "#560 s2: Canvas corruption uses the same reason"
rm -f "$CANVAS_FIXTURE_ROOT/persona/broken.sqlite"
# Under projects/ a broken file is an event only (a deliberate fixture).
corrupt_db "$PERSONA_FIXTURE_ROOT/projects/fixture.db"
corrupt_db "$CANVAS_FIXTURE_ROOT/projects/fixture.sqlite"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a broken database under projects/ stays complete" 0 "$RUN_RC"
assert "#560 s2: it is logged as an event" grep -Eq 'event=db_quick_check_failed scope=projects count=2' "$LOG"
status_lacks_reason db_quick_check_failed; verdict "#560 s2: no incomplete reason for it"
rm -f "$PERSONA_FIXTURE_ROOT/projects/fixture.db" "$CANVAS_FIXTURE_ROOT/projects/fixture.sqlite"

# Failed persona pause: the helper's failure marker turns "paused" into "online".
touch "$CONTROL_DRY/persona-pause-failed"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
check "#560 s2: a failed persona pause still captures" 0 "$RUN_RC"
assert "#560 s2: persona_capture reports consistency=online" grep -Eq 'event=persona_capture .*consistency=online' "$LOG"
assert "#560 s2: the manifest says online" grep -Eq '^persona_capture +: complete \(alpha; online\)$' "$STAGE/MANIFEST.txt"
rm -f "$CONTROL_DRY/persona-pause-failed"
run_backup_env "${decl_args[@]}" -- --non-interactive --stage-only
assert "#560 s2: without the marker the capture reports paused" grep -Eq 'event=persona_capture .*consistency=paused' "$LOG"
if (( EUID != 0 )); then chmod 700 "$ETC_FAKE/persona-keys"; chmod 600 "$ETC_FAKE/persona-keys/alpha.key"; fi

# restore.sh saves env/stack.env beside the live file and never over it.
STACK_RESTORE_SH="$TMPROOT/stack-restore-block.sh"
sed -n '/^# --- stack\.env (API keys/,/^fi$/p' "$REPO_SRC/backup/restore.sh" > "$STACK_RESTORE_SH"
assert "#560 restore: the stack.env block was found in restore.sh" test -s "$STACK_RESTORE_SH"
SR="$TMPROOT/stack-restore"; rm -rf "$SR"; mkdir -p "$SR/etc" "$SR/staged/env"
printf 'LIVE=unchanged\n' > "$SR/etc/stack.env"; chmod 600 "$SR/etc/stack.env"
printf 'OLD_BACKUP_KEY=%s\n' "$STACK_SECRET" > "$SR/staged/env/stack.env"
run_stack_restore() {
  bash -c 'ok() { printf "OK %s\n" "$*"; }; warn() { printf "WARN %s\n" "$*" >&2; }
    source "$1"' _ "$STACK_RESTORE_SH" > "$TMPROOT/out" 2>&1
}
export STAGED_ROOT="$SR/staged" HAVEN_STACK_ENV_FILE="$SR/etc/stack.env" HAVEN_ENV_FILE="$SR/etc/haven.env" STAMP=20260101-000000
run_stack_restore
assert "#560 restore: the staged stack file is saved as .restored-<stamp>" cmp -s "$SR/staged/env/stack.env" "$SR/etc/stack.env.restored-20260101-000000"
assert "#560 restore: the saved copy is 0600" test "$(stat -c %a "$SR/etc/stack.env.restored-20260101-000000")" = 600
assert "#560 restore: the live stack file is untouched" grep -qx 'LIVE=unchanged' "$SR/etc/stack.env"
# Arguments are passed to the child shell.
assert "#560 restore: the secret is not printed" bash -c '! grep -qF -- "$2" "$1"' _ "$TMPROOT/out" "$STACK_SECRET"
printf 'SECOND=attempt\n' > "$SR/staged/env/stack.env"
run_stack_restore
assert "#560 restore: an existing saved copy is never overwritten" grep -q 'OLD_BACKUP_KEY' "$SR/etc/stack.env.restored-20260101-000000"
rm -f "$SR/staged/env/stack.env"; ln -s "$SR/etc/stack.env" "$SR/staged/env/stack.env"
STAMP=20260101-000001 run_stack_restore
assert "#560 restore: a staged symlink is refused" test ! -e "$SR/etc/stack.env.restored-20260101-000001"
unset STAGED_ROOT HAVEN_STACK_ENV_FILE HAVEN_ENV_FILE STAMP

CANVAS_CAPTURE="$TMPROOT/canvas-capture"
cp -a "$STAGE" "$CANVAS_CAPTURE"
SNAPSHOT_SRC="$CANVAS_CAPTURE" RESTORE_ARGS="$TMPROOT/canvas-restore.args" run_restore_env -- --test --keep
check "Canvas scratch restore succeeds" 0 "$RUN_RC"
canvas_scratch="$(grep -A1 -Fx -- --target "$TMPROOT/canvas-restore.args" | tail -n1)"
canvas_rows="$("$REAL_SQLITE3" "$canvas_scratch/files/canvas_data/persona/state.sqlite" 'select count(*) from t;')"
assert "Canvas WAL rows survive scratch restore" test "$canvas_rows" = 7
assert "Canvas default workspace survives scratch restore" cmp -s \
  "$CANVAS_FIXTURE_ROOT/$canvas_workspace/file.txt" "$canvas_scratch/files/canvas_data/$canvas_workspace/file.txt"
assert "Canvas scratch restore preserves its key" cmp -s "$CANVAS_CAPTURE/env/canvas-state-key" "$canvas_scratch/env/canvas-state-key"
assert "Scratch restore preserves persona reservations" \
  cmp -s "$PERSONA_FIXTURE_RECORD" "$canvas_scratch/env/persona-identities"
printf 'duplicate:997:995\n' >> "$CANVAS_CAPTURE/env/persona-identities"
SNAPSHOT_SRC="$CANVAS_CAPTURE" run_restore_env -- --test
check "Scratch restore rejects duplicate reserved UIDs" 1 "$RUN_RC"
cp -a "$STAGE/env/persona-identities" "$CANVAS_CAPTURE/env/persona-identities"
printf 'duplicate:997:995\n' >> "$PERSONA_FIXTURE_RECORD"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Invalid persona reservations mark backup incomplete" 3 "$RUN_RC"
assert "Invalid persona reservations are omitted" test ! -e "$STAGE/env/persona-identities"
cp -a "$CANVAS_CAPTURE/env/persona-identities" "$PERSONA_FIXTURE_RECORD"
assert "Canvas scratch restore leaves the supervisor untouched" test ! -s "$DOCKER_LOG"

if (( EUID != 0 )); then
  chmod 000 "$CANVAS_FIXTURE_ROOT/projects/worktree.txt"
else
  # Root cannot reproduce an ordinary DAC read error. Disappear the required
  # source root instead, which must be reported the same way.
  mv "$CANVAS_FIXTURE_ROOT/projects" "$CANVAS_FIXTURE_ROOT/unavailable"
fi
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Enabled but unreadable Canvas makes the snapshot incomplete" 3 "$RUN_RC"
assert "No partial Canvas tree is published as restorable" test ! -e "$STAGE/files/canvas_data"
assert "Incomplete Canvas capture omits the settings key" test ! -e "$STAGE/env/canvas-state-key"
if (( EUID != 0 )); then chmod 600 "$CANVAS_FIXTURE_ROOT/projects/worktree.txt"; fi
rm -f "$CONTROL_DRY/canvas-ready"
run_backup_env "${canvas_args[@]}" -- --non-interactive --stage-only
check "Enabled Canvas without a writer hold is incomplete" 3 "$RUN_RC"

if [[ ${1:-} == --canvas-root ]]; then
  # CI runs the actual rsync/chown in an isolated temporary destination.
  # Account lookup and systemd are fixtures. Nothing addresses a host unit.
  root_data="$TMPROOT/canvas-restore-data"
  root_app="$TMPROOT/canvas-restore-app"
  mkdir -p "$root_data" "$root_app/scripts/lib" "$root_app/backup"
  sudo -n install -d -m 0700 "$root_data/canvas_data"
  sudo -n install -d -m 0700 -o 24567 -g 24567 \
    "$root_data/canvas_data/persona" "$root_data/canvas_data/projects"
  sudo -n install -m 0600 -o 24567 -g 24567 "$CANVAS_CAPTURE/files/canvas_data/projects/worktree.txt" \
    "$root_data/canvas_data/projects/prior.txt"
  mkdir -p "$root_app/bin"
  cat > "$root_app/bin/docker" <<'EOF'
#!/usr/bin/env bash
printf %s "${CANVAS_WRITERS:-}"
EOF
  chmod +x "$root_app/bin/docker"
  sed -n '/^canvas_restore_ids() {/,/^)/p' "$REPO_SRC/backup/restore.sh" > "$root_app/function.sh"
  root_rc=0
  canvas_restore() { # DATA_DIR RUNNING_CONTAINER
    sudo -n env PATH="$root_app/bin:$PATH" HAVEN_DATA_DIR="$1" STAGED_ROOT="$CANVAS_CAPTURE" \
      CANVAS_IDS=24567:24567 CANVAS_WRITERS="$2" \
      bash -c 'set -Eeuo pipefail
        die() { echo "$*" >&2; exit 1; }
        warn() { echo "$*" >&2; }
        log() { :; }; ok() { :; }; event() { :; }
        _haven_file_get() { :; }
        source "$1/function.sh"
        restore_canvas' _ "$root_app"
  }
  canvas_restore "$root_data" "" > "$TMPROOT/canvas-root.out" 2>&1 || root_rc=$?
  check "Canvas live-restore logic succeeds in the isolated fixture" 0 "$root_rc"
  if (( root_rc != 0 )); then cat "$TMPROOT/canvas-root.out"; fi
  assert "Canvas restore applies the destination persona UID/GID" test \
    "$(sudo -n stat -c '%u:%g:%a' "$root_data/canvas_data/projects/worktree.txt")" = 24567:24567:600
  assert "Canvas live restore preserves default workspace contents" sudo -n cmp -s \
    "$CANVAS_CAPTURE/files/canvas_data/$canvas_workspace/file.txt" "$root_data/canvas_data/$canvas_workspace/file.txt"
  assert "Canvas workspace is restored under the destination persona UID/GID" test \
    "$(sudo -n stat -c '%u:%g:%a' "$root_data/canvas_data/$canvas_workspace/file.txt")" = 24567:24567:600
  assert "Canvas restore keeps the prior tree in a protected safety directory" test -n \
    "$(sudo -n find "$root_data" -path '*/previous/projects/prior.txt' -print -quit)"
  assert "Canvas recovered key is root-owned and private" test \
    "$(sudo -n stat -c '%u:%a' "$root_data/canvas_data/settings-key.recovered")" = 0:600
  writer_rc=0
  canvas_restore "$root_data" haven-canvas >/dev/null 2>&1 || writer_rc=$?
  check "Canvas restore refuses while a Canvas container runs" 1 "$writer_rc"
  fresh="$TMPROOT/canvas-restore-fresh"
  mkdir -p "$fresh"
  fresh_rc=0
  canvas_restore "$fresh" "" >/dev/null 2>&1 || fresh_rc=$?
  check "Canvas data restores onto a host that never ran Canvas" 0 "$fresh_rc"
  assert "the fresh Canvas tree has a private root-owned parent" test \
    "$(sudo -n stat -c '%u:%a' "$fresh/canvas_data")" = 0:700
  sudo -n rm -rf -- "$fresh"
  sudo -n rm -rf -- "$root_data"
fi

# ---------------------------------------------------------------------------
# hermes_data restore ownership (#343).
#
#   own3) restore.sh's restore_hermes_ownership, invoked as a uid other than
#         HAVEN_UID, targets HAVEN_UID:HAVEN_GID, never the invoker, and puts
#         only real (non-symlink) guard entries of non-dot profiles back to
#         root:root 0755. Without HAVEN_UID it keeps the legacy invoker chown.
#         A failed chown warns and records restore_hermes_ownership_failed.
#   own4) with --canvas-root (CI, sudo): a real root-run restore ends with
#         HAVEN_UID ownership plus root-owned guard entries.
# ---------------------------------------------------------------------------
OWN="$TMPROOT/own"
OWN_STUB="$OWN/stub"
mkdir -p "$OWN_STUB"
sed -n '/^restore_hermes_ownership() {/,/^}/p' "$REPO_SRC/backup/restore.sh" > "$OWN/restore-own.sh"
assert "own: restore ownership function extracted" grep -q '^}' "$OWN/restore-own.sh"

# own3: chown/chmod are stubs that log argv; id reports an invoker uid that
# differs from HAVEN_UID, so a target derived from the invoker is visible.
cat > "$OWN_STUB/chown" <<'EOF'
#!/usr/bin/env bash
printf 'chown %s\n' "$*" >> "$OWN_LOG"
exit "${OWN_CHOWN_RC:-0}"
EOF
cat > "$OWN_STUB/chmod" <<'EOF'
#!/usr/bin/env bash
printf 'chmod %s\n' "$*" >> "$OWN_LOG"
EOF
cat > "$OWN_STUB/id" <<'EOF'
#!/usr/bin/env bash
echo 4242
EOF
chmod +x "$OWN_STUB/chown" "$OWN_STUB/chmod" "$OWN_STUB/id"
OD="$OWN/data"
OH="$OD/hermes_data"
mkdir -p "$OH/profiles/builder/agent-hooks" "$OH/profiles/.hidden/agent-hooks" \
         "$OH/profiles/linked" "$OH/profiles/sl/agent-hooks" "$OWN/elsewhere"
printf 'x\n' > "$OH/profiles/builder/agent-hooks/secret-guard.py"
printf 'x\n' > "$OWN/elsewhere/secret-guard.py"
ln -s "$OWN/elsewhere" "$OH/profiles/linked/agent-hooks"
ln -s "$OWN/elsewhere/secret-guard.py" "$OH/profiles/sl/agent-hooks/secret-guard.py"
own_restore() {  # own_restore <env K=V...>
  : > "$OWN_LOG"
  OWN_RC=0
  # $1 expands in the child shell, not here.
  env PATH="$OWN_STUB:$PATH" OWN_LOG="$OWN_LOG" HAVEN_DATA_DIR="$OD" "$@" \
    bash -c 'set -Eeuo pipefail
      warn() { echo "WARN $*"; }; ok() { echo "OK $*"; }
      event() { echo "EVENT $*"; }
      source "$1"; restore_hermes_ownership' _ "$OWN/restore-own.sh" > "$TMPROOT/out" 2>&1 || OWN_RC=$?
}
OWN_LOG="$OWN/calls.log"
own_restore HAVEN_UID=999 HAVEN_GID=983
check "own3: configured restore ownership succeeds" 0 "$OWN_RC"
assert "own3: tree goes to HAVEN_UID:HAVEN_GID, symlinks not followed" \
  test "$(head -n1 "$OWN_LOG")" = "chown -R -P 999:983 $OH"
assert "own3: the invoking uid is never a target" bash -c "! grep -q 4242 '$OWN_LOG'"
assert "own3: guard directory back to root:root 0755" bash -c \
  "grep -Fxq 'chown -h 0:0 $OH/profiles/builder/agent-hooks' '$OWN_LOG' &&
   grep -Fxq 'chmod 0755 $OH/profiles/builder/agent-hooks' '$OWN_LOG'"
assert "own3: guard file back to root:root 0755" bash -c \
  "grep -Fxq 'chown -h 0:0 $OH/profiles/builder/agent-hooks/secret-guard.py' '$OWN_LOG' &&
   grep -Fxq 'chmod 0755 $OH/profiles/builder/agent-hooks/secret-guard.py' '$OWN_LOG'"
assert "own3: dot profile, symlinked guard dir and symlinked guard file untouched" bash -c \
  "! grep -Eq '\\.hidden|/linked/|/sl/agent-hooks/secret-guard' '$OWN_LOG' &&
   grep -Fxq 'chown -h 0:0 $OH/profiles/sl/agent-hooks' '$OWN_LOG'"
assert "own3: exactly 7 calls (tree; 2 real guard dirs and 1 real guard file, chown + chmod each)" \
  test "$(grep -c '' "$OWN_LOG")" = 7
assert "own3: success reported" grep -q '^OK hermes_data owned by HAVEN_UID=999' "$TMPROOT/out"

own_restore HAVEN_UID=999 HAVEN_GID=
assert "own3: HAVEN_GID unset changes the owner only" \
  test "$(head -n1 "$OWN_LOG")" = "chown -R -P 999 $OH"

own_restore HAVEN_UID= HAVEN_GID=
check "own3: legacy restore ownership succeeds" 0 "$OWN_RC"
assert "own3: legacy (no HAVEN_UID) keeps the invoker chown and nothing else" \
  test "$(cat "$OWN_LOG")" = "chown -R -P 4242:4242 $OH"

own_restore HAVEN_UID='9 9' HAVEN_GID=983
assert "own3: non-numeric HAVEN_UID changes nothing and is reported" bash -c \
  "test ! -s '$OWN_LOG' && grep -q 'reason=invalid_identity' '$TMPROOT/out'"

own_restore HAVEN_UID=999 HAVEN_GID=983 OWN_CHOWN_RC=1
check "own3: a chown failure does not abort the restore" 0 "$OWN_RC"
assert "own3: a chown failure warns and records the event" bash -c \
  "grep -q '^WARN Could not set hermes_data' '$TMPROOT/out' &&
   grep -q 'restore_hermes_ownership_failed reason=chown_failed' '$TMPROOT/out' &&
   ! grep -q '^OK ' '$TMPROOT/out'"

if [[ ${1:-} == --canvas-root ]]; then
  # own4: the real chown, as root, in an isolated temporary destination.
  RD="$TMPROOT/own-root-data"
  RH="$RD/hermes_data"
  mkdir -p "$RH/profiles/builder/agent-hooks" "$RH/profiles/reviewer/agent-hooks" "$RH/kanban"
  printf 'x\n' > "$RH/profiles/builder/agent-hooks/secret-guard.py"
  printf 'x\n' > "$RH/profiles/reviewer/agent-hooks/secret-guard.py"
  printf 'k\n' > "$RH/profiles/builder/.env"
  printf 'd\n' > "$RH/kanban/state.db"
  chmod 0700 "$RH/profiles/reviewer/agent-hooks"  # drifted mode is repaired
  own4_rc=0
  # The braces keep the redirect, so the fixture log stays owned by the test account.
  { sudo -n env HAVEN_DATA_DIR="$RD" HAVEN_UID=24568 HAVEN_GID=24569 \
    bash -c 'set -Eeuo pipefail
      warn() { echo "WARN $*"; }; ok() { echo "OK $*"; }; event() { echo "EVENT $*"; }
      source "$1"; restore_hermes_ownership' _ "$OWN/restore-own.sh"; } > "$TMPROOT/out" 2>&1 || own4_rc=$?
  check "own4: root-run restore ownership succeeds" 0 "$own4_rc"
  assert "own4: data owned by HAVEN_UID:HAVEN_GID" test \
    "$(stat -c '%u:%g' "$RH" "$RH/kanban/state.db" "$RH/profiles/builder/.env" | sort -u)" = 24568:24569
  assert "own4: guard entries root:root 0755" test \
    "$(stat -c '%u:%g:%a' "$RH"/profiles/*/agent-hooks "$RH"/profiles/*/agent-hooks/secret-guard.py | sort -u)" = 0:0:755
  sudo -n rm -rf -- "$RD"
fi


# ---------------------------------------------------------------------------
# Forget (#507): remove named personas from the repository on request.
# backup.sh --forget-personas loads credentials as the upload does, then hands
# off to backup-forget-persona.sh. restic is a stub that models a repository as
# one directory per snapshot holding a list of paths, so "no snapshot lists the
# persona's files" can be asserted. Credentials here are distinctive so any leak
# into output, the log or the result file is caught.
# ---------------------------------------------------------------------------
FSTUB="$TMPROOT/fstub"; FREPO="$TMPROOT/frepo"; FWORK="$TMPROOT/fwork"; FDATA="$TMPROOT/fdata"
FCONF="$TMPROOT/fconf"; FLOG="$TMPROOT/frestic.log"
mkdir -p "$FSTUB" "$FWORK" "$FDATA" "$FCONF"; chmod 700 "$FCONF"
SECRET_KEY="SECRETKEYVALUE9f3a"; SECRET_URL="forget-bucket-9f3a.invalid"
printf 'RESTIC_REPOSITORY=s3:https://%s/bucket\nAWS_ACCESS_KEY_ID=ACCESSIDVALUE9f3a\nAWS_SECRET_ACCESS_KEY=%s\n' "$SECRET_URL" "$SECRET_KEY" > "$FCONF/r2.env"
printf 'REPOPASSWORD9f3a\n' > "$FCONF/repo-password"; chmod 600 "$FCONF/r2.env" "$FCONF/repo-password"
cat > "$FSTUB/restic" <<'RESTIC_STUB'
#!/usr/bin/env bash
# Fixture repository: $FREPO/<snapshot>/paths, one absolute path per line.
printf '%s\n' "$*" >> "$FLOG"
case "$1" in
  rewrite)
    [[ "${FAKE_RESTIC_LOCK:-}" == 1 ]] && { echo "repository is already locked (synthetic-lock-detail ${RESTIC_REPOSITORY:-})" >&2; exit 11; }
    if [[ "${FAKE_RESTIC_DENY:-}" == rewrite ]]; then
      echo "Fatal: AccessDenied: Access Denied. status code: 403, request id: synthetic ${AWS_SECRET_ACCESS_KEY:-} ${RESTIC_REPOSITORY:-}" >&2; exit 1
    fi
    [[ "${FAKE_RESTIC_FAIL:-}" == rewrite ]] && { echo "synthetic unknown failure ${RESTIC_REPOSITORY:-}" >&2; exit 1; }
    pats=(); prev=""
    for a in "$@"; do [[ "$prev" == --exclude ]] && pats+=("$a"); prev="$a"; done
    for d in "$FREPO"/*/; do
      for pat in "${pats[@]}"; do
        persona="${pat##*/}"
        case "$pat" in
          */env/personas/*.env) grep -vxE ".*/env/personas/${persona}" "${d}paths" > "${d}paths.new" || true ;;
          *) grep -vE "/files/personas/${persona}(/|\$)" "${d}paths" > "${d}paths.new" || true ;;
        esac
        mv -f "${d}paths.new" "${d}paths"
      done
    done
    echo "rewrote snapshots ${RESTIC_REPOSITORY:-}"; exit 0 ;;
  prune)
    [[ "${FAKE_RESTIC_DENY:-}" == prune ]] && { echo "Fatal: Object Lock retention: DeleteObject AccessDenied ${AWS_SECRET_ACCESS_KEY:-}" >&2; exit 1; }
    touch "$FREPO/.pruned"; echo "pruned ${RESTIC_REPOSITORY:-}"; exit 0 ;;
  version) echo "restic 0.0.0 (forget stub)"; exit 0 ;;
  snapshots) exit 0 ;;
  *) exit 1 ;;
esac
RESTIC_STUB
chmod +x "$FSTUB/restic"
export FREPO FLOG

STAGEKEEP="$FWORK/.backup-staging"
mkfrepo() {  # fresh fixture repository with two snapshots and several personas
  rm -rf "$FREPO"; mkdir -p "$FREPO/s1" "$FREPO/s2"; : > "$FLOG"
  local d base=/var/lib/haven-backup/.backup-staging
  for d in s1 s2; do
    {
      printf '%s\n' "$base/env/persona-identities" "$base/files/hermes/state.db"
      printf '%s\n' "$base/env/personas/alpha.env" "$base/env/personas/alpha-two.env" "$base/env/personas/beta.env"
      printf '%s\n' "$base/files/personas/alpha/files/a.txt" "$base/files/personas/alpha/hermes/x.db"
      printf '%s\n' "$base/files/personas/alpha-two/files/keep.txt" "$base/files/personas/beta/files/b.txt"
    } > "$FREPO/$d/paths"
  done
}
frepo_lists() { grep -qE "/files/personas/$1(/|\$)" "$FREPO"/*/paths; }
forget_request() {  # forget_request <names...> : a request file the script will trust (test owner)
  rm -f "$FWORK/forget-request"; printf '%s\n' "$@" > "$FWORK/forget-request"; chmod 640 "$FWORK/forget-request"
}
run_forget() {  # run_forget <extra env K=V...>; sets RUN_RC
  run_backup_env BACKUP_CONF_DIR="$FCONF" HAVEN_WORK_DIR="$FWORK" HAVEN_DATA_DIR="$FDATA" \
    PATH="$FSTUB:$PATH" HAVEN_FORGET_TEST=1 "$@" -- --forget-personas
}
no_leak() {  # nothing credential-shaped or restic-shaped in the output, log or result file
  ! grep -rqE "$SECRET_KEY|ACCESSIDVALUE9f3a|REPOPASSWORD9f3a|$SECRET_URL|synthetic" "$TMPROOT/out" "$LOG" "$FWORK/forget-result" 2>/dev/null
}
mkdir -p "$STAGEKEEP"; echo staged > "$STAGEKEEP/marker"

# F1: success. alpha is gone from every snapshot, others intact, prune ran.
mkfrepo; forget_request alpha
run_forget
check "forget: success exits 0" 0 "$RUN_RC"
assert "forget: no snapshot lists alpha" bash -c "! grep -rqE '/files/personas/alpha/' '$FREPO'/*/paths"
frepo_lists alpha-two; verdict "forget: alpha-two (same prefix) intact"
frepo_lists beta; verdict "forget: beta intact"
assert "forget: env/persona-identities and shared files intact" bash -c "grep -q 'env/persona-identities' '$FREPO/s1/paths' && grep -q 'hermes/state.db' '$FREPO/s2/paths'"
assert "forget: prune ran after the rewrite" bash -c "[[ -e '$FREPO/.pruned' ]] && [[ \"\$(head -1 '$FLOG' | cut -d' ' -f1)\" == rewrite ]]"
assert "forget: rewrite is scoped to this host and the haven tags" grep -qE '^rewrite --forget --host .+ --tag haven --tag hybrid-ai --exclude /\*\*/files/personas/alpha --exclude /\*\*/env/personas/alpha\.env$' "$FLOG"
assert "forget: the persona's declaration is removed from every snapshot" bash -c "! grep -rq 'env/personas/alpha.env' '$FREPO'/*/paths"
assert "forget: other declarations (alpha-two, beta) intact" bash -c "grep -q 'env/personas/alpha-two.env' '$FREPO/s1/paths' && grep -q 'env/personas/beta.env' '$FREPO/s2/paths'"
assert "forget: result file says removed" grep -qx 'persona=alpha status=removed reason=rewrite_and_prune_ok' "$FWORK/forget-result"
assert "forget: result file is world-readable, not writable" test "$(stat -c %a "$FWORK/forget-result")" = 644
assert "forget: request file consumed" test ! -e "$FWORK/forget-request"
assert "forget: staging directory untouched" test -f "$STAGEKEEP/marker"
log_has 'forget_result'; verdict "forget: result event logged"
no_leak; verdict "forget: nothing from credentials or restic is printed"

# F2: several personas in one request.
mkfrepo; forget_request alpha beta
run_forget
check "forget: two personas exit 0" 0 "$RUN_RC"
assert "forget: both removed, alpha-two kept" bash -c "! grep -rqE '/files/personas/(alpha|beta)/' '$FREPO'/*/paths && grep -q 'alpha-two' '$FREPO/s1/paths'"
assert "forget: both reported" bash -c "grep -qx 'persona=alpha status=removed reason=rewrite_and_prune_ok' '$FWORK/forget-result' && grep -qx 'persona=beta status=removed reason=rewrite_and_prune_ok' '$FWORK/forget-result'"

# F3: restic holds the repository (nightly backup mid-upload): refuse, change nothing.
mkfrepo; forget_request alpha
run_forget FAKE_RESTIC_LOCK=1
check "forget: locked repository exits 75 (busy)" 75 "$RUN_RC"
assert "forget: busy result recorded" grep -q 'persona=alpha status=busy reason=repository_locked_rewrite' "$FWORK/forget-result"
frepo_lists alpha; verdict "forget: nothing rewritten while locked"
assert "forget: no prune while locked" test ! -e "$FREPO/.pruned"
no_leak; verdict "forget: lock detail not leaked"

# F4: the nightly backup, upload or check unit is active (or its state cannot be
# read): never starts restic.
for st in active activating reloading unreadable-state; do
  mkfrepo; forget_request alpha
  run_forget FAKE_UNIT_STATE="$st"
  check "forget: unit state '$st' exits 75 (busy)" 75 "$RUN_RC"
  assert "forget: unit state '$st' ran no restic command" test ! -s "$FLOG"
  assert "forget: unit state '$st' recorded nightly_backup_active" grep -q 'status=busy reason=nightly_backup_active' "$FWORK/forget-result"
done

# F5: Object Lock / delete-denied token on rewrite and on prune.
mkfrepo; forget_request alpha
run_forget FAKE_RESTIC_DENY=rewrite
check "forget: Object Lock denial on rewrite exits 4" 4 "$RUN_RC"
assert "forget: distinct blocked result" grep -qx 'persona=alpha status=blocked_object_lock reason=delete_denied_rewrite' "$FWORK/forget-result"
no_leak; verdict "forget: nothing printed from credentials on denial"
assert "forget: denial prunes nothing" test ! -e "$FREPO/.pruned"
mkfrepo; forget_request alpha
run_forget FAKE_RESTIC_DENY=prune
check "forget: Object Lock denial on prune exits 4" 4 "$RUN_RC"
assert "forget: prune denial is blocked, naming the stage" grep -qx 'persona=alpha status=blocked_object_lock reason=delete_denied_prune' "$FWORK/forget-result"
no_leak; verdict "forget: nothing printed from credentials on prune denial"

# F6: any other restic failure fails closed.
mkfrepo; forget_request alpha
run_forget FAKE_RESTIC_FAIL=rewrite
check "forget: unknown restic failure exits 1" 1 "$RUN_RC"
assert "forget: failed result" grep -qx 'persona=alpha status=failed reason=rewrite_failed' "$FWORK/forget-result"
no_leak; verdict "forget: failure output not leaked"

# F7: bad requests never reach restic.
bad_request() {  # bad_request <label> <expected rc> <names...>
  local label="$1" want="$2"; shift 2
  mkfrepo; forget_request "$@"
  run_forget
  check "forget: $label exits $want" "$want" "$RUN_RC"
  assert "forget: $label ran no restic command" test ! -s "$FLOG"
  frepo_lists alpha; verdict "forget: $label left the repository alone"
}
bad_request "path traversal name" 2 '../alpha'
bad_request "uppercase name" 2 'Alpha'
bad_request "reserved name" 2 'backup'
bad_request "canvas" 2 'canvas'
bad_request "option-looking name" 2 '-alpha'
bad_request "glob name" 2 'al*'
bad_request "duplicate name" 2 alpha alpha
bad_request "empty line" 2 alpha ''
bad_request "empty request" 2
mkfrepo; names=(); for i in $(seq 1 21); do names+=("p$i"); done; forget_request "${names[@]}"
run_forget; check "forget: 21 names exits 2" 2 "$RUN_RC"
assert "forget: 21 names ran no restic command" test ! -s "$FLOG"
assert "forget: bad request is recorded as refused" grep -q 'request=refused status=failed reason=bad_request' "$FWORK/forget-result"

# F8: an untrusted request file is refused (symlink, group-writable, wrong owner).
mkfrepo; rm -f "$FWORK/forget-request"; printf 'alpha\n' > "$FWORK/real-request"; ln -s "$FWORK/real-request" "$FWORK/forget-request"
run_forget; check "forget: symlinked request exits 2" 2 "$RUN_RC"
assert "forget: symlinked request ran no restic command" test ! -s "$FLOG"
assert "forget: symlinked request reported untrusted" grep -q 'reason=request_untrusted' "$FWORK/forget-result"
rm -f "$FWORK/real-request"
mkfrepo; forget_request alpha; chmod 660 "$FWORK/forget-request"
run_forget; check "forget: group-writable request exits 2" 2 "$RUN_RC"
assert "forget: group-writable request ran no restic command" test ! -s "$FLOG"
if [[ "$(id -u)" != 0 ]]; then
  mkfrepo; forget_request alpha
  run_forget HAVEN_FORGET_TEST=0
  check "forget: request not owned by root exits 2" 2 "$RUN_RC"
  assert "forget: foreign-owned request ran no restic command" test ! -s "$FLOG"
  assert "forget: foreign-owned request is removed, never replayed" test ! -e "$FWORK/forget-request"
else
  echo "SKIP: forget wrong-owner case cannot be exercised as root"
fi
mkfrepo; rm -f "$FWORK/forget-request"
run_forget; check "forget: no request file exits 2" 2 "$RUN_RC"

# F9: a persona that still has live data is never removed from backups.
mkfrepo; forget_request alpha; mkdir -p "$FDATA/alpha_data"
run_forget; check "forget: live persona exits 2" 2 "$RUN_RC"
assert "forget: live persona ran no restic command" test ! -s "$FLOG"
assert "forget: live persona reported" grep -q 'persona=alpha status=failed reason=persona_still_present' "$FWORK/forget-result"
rmdir "$FDATA/alpha_data"

# F10: missing credentials fail closed before restic runs.
mkfrepo; forget_request alpha
EMPTYF="$TMPROOT/fempty"; mkdir -p "$EMPTYF"; chmod 700 "$EMPTYF"
run_backup_env BACKUP_CONF_DIR="$EMPTYF" HAVEN_WORK_DIR="$FWORK" HAVEN_DATA_DIR="$FDATA" PATH="$FSTUB:$PATH" HAVEN_FORGET_TEST=1 -- --forget-personas
check "forget: missing credentials exit 1" 1 "$RUN_RC"
assert "forget: missing credentials ran no restic command" test ! -s "$FLOG"
mkfrepo; forget_request alpha
RUN_RC=0; env -i PATH="$FSTUB:$PATH" HOME="$TMPROOT" HAVEN_WORK_DIR="$FWORK" HAVEN_DATA_DIR="$FDATA" HAVEN_FORGET_TEST=1 \
  bash "$REPO/backup/backup-forget-persona.sh" alpha > "$TMPROOT/out" 2>&1 || RUN_RC=$?
check "forget: script run without credentials in its environment exits 1" 1 "$RUN_RC"
assert "forget: no-credentials run ran no restic command" test ! -s "$FLOG"

# F11: a second removal while one runs is refused, not queued.
mkfrepo; forget_request alpha
( exec 9> "$FWORK/forget.lock"; flock 9; sleep 4 ) & HOLD=$!
sleep 1
run_forget; check "forget: a concurrent removal exits 75" 75 "$RUN_RC"
assert "forget: concurrent removal ran no restic command" test ! -s "$FLOG"
wait "$HOLD" || true

# F12: the owner CLI form (names as arguments) validates the same way.
forget_cli() {  # forget_cli <names...> : script run directly with credentials in its environment
  RUN_RC=0
  env HAVEN_WORK_DIR="$FWORK" HAVEN_DATA_DIR="$FDATA" PATH="$FSTUB:$PATH" BACKUP_LOG="$LOG" \
    RESTIC_REPOSITORY="s3:https://$SECRET_URL/bucket" AWS_ACCESS_KEY_ID=ACCESSIDVALUE9f3a AWS_SECRET_ACCESS_KEY="$SECRET_KEY" \
    RESTIC_PASSWORD_FILE="$FCONF/repo-password" \
    bash "$REPO/backup/backup-forget-persona.sh" "$@" > "$TMPROOT/out" 2>&1 || RUN_RC=$?
}
mkfrepo; forget_cli alpha
check "forget: names as arguments exit 0" 0 "$RUN_RC"
assert "forget: argument form removed alpha" bash -c "! grep -rqE '/files/personas/alpha/' '$FREPO'/*/paths"
mkfrepo; forget_cli 'alpha;touch /tmp/x'
check "forget: a shell-looking name exits 2" 2 "$RUN_RC"
assert "forget: shell-looking name ran no restic command" test ! -s "$FLOG"
assert "forget: staging directory still untouched at the end" test -f "$STAGEKEEP/marker"


# ---------------------------------------------------------------------------
# Weekly restore test (#523): restore.sh --scheduled and --clean-scratch.
# Cleanup on success, failure and kill; no persona plaintext in the unencrypted
# scratch copy; disk-space guard; busy refusal; fail closed; no credential leak.
# ---------------------------------------------------------------------------
RTROOT="$TMPROOT/rt"; RTWORK="$RTROOT/work"; RTCREDS="$RTROOT/creds"
mkdir -p "$RTWORK" "$RTCREDS" "$RTROOT/empty-conf"
chmod 700 "$RTCREDS"
RT_SECRET="SECRETKEYVALUE-7c1d"
printf 'RESTIC_REPOSITORY=s3:https://example.invalid/bucket\nAWS_ACCESS_KEY_ID=ACCESSIDVALUE-2b9e\nAWS_SECRET_ACCESS_KEY=%s\n' "$RT_SECRET" > "$RTCREDS/r2.env"
printf 'REPOPASSWORD-5e5e\n' > "$RTCREDS/repo-password"
chmod 600 "$RTCREDS/r2.env" "$RTCREDS/repo-password"
RT_SNAP_SRC="$TMPROOT/rt-snapshot"
rm -rf "$RT_SNAP_SRC"; cp -a "$CAPTURE" "$RT_SNAP_SRC"
mkdir -p "$RT_SNAP_SRC/files/personas/alpha/projects"
printf 'persona secret plaintext\n' > "$RT_SNAP_SRC/files/personas/alpha/projects/notes.txt"
RTCALLS="$RTROOT/restic.calls"

run_sched() {  # run_sched <env K=V...> -- <restore args...>; sets RUN_RC, output in $RTROOT/out
  local -a envs=()
  while [[ $# -gt 0 && "$1" != -- ]]; do envs+=("$1"); shift; done
  shift
  RUN_RC=0
  : > "$RTCALLS"
  env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" \
      HAVEN_LOG_DIR="$RTROOT/log" HAVEN_WORK_DIR="$RTWORK" BACKUP_CONF_DIR="$RTROOT/empty-conf" \
      CREDENTIALS_DIRECTORY="$RTCREDS" SNAPSHOT_SRC="$RT_SNAP_SRC" RESTIC_CALLS="$RTCALLS" \
      DF_AVAIL=50000000000 PATH="$STUB:$PATH" "${VS_ENV[@]}" "${envs[@]}" \
    bash "$APP2/backup/restore.sh" "$@" > "$RTROOT/out" 2>&1 || RUN_RC=$?
}
rt_scratch() { compgen -G "$VS_DIR/restore-*" >/dev/null; }
rt_result_has() { grep -Eq -- "$1" "$RTWORK/restore-test-result"; }
rt_no_secret() {
  ! grep -rqE "$RT_SECRET|ACCESSIDVALUE-2b9e|REPOPASSWORD-5e5e" "$RTROOT/out" "$RTWORK/restore-test-result" "$RTROOT/log" 2>/dev/null
}

# Success: verified, cleaned up, persona tree excluded and verified without being restored.
run_sched -- --scheduled
check "weekly restore test: success exit code" 0 "$RUN_RC"
assert "weekly restore test: scratch copy removed" test ! -e "$VS_DIR"
rt_result_has '^time=[0-9TZ:-]+ exit=0 status=success reason=ok$'; verdict "weekly restore test: result says success"
rt_result_has '^snapshot=beef5678 databases_checked=2 databases_passed=2 persona_paths=2 scratch_removed=yes scratch_encrypted=yes scratch_erased=yes$'; verdict "weekly restore test: result names snapshot, databases and removal"
assert "weekly restore test: the named snapshot is the one sized, restored and listed" \
  bash -c "grep -q '^stats .* beef5678 ' '$RTCALLS' && grep -q '^restore beef5678 ' '$RTCALLS' && grep -q '^ls --json beef5678 ' '$RTCALLS'"
assert "weekly restore test: restore excludes the persona tree" grep -Fq -- '--exclude /**/files/personas' "$RTCALLS"
assert "weekly restore test: persona paths verified by a data subset check" grep -Eq '^check --read-data-subset=[0-9]+/20$' "$RTCALLS"
assert "weekly restore test: persona paths listed without restoring them" grep -Eq '^ls --json' "$RTCALLS"
assert "weekly restore test: lock and result are not world-writable" test "$(stat -c %a "$RTWORK/restore-test-result")" = 644
rt_no_secret; verdict "weekly restore test: credentials never printed or logged"

# Persona plaintext must never remain: if restic ignored the exclusion, fail closed and clean up.
run_sched RESTORE_IGNORE_EXCLUDE=1 -- --scheduled
assert "persona leak: run fails" test "$RUN_RC" -ne 0
assert "persona leak: scratch copy removed" test ! -e "$VS_DIR"
rt_result_has 'status=failed reason=persona_plaintext$'; verdict "persona leak: result is failed with the persona reason"
rt_result_has 'scratch_removed=yes scratch_encrypted=yes scratch_erased=yes$'; verdict "persona leak: result says the scratch was removed"

# Integrity failure: failed result, scratch removed.
RT_BAD="$TMPROOT/rt-bad-snapshot"; rm -rf "$RT_BAD"; mkdir -p "$RT_BAD/databases"
printf 'not a database\n' > "$RT_BAD/databases/corrupt.db"
run_sched SNAPSHOT_SRC="$RT_BAD" -- --scheduled
assert "integrity failure: run fails" test "$RUN_RC" -ne 0
assert "integrity failure: scratch copy removed" test ! -e "$VS_DIR"
rt_result_has 'status=failed reason='; verdict "integrity failure: result is failed"
assert "integrity failure: repository data check not reached" bash -c "! grep -q '^check' '$RTCALLS'"

# Repository data check failure fails closed.
run_sched RESTIC_CHECK_RC=1 -- --scheduled
assert "repository check failure: run fails" test "$RUN_RC" -ne 0
rt_result_has 'status=failed reason=repo_check_failed$'; verdict "repository check failure: result names it"
assert "repository check failure: scratch removed" test ! -e "$VS_DIR"

# An unknown snapshot fails closed before anything is restored.
for RT_CASE in RESTIC_LS_RC=1 RESTIC_LS_NO_HEADER=1; do
  run_sched "$RT_CASE" -- --scheduled
  assert "snapshot lookup ($RT_CASE): run fails" test "$RUN_RC" -ne 0
  rt_result_has 'status=failed reason=snapshot_lookup$'; verdict "snapshot lookup ($RT_CASE): result names the reason"
  assert "snapshot lookup ($RT_CASE): nothing was restored" bash -c "! grep -q '^restore' '$RTCALLS'"
done

# Disk-space guard: refuse before restoring anything, and when the size is unknown.
run_sched DF_AVAIL=2000000000 STATS_SIZE=5000000000 -- --scheduled
assert "space guard: too little room fails" test "$RUN_RC" -ne 0
assert "space guard: nothing was restored" bash -c "! grep -q '^restore' '$RTCALLS'"
rt_result_has 'status=failed reason=disk_space$'; verdict "space guard: result names the reason"
assert "space guard: no scratch directory created" test ! -e "$VS_DIR"
run_sched DF_AVAIL=1000000000 STATS_SIZE=1000 -- --scheduled
assert "space guard: the safety margin counts" test "$RUN_RC" -ne 0
run_sched STATS_SIZE=unknown -- --scheduled
assert "space guard: unknown snapshot size fails closed" test "$RUN_RC" -ne 0
assert "space guard: unknown size restored nothing" bash -c "! grep -q '^restore' '$RTCALLS'"
run_sched DF_AVAIL=1500000000 STATS_SIZE=1000 -- --scheduled
check "space guard: room for size plus margin passes" 0 "$RUN_RC"

# Busy: any nightly backup unit active, or another restore test running, skips
# cleanly (exit 75) and leaves the previous result and the repository alone.
run_sched -- --scheduled
RT_BEFORE="$(sha256sum "$RTWORK/restore-test-result")"
run_sched FAKE_UNIT_STATE=active -- --scheduled
check "busy: an active backup unit exits 75" 75 "$RUN_RC"
assert "busy: no restic command ran" bash -c "! grep -q '^restore\|^check\|^snapshots' '$RTCALLS'"
assert "busy: the previous result is untouched" test "$RT_BEFORE" = "$(sha256sum "$RTWORK/restore-test-result")"
assert "busy: no scratch directory" test ! -e "$VS_DIR"
run_sched FAKE_UNIT_STATE=unreadable -- --scheduled
check "busy: an unreadable unit state counts as busy" 75 "$RUN_RC"
( exec 9> "$RTWORK/restore-test.lock"; flock 9; sleep 4 ) & RT_HOLD=$!
sleep 1
run_sched -- --scheduled
check "busy: a concurrent restore test exits 75" 75 "$RUN_RC"
wait "$RT_HOLD" || true

# Option handling.
run_sched -- --scheduled --keep
check "scheduled run refuses --keep" 2 "$RUN_RC"
run_sched -- --test --keep
check "manual --test --keep keeps the scratch copy" 0 "$RUN_RC"
assert "manual --keep: scratch copy kept for inspection" rt_scratch
assert "manual --keep: no persona data in it" bash -c "! find '$VS_DIR' -path '*/files/personas' | grep -q ."
run_sched -- --clean-scratch
check "--clean-scratch removes a kept copy" 0 "$RUN_RC"
assert "--clean-scratch: nothing left" test ! -e "$VS_DIR"

# Interruption: TERM while the restore runs removes the scratch copy and records a failure.
rm -f "$RTWORK/restore-test-result"
: > "$RTCALLS"
setsid env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" \
    HAVEN_LOG_DIR="$RTROOT/log" HAVEN_WORK_DIR="$RTWORK" BACKUP_CONF_DIR="$RTROOT/empty-conf" \
    CREDENTIALS_DIRECTORY="$RTCREDS" SNAPSHOT_SRC="$RT_SNAP_SRC" RESTIC_CALLS="$RTCALLS" RESTORE_SLEEP=30 \
    DF_AVAIL=50000000000 PATH="$STUB:$PATH" "${VS_ENV[@]}" \
  bash "$APP2/backup/restore.sh" --scheduled > "$RTROOT/out" 2>&1 &
RT_PID=$!
for _ in $(seq 1 50); do rt_scratch && break; sleep 0.2; done
assert "kill: the scratch copy existed while running" rt_scratch
kill -TERM -- "-$RT_PID" 2>/dev/null || true
wait "$RT_PID" 2>/dev/null || true
assert "kill: scratch copy removed after TERM" test ! -e "$VS_DIR"
rt_result_has 'status=failed'; verdict "kill: result records a failure"
rt_result_has 'scratch_removed=yes scratch_encrypted=yes scratch_erased=yes$'; verdict "kill: result says the scratch was removed"

# --clean-scratch: plaintext copies of earlier versions go, even read-only ones;
# a symlink is never followed and nothing outside the work directory is touched.
mkdir -p "$RTWORK/.restore-test-LEFTOVER1/ro/deeper" "$RTROOT/outside"
printf 'keep\n' > "$RTROOT/outside/sentinel"
ln -s "$RTROOT/outside" "$RTWORK/.restore-test-LEFTOVER1/escape"
chmod 500 "$RTWORK/.restore-test-LEFTOVER1/ro"
ln -s "$RTROOT/outside" "$RTWORK/.restore-test-LINKED"
run_sched -- --clean-scratch
assert "clean-scratch: a leftover real directory is removed" test ! -e "$RTWORK/.restore-test-LEFTOVER1"
assert "clean-scratch: a symlink is not followed" test -f "$RTROOT/outside/sentinel"
assert "clean-scratch: a symlinked scratch name is reported, not removed" test -L "$RTWORK/.restore-test-LINKED"
check "clean-scratch: a leftover it could not remove exits 1" 1 "$RUN_RC"
rm -f "$RTWORK/.restore-test-LINKED"
run_sched -- --clean-scratch
check "clean-scratch: nothing to do exits 0" 0 "$RUN_RC"

# ---------------------------------------------------------------------------
# Encrypted validation scratch (#667).
# ---------------------------------------------------------------------------
# Nothing a validation run writes lands outside the scratch directory, except
# the result file, the lock and the log; both persistent caches stay as before.
VSC="$TMPROOT/vsc"; mkdir -p "$VSC/cache" "$VSC/cache-root" "$VSC/home/.cache/restic" "$VSC/tmp"
printf 'kept\n' > "$VSC/cache/sentinel"; printf 'kept\n' > "$VSC/cache-root/sentinel"
RTENV="$RTROOT/restic.env"
tree_state() {
  find "$RTWORK" "$RTROOT/log" "$VSC" "$APP2" "$DATA2" "$TMPROOT/vs" -mindepth 1 \
    ! -name restore-test-result ! -name restore-test.lock ! -path "$RTROOT/log/*" \
    -printf '%p %s %T@\n' | grep -v "^$RTWORK \|^$TMPROOT/vs " | sort
}
VS_HELPER="$APP2/backup/backup-staging.sh"
helper() {  # helper <env K=V...> -- <verb> [kind]
  local -a envs=()
  while [[ $# -gt 0 && "$1" != -- ]]; do envs+=("$1"); shift; done
  shift
  RUN_RC=0
  env HOME="$HOME2" HAVEN_APP_DIR="$APP2" HAVEN_WORK_DIR="$RTWORK" PATH="$STUB:$PATH" \
      "${VS_ENV[@]}" "${envs[@]}" bash "$VS_HELPER" "$@" > "$RTROOT/helper.out" 2>&1 || RUN_RC=$?
}
BEFORE="$(tree_state)"
rm -f "$RTENV"
run_sched RESTIC_ENV="$RTENV" RESTIC_CACHE_DIR="$VSC/cache" TMPDIR="$VSC/tmp" -- --scheduled
check "#667 scheduled by hand: success" 0 "$RUN_RC"
assert "#667 nothing is created or changed outside the scratch directory" test "$BEFORE" = "$(tree_state)"
assert "#667 every restic call used the scratch cache and temporary directory" \
  bash -c "[[ -s '$RTENV' ]] && ! grep -Fv ' cache=$VS_DIR/cache tmp=$VS_DIR/tmp sqlite=$VS_DIR/tmp' '$RTENV'"
assert "#667 the scratch directory is gone afterwards" test ! -e "$VS_DIR"

# No encryption: a restore test writes no restored file and says why.
: > "$VS_STUB/no-encrypt"
BEFORE="$(tree_state)"
run_sched RESTIC_CACHE_DIR="$VSC/cache" -- --scheduled
check "#667 no encryption: the restore test fails" 1 "$RUN_RC"
rt_result_has 'status=failed reason=scratch_not_encrypted$'; verdict "#667 no encryption: fixed reason"
rt_result_has 'scratch_encrypted=no scratch_erased=no$'; verdict "#667 no encryption: recorded as neither encrypted nor erased"
assert "#667 no encryption: no restic command ran" test ! -s "$RTCALLS"
assert "#667 no encryption: nothing written" test "$BEFORE" = "$(tree_state)"

# The integrity check still runs, without any cache.
run_check() {  # run_check <env K=V...>
  RUN_RC=0; : > "$RTCALLS"
  env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" \
      HAVEN_LOG_DIR="$RTROOT/log" HAVEN_WORK_DIR="$RTWORK" CREDENTIALS_DIRECTORY="$RTCREDS" \
      RESTIC_CALLS="$RTCALLS" RESTIC_ENV="$RTENV" RESTIC_CACHE_DIR="$VSC/cache" PATH="$STUB:$PATH" \
      "${VS_ENV[@]}" "$@" bash "$APP2/backup/backup.sh" --check > "$RTROOT/out" 2>&1 || RUN_RC=$?
}
mkdir -p "$RTWORK/.backup-staging"; printf 'staged\n' > "$RTWORK/.backup-staging/keep"
BEFORE="$(tree_state)"
run_check
check "#667 no encryption: the integrity check completes" 0 "$RUN_RC"
assert "#667 no encryption: the check ran with --no-cache" grep -Fxq -- '--no-cache check --read-data-subset=5%' "$RTCALLS"
assert "#667 no encryption: the check wrote nothing" test "$BEFORE" = "$(tree_state)"
run_check RESTIC_CHECK_RC=1
check "#667 no encryption: a damaged repository still fails" 1 "$RUN_RC"
rm -f "$VS_STUB/no-encrypt"

rm -f "$RTENV"; BEFORE="$(tree_state)"
run_check
check "#667 check by hand: success" 0 "$RUN_RC"
assert "#667 check by hand: cache and temporary files in the scratch directory" \
  grep -Fq "check cache=$VS_DIR/cache tmp=$VS_DIR/tmp" "$RTENV"
assert "#667 check by hand: both facts are reported" \
  grep -Fq 'scratch_encrypted=yes scratch_erased=yes' "$RTROOT/out"
assert "#667 check by hand: nothing left outside, caches unchanged" test "$BEFORE" = "$(tree_state)"
assert "#667 check: a nightly staging directory is not touched" test -f "$RTWORK/.backup-staging/keep"
: > "$VS_STUB/fail-destroy"
run_check
check "#667 check: a failed clean-up fails the run" 1 "$RUN_RC"
assert "#667 check: a failed clean-up never reads as erased" \
  bash -c "grep -q 'scratch_erased=no' '$RTROOT/out' && ! grep -q 'scratch_erased=yes' '$RTROOT/out'"
rm -rf "${VS_DIR:?}" "${VS_CONTROL:?}"
run_sched -- --scheduled
assert "#667 restore test: a failed clean-up fails the run" test "$RUN_RC" -ne 0
rt_result_has 'scratch_removed=no scratch_encrypted=yes scratch_erased=no$'; verdict "#667 restore test: a failed clean-up is recorded as not erased"
rm -f "$VS_STUB/fail-destroy"
rm -rf "${RTWORK:?}/.backup-staging"

# Hard kill: the leftover stays under its key until the next run clears it.
: > "$RTCALLS"
setsid env -u BACKUP_LOG HOME="$HOME2" HAVEN_APP_DIR="$APP2" HAVEN_DATA_DIR="$DATA2" \
    HAVEN_LOG_DIR="$RTROOT/log" HAVEN_WORK_DIR="$RTWORK" CREDENTIALS_DIRECTORY="$RTCREDS" \
    SNAPSHOT_SRC="$RT_SNAP_SRC" RESTORE_SLEEP=30 DF_AVAIL=50000000000 PATH="$STUB:$PATH" "${VS_ENV[@]}" \
  bash "$APP2/backup/restore.sh" --test > "$RTROOT/held.out" 2>&1 &
HELD=$!
for _ in $(seq 1 50); do rt_scratch && break; sleep 0.2; done
assert "#667 the scratch copy is readable during the run" rt_scratch
# While it runs: every other validation run is refused and leaves it alone.
run_sched -- --test
check "#667 overlap: a second restore test is busy" 75 "$RUN_RC"
run_sched -- --clean-scratch
assert "#667 overlap: --clean-scratch leaves a running copy" rt_scratch
check "#667 overlap: and reports it" 1 "$RUN_RC"
run_check
check "#667 overlap: the integrity check still runs" 0 "$RUN_RC"
assert "#667 overlap: without any cache" grep -Fxq -- '--no-cache check --read-data-subset=5%' "$RTCALLS"
helper INVOCATION_ID=aa1 -- prepare-scratch check
check "#667 overlap: a unit's prepare does not fail the unit" 0 "$RUN_RC"
helper INVOCATION_ID=aa1 -- destroy-scratch check
assert "#667 overlap: neither unit step touches the running copy" rt_scratch
kill -KILL -- "-$HELD" 2>/dev/null || true
wait "$HELD" 2>/dev/null || true
assert "#667 hard kill: the leftover is still there" rt_scratch
run_sched -- --scheduled
check "#667 hard kill: the next run clears it and succeeds" 0 "$RUN_RC"
assert "#667 hard kill: nothing left" test ! -e "$VS_DIR"

# A unit: root prepares, the routine runs, root destroys, the routine records.
unit_run() {  # unit_run <invocation> <env K=V...>
  local id="$1"; shift
  helper INVOCATION_ID="$id" "$@" -- prepare-scratch restore-test
  run_sched HAVEN_VALIDATION_RUN=restore-test INVOCATION_ID="$id" "$@" -- --scheduled
  UNIT_RC="$RUN_RC"
  UNIT_RESULT="$(cat "$RTWORK/restore-test-result" 2>/dev/null)"
  helper INVOCATION_ID="$id" "$@" -- destroy-scratch restore-test
  DESTROY_RC="$RUN_RC"
  cp "$RTROOT/helper.out" "$RTROOT/destroy.out"
  run_sched HAVEN_VALIDATION_RUN=restore-test INVOCATION_ID="$id" -- --record-scratch
}
unit_run bb1
check "#667 unit: the restore test succeeds" 0 "$UNIT_RC"
assert "#667 unit: not reported erased before root destroyed the key" \
  grep -q 'scratch_encrypted=yes scratch_erased=no$' <<< "$UNIT_RESULT"
rt_result_has 'scratch_encrypted=yes scratch_erased=yes$'; verdict "#667 unit: reported erased afterwards"
assert "#667 unit: the journal gets both facts" grep -Fq 'scratch_encrypted=yes scratch_erased=yes' "$RTROOT/destroy.out"
rm -rf "${VS_DIR:?}" "${VS_CONTROL:?}"
: > "$VS_STUB/fail-destroy"
unit_run bb2
check "#667 unit: a failed destroy fails the unit step" 1 "$DESTROY_RC"
rt_result_has 'scratch_erased=no$'; verdict "#667 unit: a failed destroy never reads as erased"
rm -f "$VS_STUB/fail-destroy"
run_sched HAVEN_VALIDATION_RUN=restore-test INVOCATION_ID=bb3 -- --scheduled
check "#667 unit: without a prepared directory the test fails" 1 "$RUN_RC"
rt_result_has 'reason=scratch_not_encrypted$'; verdict "#667 unit: an earlier run's directory is not used"
helper -- destroy-scratch manual
helper -- prepare-scratch "$VSC"
check "#667 the helper takes no path" 2 "$RUN_RC"

# --clean-scratch: earlier versions' leftovers in both caches; never through a
# symlink; refused while a backup unit is active.
mkdir -p "$VSC/cache/restic-check-cache-1" "$VSC/cache-root/restic-check-cache-2" "$VSC/outside"
printf 'kept\n' > "$VSC/outside/sentinel"
ln -s "$VSC/outside" "$VSC/cache/restic-check-cache-link"
mkdir -p "$RTWORK/.restore-test-OLD"
run_sched FAKE_UNIT_STATE=active RESTIC_CACHE_DIR="$VSC/cache" -- --clean-scratch
check "#667 clean-scratch: refused while a backup unit is active" 1 "$RUN_RC"
assert "#667 clean-scratch: a refusal removes nothing" test -d "$VSC/cache/restic-check-cache-1" -a -d "$RTWORK/.restore-test-OLD"
run_sched RESTIC_CACHE_DIR="$VSC/cache" -- --clean-scratch
check "#667 clean-scratch: success" 0 "$RUN_RC"
assert "#667 clean-scratch: check caches and old copies are gone" \
  test ! -e "$VSC/cache/restic-check-cache-1" -a ! -e "$VSC/cache-root/restic-check-cache-2" -a ! -e "$RTWORK/.restore-test-OLD"
assert "#667 clean-scratch: symlinks are not followed, the cache stays" \
  test -f "$VSC/outside/sentinel" -a -f "$VSC/cache/sentinel"

# ---------------------------------------------------------------------------
# Cases l1-l6: the Kanidm login database (#682).
# ---------------------------------------------------------------------------
LOGIN_WORK="$TMPROOT/login-work"
LOGIN_DATA="$TMPROOT/login-data"
LOGIN_STATE="$TMPROOT/login-state"
LOGIN_DIR="$LOGIN_DATA/kanidm/data/backup"
LOGIN_STAGE="$LOGIN_WORK/.backup-staging"
mkdir -p "$LOGIN_WORK" "$LOGIN_DIR" "$LOGIN_STATE" "$LOGIN_DATA/webui_data" "$LOGIN_DATA/hermes_data"
"$REAL_SQLITE3" "$LOGIN_DATA/webui_data/webui.db" 'CREATE TABLE base(k);'
printf 'live\n' > "$LOGIN_DATA/kanidm/data/kanidm.db"
printf 'old\n' > "$LOGIN_DIR/backup-2026-01-01T00:00:00.1Z.json.gz"
printf 'new\n' > "$LOGIN_DIR/backup-2026-01-02T00:00:00Z.json.gz"
printf 'pre\n' > "$LOGIN_DIR/pre-upgrade-1.12.4-20260101T000000Z.json.gz"
touch -d '2 days ago' "$LOGIN_DIR/backup-2026-01-01T00:00:00.1Z.json.gz"
login_backup() {
  run_backup_env HAVEN_DATA_DIR="$LOGIN_DATA" HAVEN_WORK_DIR="$LOGIN_WORK" BACKUP_CONF_DIR="$TMPROOT/login-noconf" \
    HAVEN_KANIDM_TEST=1 HAVEN_KANIDM_STATE="$LOGIN_STATE" BACKUP_NO_PAUSE=1 -- --non-interactive --stage-only
}
login_backup
check "case l1: Kanidm never on: a complete run" 0 "$RUN_RC"
assert "case l1: nothing of the login database is staged" test ! -e "$LOGIN_STAGE/files/kanidm"
printf 'haven.test\n' > "$LOGIN_STATE/domain"
: > "$LOGIN_STATE/enabled"
login_backup
check "case l2: a complete run" 0 "$RUN_RC"
assert "case l2: the newest scheduled and the pre-upgrade backup, and no other file" test \
  "$(find "$LOGIN_STAGE/files/kanidm" -type f -printf '%f %m\n' | sort | tr '\n' ' ')" = \
  "backup-2026-01-02T00:00:00Z.json.gz 600 pre-upgrade-1.12.4-20260101T000000Z.json.gz 600 "
assert "case l2: the live database is staged nowhere" test -z \
  "$(find "$LOGIN_STAGE" -name 'kanidm.db*' -print -quit)"
# Kanidm can write under data/: a link there must not bring other files in.
mkdir -p "$TMPROOT/login-elsewhere"
printf 'elsewhere-marker\n' > "$TMPROOT/login-elsewhere/backup-2026-01-03T00:00:00Z.json.gz"
ln -s "$TMPROOT/login-elsewhere/backup-2026-01-03T00:00:00Z.json.gz" "$LOGIN_DIR/backup-2026-01-03T00:00:00Z.json.gz"
login_backup
check "case l6: a linked file is passed over" 0 "$RUN_RC"
assert "case l6: nothing from behind it is staged" test -z "$(grep -rlF elsewhere-marker "$LOGIN_STAGE/files" 2>/dev/null)"
mv "$LOGIN_DIR" "$LOGIN_DIR.real"
ln -s "$TMPROOT/login-elsewhere" "$LOGIN_DIR"
login_backup
check "case l6: a linked backup directory is refused" 3 "$RUN_RC"
assert "case l6: and nothing from behind it is staged" test -z "$(grep -rlF elsewhere-marker "$LOGIN_STAGE/files" 2>/dev/null)"
rm "$LOGIN_DIR"
mv "$LOGIN_DIR.real" "$LOGIN_DIR"
rm "$LOGIN_DIR"/backup-*
login_backup
check "case l3: on without a backup is incomplete" 3 "$RUN_RC"
log_has 'login_backup_missing'; verdict "case l3: says why"
rm "$LOGIN_STATE/enabled"
login_backup
check "case l4: turned off without a backup is complete" 0 "$RUN_RC"

mkdir -p "$PERSONA_SNAP/files/kanidm"
rm -rf "$PERSONA_SNAP/files/personas"
printf 'login-marker\n' > "$PERSONA_SNAP/files/kanidm/backup-x.json.gz"
persona_restore
assert "case l5: a full restore excludes the login database" grep -Fxq -- '/**/files/kanidm' "$TMPROOT/persona-restore.args"
assert "case l5: none of it reaches an application directory" test -z \
  "$(grep -rlF login-marker "$DATA2" 2>/dev/null)"
persona_restore RESTORE_IGNORE_EXCLUDE=1
check "case l5: a download that arrives anyway stops the restore" 1 "$persona_restore_rc"
assert "case l5: and is removed" test -z "$(grep -rlF login-marker "$WORK2/.restore-work" 2>/dev/null)"

# ---------------------------------------------------------------------------
if [[ "$FAILURES" -ne 0 ]]; then
  echo "FAILURES: $FAILURES" >&2
  exit 1
fi
echo "All backup fixture cases passed."
exit 0
