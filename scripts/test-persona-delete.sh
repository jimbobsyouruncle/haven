#!/usr/bin/env bash
# Offline fixture for persona-delete.sh (#410). Run as root in a disposable
# environment (CI uses sudo; locally: unshare -rm bash -c 'mount -t tmpfs tmpfs /tmp && bash THIS').
# Docker, fstrim, the archive script and the key tool are stubs on a scratch
# tree; the real delete script, shred and rm run on fixtures only. It never
# touches real host data. A private mount namespace gives the script its own /run.
set -euo pipefail
umask 077
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
(( EUID == 0 )) || { echo 'This fixture needs root for directory ownership.' >&2; exit 1; }
if [[ "${HAVEN_DELETE_TEST_NS:-}" != 1 ]]; then
  # shellcheck disable=SC2016 # Expanded by the child shell.
  exec unshare --mount env HAVEN_DELETE_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && exec bash "$0"' "${BASH_SOURCE[0]}"
fi

scratch="$(mktemp -d /tmp/haven-delete-test.XXXXXXXX)"
data="$scratch/data"
finish() {
  if mountpoint -q -- "$data/persona-archive/gamma-20261219T120000Z/gamma_data"; then
    umount -- "$data/persona-archive/gamma-20261219T120000Z/gamma_data"
  fi
  rm -rf -- "$scratch"
}
trap finish EXIT
tree="$scratch/tree"
mkdir -p "$tree/scripts" "$scratch/bin" "$scratch/docker-root/containers" "$data"
chmod 0755 "$data" "$scratch/docker-root"
cp -R "$scripts/lib" "$tree/scripts/lib"
cp "$scripts/persona-delete.sh" "$tree/scripts/"
log="$scratch/calls.log"
: > "$log"
export CONTROL="$scratch" HAVEN_ENV_FILE="$scratch/layout.env"

# Matrix accounts (#631): the real tool; the server is Matrix off, so nothing is reached.
cp "$scripts/"{matrix-admin.py,haven-secrets.py} "$tree/scripts/"
cp "$scripts/matrix-cleanup.py" "$tree/scripts/matrix-cleanup-real.py"
# $CONTROL/stop-VERB stops the persona script once, at that Matrix step.
cat > "$tree/scripts/matrix-cleanup.py" <<'EOF_MATRIX'
import os, runpy, sys
here = os.path.dirname(os.path.abspath(__file__))
stop = os.path.join(os.path.dirname(os.path.dirname(here)), "stop-" + sys.argv[1])
if os.path.exists(stop):
    os.remove(stop)
    sys.exit(1)
runpy.run_path(os.path.join(here, "matrix-cleanup-real.py"), run_name="__main__")
EOF_MATRIX
export HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$scratch/matrix"
mkdir -m 0700 "$HAVEN_MATRIX_STATE"
cat > "$tree/scripts/matrix-server.sh" <<'EOF_MATRIX'
printf 'matrix %s\n' "$1" >> "$CONTROL/calls.log"
printf 'enabled=no\nname=example.test\n'
EOF_MATRIX
accounts() { # NAME=PERSONA...: the account record
  local pair rows=''
  for pair in "$@"; do rows+="${rows:+,}\"${pair%%=*}\":{\"persona\":\"${pair#*=}\",\"profile\":\"default\"}"; done
  printf '{"version":1,"accounts":{%s}}\n' "$rows" > "$HAVEN_MATRIX_STATE/profiles.json"
}
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
archives="$data/persona-archive"
mkdir -m 0700 "$archives"

# --- stubs ------------------------------------------------------------------
cat > "$scratch/bin/docker" <<'EOF2'
#!/usr/bin/env bash
if [[ " $* " == *" info "* ]]; then echo "${FAKE_DOCKER_ROOT:-$CONTROL/docker-root}"; exit 0; fi
if [[ " $* " == *" ps "* ]]; then cat -- "$CONTROL/containers" 2>/dev/null; exit 0; fi
exit 1
EOF2
cat > "$scratch/bin/fstrim" <<'EOF2'
#!/usr/bin/env bash
printf 'fstrim %s\n' "$*" >> "$CONTROL/calls.log"
[[ ! -e "$CONTROL/fstrim-fails" ]]
EOF2
# shred stub: proves the contents are overwritten with zeros (same length)
# before the real shred unlinks them, and records the exact argument vector.
cat > "$scratch/bin/shred" <<'EOF2'
#!/usr/bin/env bash
set -eu
printf 'shred %s\n' "$*" >> "$CONTROL/calls.log"
[[ "$1 $2 $3 $4 $5 $6" == '-n 1 -z -u -- ' || "$1 $2 $3 $4 $5" == '-n 1 -z -u --' ]]
shift 5
for file in "$@"; do
  [[ -f "$file" && ! -L "$file" ]]
  size="$(stat -c %s -- "$file")"
  /usr/bin/shred -n 1 -z -- "$file"
  (( $(stat -c %s -- "$file") >= size )) # shred rounds up to a whole block
  if (( size > 0 )) && [[ -n "$(tr -d '\0' < "$file" | head -c 1)" ]]; then
    printf 'NOT OVERWRITTEN %s\n' "$file" >> "$CONTROL/calls.log"
  fi
  printf 'overwritten %s\n' "${file##*/}" >> "$CONTROL/calls.log"
  /usr/bin/shred -n 1 -z -u -- "$file"
done
EOF2
cat > "$tree/scripts/persona-keys.py" <<'EOF2'
import os, shutil, sys
control = os.environ.get("CONTROL", os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
with open(os.path.join(control, "calls.log"), "a") as log:
    log.write("keys " + " ".join(sys.argv[1:]) + "\n")
mode = open(os.path.join(control, "keys-mode")).read().strip()
if sys.argv[1] != "erase-archive" or len(sys.argv) != 4:
    sys.exit(9)
if mode == "encrypted":
    shutil.rmtree(sys.argv[3], ignore_errors=True)
    print(f"persona={sys.argv[2]} erased trimmed=yes")
elif mode == "unencrypted":
    print(f"persona={sys.argv[2]} unencrypted")
    sys.exit(4)
else:
    sys.exit(1)
EOF2
# The archive stub removes the persona's containers, and their log directories
# unless keep-log or keep-container say a real Docker would have left them.
# The archive stub makes the archive a real one would: a data tree, a
# declaration copy and an ARCHIVE summary, then reports it like the script.
cat > "$tree/scripts/persona-archive.sh" <<'EOF2'
#!/usr/bin/env bash
set -eu
printf 'archive %s\n' "$*" >> "$CONTROL/calls.log"
[[ ! -e "$CONTROL/archive-fails" ]] || { echo 'persona-archive: Persona is enabled.' >&2; exit 1; }
[[ -z "${ARCHIVE_LINE_OVERRIDE:-}" ]] || { printf '%s\n' "$ARCHIVE_LINE_OVERRIDE"; exit 0; }
target="$HAVEN_DATA_DIR/persona-archive/$1-20261219T130000Z"
mkdir -m 0700 "$target" "$target/${1}_data" "$target/${1}_data/projects"
printf 'secret contents of %s\n' "$1" > "$target/${1}_data/projects/notes.md"
printf 'PERSONA_ID=%s\nPERSONA_APPS=\n' "$1" > "$target/$1.env"
printf 'persona=%s\n' "$1" > "$target/ARCHIVE"
while read -r id; do
  [[ -n "$id" && ! -e "$CONTROL/keep-container" ]] || continue
  : > "$CONTROL/containers"
  [[ -e "$CONTROL/keep-log" ]] || rm -rf -- "$CONTROL/docker-root/containers/$id"
done < "$CONTROL/containers"
printf 'persona %s: archived in %s\n' "$1" "$target"
EOF2
chmod +x "$scratch/bin/"* "$tree/scripts/persona-archive.sh"
export PATH="$scratch/bin:$PATH"
export HAVEN_DATA_DIR_UNUSED=1

keys_mode() { printf '%s\n' "$1" > "$scratch/keys-mode"; }
del() { "$tree/scripts/persona-delete.sh" "$@"; }
reject() {
  local expected="$1"
  shift
  if del "$@" > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2
    exit 1
  fi
  grep -qF -- "$expected" "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
}
make_archive() { # NAME: a tree with nested directories and several files
  local name="$1" persona="${1%-*}"
  mkdir -m 0700 "$archives/$name" "$archives/$name/${persona}_data" "$archives/$name/${persona}_data/projects"
  printf 'secret contents\n' > "$archives/$name/${persona}_data/projects/notes.md"
  printf 'more secret\n' > "$archives/$name/${persona}_data/projects/.hidden file"
  printf 'PERSONA_ID=%s\nPERSONA_APPS=\n' "$persona" > "$archives/$name/$persona.env"
  printf 'persona=%s\n' "$persona" > "$archives/$name/ARCHIVE"
}
snapshot() { (cd -- "$archives" && find . -printf '%p %i %m %s\n' | sort | sha256sum); }
keys_mode unencrypted

# --- refusals, each before any change ----------------------------------------
make_archive alpha-20261219T120000Z
make_archive beta-20261219T120000Z
before="$(snapshot)"
# shellcheck disable=SC2016 # Literal hostile names.
for bad in ../alpha-20261219T120000Z alpha-20261219T120000Z/x 'alpha-20261219T120000Z ' Alpha-20261219T120000Z \
           alpha-2026 alpha '' -alpha-20261219T120000Z canvas-20261219T120000Z hermes-20261219T120000Z \
           webui-20261219T120000Z 'alpha-20261219T120000Z;id' '$(id)-20261219T120000Z' ./alpha-20261219T120000Z \
           /alpha-20261219T120000Z; do
  reject 'persona-delete:' --archive "$bad"
done
for bad in ../alpha 'alpha beta' Alpha '' canvas hermes webui backup -alpha 'a;b' alpha-20261219T120000Z; do
  reject 'persona-delete:' --persona "$bad"
done
reject 'Usage' ; reject 'Usage' --archive; reject 'Usage' --bogus alpha
reject 'Usage' --archive alpha-20261219T120000Z --force
reject 'Usage' --archive alpha-20261219T120000Z --secure extra
# There is no plain mode and no flag (#505): --secure is refused like any other extra argument.
reject 'Usage' --archive alpha-20261219T120000Z --secure
reject 'Usage' --persona delta --secure
reject 'Usage' --archive alpha-20261219T120000Z --plain
reject 'No such archive' --archive nobody-20261219T120000Z
# An unfinished archive.
: > "$archives/alpha-20261219T120000Z/.archiving"
reject 'still being written' --archive alpha-20261219T120000Z
rm "$archives/alpha-20261219T120000Z/.archiving"
mkdir -m 0700 "$scratch/outside"; printf 'outside secret\n' > "$scratch/outside/file"
# The target itself a symlink to a real archive elsewhere.
mv "$archives/beta-20261219T120000Z" "$scratch/beta-real"
ln -s "$scratch/beta-real" "$archives/beta-20261219T120000Z"
reject 'No such archive' --archive beta-20261219T120000Z
rm "$archives/beta-20261219T120000Z"; mv "$scratch/beta-real" "$archives/beta-20261219T120000Z"
# A device file, a hard link to a file outside (also with a second name
# inside, so the in-archive count is 2 of 3), a wrong mode.
mknod -m 0600 "$archives/alpha-20261219T120000Z/alpha_data/null" c 1 3
reject 'device file' --archive alpha-20261219T120000Z
rm "$archives/alpha-20261219T120000Z/alpha_data/null"
ln "$scratch/outside/file" "$archives/alpha-20261219T120000Z/alpha_data/linked"
reject 'hard-linked from outside' --archive alpha-20261219T120000Z
ln "$scratch/outside/file" "$archives/alpha-20261219T120000Z/alpha_data/projects/linked2"
reject 'hard-linked from outside' --archive alpha-20261219T120000Z
rm "$archives/alpha-20261219T120000Z/alpha_data/linked" "$archives/alpha-20261219T120000Z/alpha_data/projects/linked2"
chmod 0755 "$archives/alpha-20261219T120000Z"
reject 'No such archive' --archive alpha-20261219T120000Z
chmod 0700 "$archives/alpha-20261219T120000Z"
# A mount point inside the tree.
make_archive gamma-20261219T120000Z
mount -t tmpfs -o mode=0700 tmpfs "$archives/gamma-20261219T120000Z/gamma_data"
reject 'mount point' --archive gamma-20261219T120000Z
umount "$archives/gamma-20261219T120000Z/gamma_data"
rm -r "$archives/gamma-20261219T120000Z"
# The key tool fails: nothing is deleted. The archive step fails: nothing is deleted.
keys_mode broken
reject 'Crypto-erase failed' --archive alpha-20261219T120000Z
keys_mode unencrypted
touch "$scratch/archive-fails"
reject 'Nothing was deleted' --persona delta
rm "$scratch/archive-fails"
# The archive step does not report an archive it made (an older one, or garbage).
ARCHIVE_LINE_OVERRIDE='persona delta: already archived in delta-20261219T120000Z' reject 'not archived by this run' --persona delta
ARCHIVE_LINE_OVERRIDE='persona delta: archived in /tmp/elsewhere/delta-20261219T120000Z' reject 'not archived by this run' --persona delta
ARCHIVE_LINE_OVERRIDE='persona delta: archived in '"$archives"'/alpha-20261219T120000Z' reject 'does not match the persona' --persona delta
[[ "$(snapshot)" == "$before" ]] || { echo 'A refusal changed state.' >&2; exit 1; }
[[ -d "$scratch/outside" && -f "$scratch/outside/file" ]]
! grep -qE '^(shred|fstrim) ' "$log" || { echo 'A refusal ran shred or fstrim.' >&2; exit 1; }
printf 'Delete refusals passed.\n'

# --- delete of an unencrypted archive: always overwritten, then trimmed -------
: > "$log"
del --archive alpha-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/alpha-20261219T120000Z" && -d "$archives/beta-20261219T120000Z" ]]
grep -qx 'persona-delete: deleted archive=alpha-20261219T120000Z mode=secure erase=shred' "$scratch/output"
grep -qx 'keys erase-archive alpha-20261219T120000Z '"$archives/alpha-20261219T120000Z/alpha_data" "$log"
for file in notes.md '.hidden file' alpha.env ARCHIVE; do grep -qx "overwritten $file" "$log"; done
if grep -q 'NOT OVERWRITTEN' "$log"; then exit 1; fi
[[ "$(grep -nE '^(shred|fstrim) ' "$log" | tail -n 1)" == *fstrim* ]] # fstrim after the last shred
[[ -f "$scratch/outside/file" ]]
printf 'Delete of an unencrypted archive (shred and fstrim) passed.\n'

# --- normal persona data: symlinks, a socket, a FIFO, in-archive hard links --
# They are unlinked, never followed; nothing outside the archive changes.
links() { # NAME: add what venvs, node_modules and apps leave behind
  local d="$archives/$1/${1%-*}_data"
  ln -s "$scratch/outside" "$d/projects/dir-link"
  ln -s "$scratch/outside/file" "$d/projects/file-link"
  ln -s python3 "$d/projects/python"
  ln -s /nonexistent/target "$d/dangling"
  mkfifo "$d/fifo"
  python3 -Ic 'import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$d/app.sock"
  ln "$d/projects/notes.md" "$d/notes-hardlink.md"
}
outside_before="$(cd -- "$scratch/outside" && find . -printf '%p %i %n %s\n' | sort; sha256sum file)"
make_archive kappa-20261219T120000Z; links kappa-20261219T120000Z
: > "$log"
del --archive kappa-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/kappa-20261219T120000Z" ]]
grep -qx 'persona-delete: deleted archive=kappa-20261219T120000Z mode=secure erase=shred' "$scratch/output"
make_archive lambda-20261219T120000Z; links lambda-20261219T120000Z
: > "$log"
del --archive lambda-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/lambda-20261219T120000Z" ]]
grep -qx 'persona-delete: deleted archive=lambda-20261219T120000Z mode=secure erase=shred' "$scratch/output"
if grep -qE 'NOT OVERWRITTEN|overwritten (file|dir-link|file-link|python|dangling|fifo|app.sock)$' "$log"; then exit 1; fi
[[ "$(cd -- "$scratch/outside" && find . -printf '%p %i %n %s\n' | sort; sha256sum file)" == "$outside_before" ]] ||
  { echo 'A delete changed a file outside the archive.' >&2; exit 1; }
printf 'Delete of an archive with symlinks, a socket, a FIFO and hard links passed.\n'

# --- the shred-then-fstrim path again, on a second archive --------------------
: > "$log"
del --archive beta-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/beta-20261219T120000Z" ]]
grep -qx 'persona-delete: deleted archive=beta-20261219T120000Z mode=secure erase=shred' "$scratch/output"
if grep -q 'NOT OVERWRITTEN' "$log"; then exit 1; fi
for file in notes.md '.hidden file' beta.env ARCHIVE; do grep -qx "overwritten $file" "$log"; done
grep -qxE 'fstrim .+' "$log"
# fstrim runs after the last shred.
[[ "$(grep -nE '^(shred|fstrim) ' "$log" | tail -n 1)" == *fstrim* ]]
printf 'Shred and fstrim path passed.\n'

# fstrim failing is reported as a failure, the data is already gone.
make_archive beta-20261219T120000Z
touch "$scratch/fstrim-fails"
reject 'fstrim failed' --archive beta-20261219T120000Z
[[ ! -e "$archives/beta-20261219T120000Z" ]]
rm "$scratch/fstrim-fails"

# --- encrypted archive: crypto-erase, then the rest ---------------------------
: > "$log"
keys_mode encrypted
make_archive eta-20261219T120000Z
del --archive eta-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/eta-20261219T120000Z" ]]
grep -qx 'persona-delete: deleted archive=eta-20261219T120000Z mode=secure erase=crypto' "$scratch/output"
grep -qx 'keys erase-archive eta-20261219T120000Z '"$archives/eta-20261219T120000Z/eta_data" "$log"
if grep -q 'notes.md' "$log"; then exit 1; fi # the key tool erased the ciphertext; nothing of it was shredded
printf 'Crypto-erase path passed.\n'

# --- --persona: archive first, then delete that archive; logs are checked -----
: > "$log"
keys_mode unencrypted
id64="$(printf 'ab%.0s' {1..32})"
arm() { printf '%s\n' "$id64" > "$scratch/containers"; mkdir -p "$scratch/docker-root/containers/$id64"; : > "$scratch/docker-root/containers/$id64/local-logs"; }
# A container that is still there afterwards, or a log directory that survives, is an error.
arm; touch "$scratch/keep-container"
reject 'a container of the persona remains' --persona delta
rm "$scratch/keep-container"; rm -rf "$scratch/docker-root/containers/$id64"
arm; touch "$scratch/keep-log"
reject 'a container log directory remains' --persona delta
rm "$scratch/keep-log"; rm -rf "$scratch/docker-root/containers/$id64"
# The clean case: containers and their log directories are gone.
arm
del --persona delta > "$scratch/output"
[[ ! -e "$archives/delta-20261219T130000Z" && ! -e "$scratch/docker-root/containers/$id64" ]]
[[ -z "$(cat "$scratch/containers")" ]]
grep -qx 'archive delta' "$log"
grep -qx 'persona-delete: deleted archive=delta-20261219T130000Z mode=secure erase=shred' "$scratch/output"
printf 'Persona delete and log checks passed.\n'

# --- userns-remap (#532): the log check must look in the remapped sub-root -----
arm; HAVEN_USERNS_BASE=165536 reject 'not the remapped sub-root' --persona delta
rm -rf "$scratch/docker-root/containers/$id64"
arm; HAVEN_USERNS_BASE=12 reject 'not a valid mapped-ID offset' --persona delta
rm -rf "$scratch/docker-root/containers/$id64"
mkdir -p "$scratch/165536.165536/containers"
arm; FAKE_DOCKER_ROOT="$scratch/165536.165536" HAVEN_USERNS_BASE=165536 del --persona delta > "$scratch/output"
grep -q 'deleted archive=delta' "$scratch/output"
rm -rf "$scratch/docker-root/containers/$id64"
printf 'Remapped sub-root checks passed.\n'

# --- no plain mode survives in the script -------------------------------------
! grep -nE 'mode=plain|secure=|--secure' "$scripts/persona-delete.sh" | grep -v '^[0-9]*:#' ||
  { echo 'persona-delete.sh still has a plain mode or a --secure flag.' >&2; exit 1; }

# --- Matrix accounts (#631) ---------------------------------------------------
! grep -q '^matrix ' "$log" || { echo 'A persona without an account ran a Matrix command.' >&2; exit 1; }
if grep -q 'server cleanup' "$scratch/output"; then echo 'A cleanup was reported with no account.' >&2; exit 1; fi
keys_mode unencrypted
make_archive mu-20261219T120000Z
# As persona-archive.sh leaves it: the accounts marked, what their files.txt held kept.
cat > "$HAVEN_MATRIX_STATE/profiles.json" <<'EOF2'
{"version":1,"accounts":{"helper":{"persona":"mu","profile":"default","archive":"mu-20261219T120000Z"},
"writer":{"persona":"mu","profile":"default"}}}
EOF2
mkdir -m 0700 "$HAVEN_MATRIX_STATE/held"
printf '%s\n' '{"version":1,"persona":"mu","profile":"default","room":null,"files":"unread","listed":[],"refused":2,"other_rooms":0,"error":null,"confirmed":true}' \
  > "$HAVEN_MATRIX_STATE/held/helper.json"
cp -- "$HAVEN_MATRIX_STATE/profiles.json" "$scratch/record.good"
# An unreadable record, or a failure to record the cleanup: nothing is deleted.
printf '{' > "$HAVEN_MATRIX_STATE/profiles.json"
reject 'Nothing was deleted' --archive mu-20261219T120000Z
cp -- "$scratch/record.good" "$HAVEN_MATRIX_STATE/profiles.json"
: > "$scratch/stop-delete"
reject 'Nothing was deleted' --archive mu-20261219T120000Z
[[ -f "$archives/mu-20261219T120000Z/mu_data/projects/notes.md" ]]
# Stopped after the accounts are queued: the rerun deletes and still reports them.
keys_mode broken
reject 'Crypto-erase failed' --archive mu-20261219T120000Z
[[ -f "$HAVEN_MATRIX_STATE/cleanup/helper.json" ]]
keys_mode unencrypted
del --archive mu-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/mu-20261219T120000Z" ]]
grep -qx 'server cleanup: pending (accounts=1 unread=1 refused_files=2 other_rooms=0)' "$scratch/output"
[[ -f "$HAVEN_MATRIX_STATE/cleanup/helper.json" && ! -e "$HAVEN_MATRIX_STATE/held/helper.json" &&
   ! -e "$HAVEN_MATRIX_STATE/cleanup/writer.json" ]]
# A server step that fails or is stopped: the delete is done, the cleanup pending.
make_archive nu-20261219T120000Z
printf '%s\n' '{"version":1,"accounts":{"second":{"persona":"nu","profile":"default","archive":"nu-20261219T120000Z"}}}' \
  > "$HAVEN_MATRIX_STATE/profiles.json"
: > "$scratch/stop-finish"
del --archive nu-20261219T120000Z > "$scratch/output"
[[ ! -e "$archives/nu-20261219T120000Z" && -f "$HAVEN_MATRIX_STATE/cleanup/second.json" ]]
grep -qx 'server cleanup: pending (accounts=1)' "$scratch/output"
rm -rf -- "$HAVEN_MATRIX_STATE/profiles.json"
printf 'Matrix accounts at delete passed.\n'

# --- the script holds no network, credential or backup access ------------------
! grep -nE '\b(restic|rclone|curl|wget|ssh)\b|R2_|AWS_' "$scripts/persona-delete.sh" | grep -v '^[0-9]*:#' ||
  { echo 'persona-delete.sh must not touch backups or the network.' >&2; exit 1; }
printf 'Persona delete fixtures passed.\n'
