#!/usr/bin/env bash
# Run as root in a disposable environment. Account mutations use only fixtures.
set -euo pipefail
umask 077

(( EUID == 0 )) || { echo 'This fixture needs root for directory ownership.' >&2; exit 1; }
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
scratch="$(mktemp -d /tmp/haven-provision-test.XXXXXXXX)"
trap 'rm -rf -- "$scratch"' EXIT
export FIXTURE="$scratch/nss"
export HAVEN_ENV_FILE="$scratch/layout.env"
# Encryption stays off here; test-persona-encryption.sh covers it on ext4.
# The path overrides are honoured only with the test-only flag.
export HAVEN_PERSONA_ENCRYPTION_TEST=1
export HAVEN_PERSONA_KEYS="$scratch/persona-keys" HAVEN_PERSONA_ENCRYPTION="$scratch/no-marker"
data="$scratch/data"
mkdir "$FIXTURE" "$data" "$scratch/bin"
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
: > "$FIXTURE/passwd"
: > "$FIXTURE/group"
: > "$FIXTURE/shadow"
printf 'occupied:x:999:998::/nonexistent:/usr/sbin/nologin\n' > "$FIXTURE/passwd"
printf 'occupied:x:998:\n' > "$FIXTURE/group"

cat > "$scratch/bin/getent" <<'STUB'
#!/usr/bin/env bash
set -eu
db="$1"
if (( $# == 1 )); then cat "$FIXTURE/$db"; exit; fi
awk -F: -v key="$2" -v db="$db" '
  $1 == key || (db != "shadow" && $3 == key) {print; found=1}
  END {if (!found) exit 2}
' "$FIXTURE/$db"
STUB

cat > "$scratch/bin/groupadd" <<'STUB'
#!/usr/bin/env bash
set -eu
[[ "$1 $2 $4" == '--system --gid --' ]]
printf '%s:x:%s:\n' "$5" "$3" >> "$FIXTURE/group"
STUB

cat > "$scratch/bin/useradd" <<'STUB'
#!/usr/bin/env bash
set -eu
[[ "$1 $2 $4 $6 $7 $8 $9 ${10} ${11} ${12}" == \
  '--system --uid --gid --no-user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --' ]]
printf '%s:x:%s:%s::%s:%s\n' "${13}" "$3" "$5" "$9" "${11}" >> "$FIXTURE/passwd"
printf '%s:!:::::::\n' "${13}" >> "$FIXTURE/shadow"
STUB

cat > "$scratch/bin/id" <<'STUB'
#!/usr/bin/env bash
set -eu
case "$1" in
  -u) field=3 ;;
  -g|-G) field=4 ;;
  *) exit 2 ;;
esac
getent passwd "$2" | cut -d: -f"$field"
STUB

chmod +x "$scratch/bin/"*
export PATH="$scratch/bin:$PATH"
provision() { "$scripts/provision-persona.sh" "$@"; }
reject() {
  local expected="$1"
  shift
  if provision "$@" > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2
    exit 1
  fi
  grep -F -- "$expected" "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
}

reject 'no identity reservation' canvas --check
[[ ! -e "$data/.persona-identities" && ! -e "$data/canvas_data" ]]
expected="persona=canvas uid=997 gid=997 data_dir=$data"
result="$(provision canvas)"
[[ "$result" == "$expected" ]]
[[ "$(stat -c '%u:%g:%a' "$data/.persona-identities")" == 0:0:600 ]]
grep -qx 'canvas:997:997' "$data/.persona-identities"
# shellcheck source=scripts/lib/canvas.sh
source "$scripts/lib/canvas.sh"
canvas_check_identity "$data/canvas_data" 997 997
printf 'keep this\n' > "$data/canvas_data/projects/existing"
before="$(stat -c '%i:%z' "$data/.persona-identities" "$data/canvas_data/"{,persona,projects})"
[[ "$(provision canvas)" == "$expected" && "$(provision canvas --check)" == "$expected" ]]
[[ "$(stat -c '%i:%z' "$data/.persona-identities" "$data/canvas_data/"{,persona,projects})" == "$before" ]]
[[ "$(cat "$data/canvas_data/projects/existing")" == 'keep this' ]]
[[ "$(wc -l < "$FIXTURE/passwd")" == 2 && "$(wc -l < "$FIXTURE/group")" == 2 ]]

ln -s -- "$data" "$scratch/link"
HAVEN_DATA_DIR="$scratch/link" reject 'symlink' canvas --check
ln -s -- "$data/canvas_data" "$data/symlink_data"
reject 'has no reservation' symlink
mv -- "$data/canvas_data/persona" "$scratch/persona"
ln -s -- "$scratch/persona" "$data/canvas_data/persona"
reject 'Unsafe persona child directory' canvas --check
rm -- "$data/canvas_data/persona"
mv -- "$scratch/persona" "$data/canvas_data/persona"
chown 999:998 "$data/canvas_data/persona"
reject 'Unsafe persona child directory' canvas
[[ "$(stat -c '%u:%g' "$data/canvas_data/persona")" == 999:998 ]]
chown 997:997 "$data/canvas_data/persona"
# userns-remap (#532): with an offset, children must be owned by the mapped ID,
# the old unmapped owner fails closed, and an invalid offset is refused.
HAVEN_USERNS_BASE=165536 reject 'Unsafe persona child directory' canvas --check
HAVEN_USERNS_BASE=165536 reject 'Unsafe persona child directory' canvas
for bad in 12 abc 0x10000 4294901760 -1; do
  HAVEN_USERNS_BASE="$bad" reject 'not a valid mapped-ID offset' canvas --check
done
chown 166533:166533 "$data/canvas_data/persona" "$data/canvas_data/projects"
HAVEN_USERNS_BASE=165536 provision canvas --check >/dev/null
reject 'Unsafe persona child directory' canvas --check
chown 997:997 "$data/canvas_data/persona" "$data/canvas_data/projects"
touch "$data/canvas_data/.unexpected"
reject 'Unexpected entry' canvas --check
rm -- "$data/canvas_data/.unexpected"

printf 'conflict:999:996\n' >> "$data/.persona-identities"
reject 'UID/GID is occupied' conflict
printf 'other:996:998\n' >> "$data/.persona-identities"
reject 'UID/GID is occupied' other
printf 'retired:995:995\n' >> "$data/.persona-identities"
[[ "$(provision secondary)" == "persona=secondary uid=994 gid=994 data_dir=$data" ]]
[[ "$(provision retired)" == "persona=retired uid=995 gid=995 data_dir=$data" ]]
# Recreate an interrupted provisioning using the reserved identity and the
# remaining child directory.
rmdir "$data/retired_data/persona"
reject 'provisioning is incomplete' retired --check
provision retired
provision retired --check
# Without the test flag the marker override is ignored: a symlink marker, which
# is refused when honoured, is never read and the fixed host path is used.
[[ ! -e /etc/haven/persona-encryption && ! -e /etc/haven/persona-keys ]] ||
  { echo 'This host has persona encryption; use a disposable environment.' >&2; exit 1; }
ln -s "$scratch/nowhere" "$scratch/bad-marker"
HAVEN_PERSONA_ENCRYPTION_TEST='' HAVEN_PERSONA_ENCRYPTION="$scratch/bad-marker" \
  provision retired --check >/dev/null
HAVEN_PERSONA_ENCRYPTION_TEST=yes HAVEN_PERSONA_ENCRYPTION="$scratch/bad-marker" \
  provision retired --check >/dev/null
HAVEN_PERSONA_ENCRYPTION="$scratch/bad-marker" reject 'encryption marker' retired --check
# #504: without the marker a new persona is refused before anything is created,
# whatever the declaration, and the flag-less host path applies.
snapshot() { find "$data" -mindepth 0 -printf '%p %U:%G:%m:%i\n' | sort; cat "$FIXTURE/passwd" "$FIXTURE/group" "$FIXTURE/shadow"; }
before_refusal="$(snapshot)"
refuse_new() {
  if env -u HAVEN_PERSONA_ENCRYPTION_TEST -u HAVEN_PERSONA_ENCRYPTION "$scripts/provision-persona.sh" "$@" \
    > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2; exit 1
  fi
  grep -qF 'Persona encryption is not turned on for this host' "$scratch/error" ||
    { cat "$scratch/error" >&2; exit 1; }
}
refuse_new newname
printf 'PERSONA_ID=newdecl\nPERSONA_APPS=files\n' > "$scratch/decl"
env -u HAVEN_PERSONA_ENCRYPTION_TEST "$scripts/provision-persona.sh" --declaration < "$scratch/decl" \
  > "$scratch/error" 2>&1 && { echo 'declaration created a plaintext persona' >&2; exit 1; }
grep -qF 'Persona encryption is not turned on' "$scratch/error"
# The override variable alone, without the test flag, does not bypass it.
HAVEN_PERSONA_ENCRYPTION="$scratch/no-marker" HAVEN_PERSONA_ENCRYPTION_TEST='' \
  "$scripts/provision-persona.sh" newname > "$scratch/error" 2>&1 && { echo 'override bypassed' >&2; exit 1; }
[[ "$(snapshot)" == "$before_refusal" ]]
if grep -q 'newname\|newdecl' "$data/.persona-identities" "$FIXTURE/passwd"; then exit 1; fi
# An existing plaintext persona still passes --check and re-provisions.
env -u HAVEN_PERSONA_ENCRYPTION_TEST "$scripts/provision-persona.sh" retired --check >/dev/null
env -u HAVEN_PERSONA_ENCRYPTION_TEST "$scripts/provision-persona.sh" retired >/dev/null
[[ "$(snapshot)" == "$before_refusal" ]]
provision first > "$scratch/first" &
first=$!
provision second > "$scratch/second" &
second=$!
wait "$first"
wait "$second"
[[ "$(cut -d' ' -f2 "$scratch/first")" != "$(cut -d' ' -f2 "$scratch/second")" ]]
# Operator declarations share the existing identity and storage checks.
declare_persona() {
  printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\n' "$1" "$2" | provision --declaration "${@:3}"
}
# #603: capability selection. Unknown, repeated, misplaced and hermes-less
# selections are refused; a disabled persona keeps its line unchecked.
capability() { # <apps> <lines after PERSONA_APPS> [flags]
  printf 'PERSONA_ID=capable\nPERSONA_APPS=%s\n%b' "$1" "$2" | provision --declaration "${@:3}"
}
capability hermes 'PERSONA_INTERNET=false\nPERSONA_CAPABILITIES=finance-calc,owl-retirement\n' >/dev/null
capability hermes 'PERSONA_CAPABILITIES=finance-calc\n' --check >/dev/null
capability hermes '' --check >/dev/null
result="$(capability '' 'PERSONA_CAPABILITIES=retired-long-ago\n')"
[[ "$result" == 'persona=capable disabled' ]]
for bad in 'PERSONA_CAPABILITIES=retired-long-ago' 'PERSONA_CAPABILITIES=finance-calc,finance-calc' \
    'PERSONA_CAPABILITIES=' 'PERSONA_CAPABILITIES=finance-calc\nPERSONA_INTERNET=true' \
    'PERSONA_CAPABILITIES=finance-calc\nPERSONA_CAPABILITIES=owl-retirement'; do
  if capability hermes "$bad\n" --check > "$scratch/error" 2>&1; then
    echo "Unexpected success for capability selection: $bad" >&2; exit 1
  fi
done
if capability files 'PERSONA_CAPABILITIES=finance-calc\n' > "$scratch/error" 2>&1; then
  echo 'Unexpected success for capabilities without hermes.' >&2; exit 1
fi
grep -qF 'need the hermes app' "$scratch/error"
capability hermes 'PERSONA_CAPABILITIES=retired-long-ago\n' --check > "$scratch/error" 2>&1 || true
grep -qF 'retired-long-ago' "$scratch/error"

[[ "$(declare_persona dormant '')" == 'persona=dormant disabled' ]]
[[ ! -e "$data/dormant_data" ]]
grep -q '^dormant:' "$data/.persona-identities" && exit 1

for invalid in \
  $'PERSONA_ID=../escape\nPERSONA_APPS=hermes' \
  $'PERSONA_ID=canvas\nPERSONA_APPS=hermes' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=unknown' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=hermes,hermes' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=hermes,projects' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=hermes,../files' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=hermes,' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=\nPERSONA_APPS=hermes' \
  $'PERSONA_ID=alpha\nPERSONA_APPS=$(exit 0)' \
  'PERSONA_ID=alpha'; do
  if printf '%s\n' "$invalid" | provision --declaration; then
    echo 'Unexpected success for invalid persona declaration.' >&2
    exit 1
  fi
done
[[ ! -e "$data/alpha_data" ]]
grep -q '^alpha:' "$data/.persona-identities" && exit 1

alpha="$(declare_persona alpha hermes)"
beta="$(declare_persona beta hermes)"
[[ "$(declare_persona alpha hermes --check)" == "$alpha" ]]
[[ "$(declare_persona beta hermes --check)" == "$beta" ]]
declare_internet() {
  printf 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=%s\n' "$1" | provision --declaration "${@:2}"
}
[[ "$(declare_internet false --check)" == "${alpha/ data_dir=/ internet=false data_dir=}" ]]
[[ "$(declare_internet true)" == "${alpha/ data_dir=/ internet=true data_dir=}" ]]
for word in lan tailscale; do
  [[ "$(declare_internet "$word" --check)" == "${alpha/ data_dir=/ internet=$word data_dir=}" ]]
done
for bad in both LAN "lan,tailscale"; do
  if declare_internet "$bad" --check; then
    echo "Unexpected success for network setting $bad." >&2
    exit 1
  fi
done
if declare_internet invalid --check; then
  echo 'Unexpected success for invalid internet setting.' >&2
  exit 1
fi
IFS=: read -r _ alpha_uid alpha_gid < <(awk -F: '$1 == "alpha"' "$data/.persona-identities")
IFS=: read -r _ beta_uid beta_gid < <(awk -F: '$1 == "beta"' "$data/.persona-identities")
[[ "$alpha_uid" != "$beta_uid" && "$alpha_gid" != "$beta_gid" ]]
[[ "$(stat -c '%u:%g:%a' -- "$data/alpha_data/persona")" == "$alpha_uid:$alpha_gid:700" ]]
[[ "$(stat -c '%u:%g:%a' -- "$data/beta_data/persona")" == "$beta_uid:$beta_gid:700" ]]

if declare_persona alpha hermes,files --check; then
  echo 'Unexpected success without companion storage.' >&2
  exit 1
fi
[[ "$alpha" == *' apps=hermes data_dir='* ]]
alpha_files="${alpha/ apps=hermes / apps=hermes,files }"
[[ "$(declare_persona alpha hermes,files)" == "$alpha_files" ]]
[[ "$(declare_persona alpha hermes,files --check)" == "$alpha_files" ]]
[[ "$(stat -c '%u:%g:%a' -- "$data/alpha_data/files")" == "$alpha_uid:$alpha_gid:700" ]]
[[ ! -e "$data/beta_data/files" ]]

printf 'keep this\n' > "$data/alpha_data/persona/state"
before="$(stat -c '%i:%z' "$data/.persona-identities" "$data/alpha_data/persona")"
[[ "$(declare_persona alpha '' --check)" == 'persona=alpha disabled' ]]
[[ "$(declare_persona alpha '')" == 'persona=alpha disabled' ]]
[[ "$(declare_persona alpha hermes)" == "$alpha" ]]
[[ "$(stat -c '%i:%z' "$data/.persona-identities" "$data/alpha_data/persona")" == "$before" ]]
[[ "$(cat "$data/alpha_data/persona/state")" == 'keep this' ]]
# Disabling a companion keeps its private directory, which still passes checks.
[[ -d "$data/alpha_data/files" ]]
[[ "$(declare_persona alpha hermes --check)" == "$alpha" ]]
# Every other app owns a private directory named after it; Hermes owns persona.
[[ "$(declare_persona beta files)" == "${beta/ apps=hermes / apps=files }" ]]
[[ "$(stat -c '%u:%g:%a' -- "$data/beta_data/files")" == "$beta_uid:$beta_gid:700" ]]
# FileBrowser admin password (#428): created once for a files app that has never run.
secrets="$data/alpha_data/.secrets"
password="$secrets/files-admin-password" config="$secrets/files-config.yaml"
[[ "$(stat -c '%u:%g:%a' -- "$secrets")" == 0:0:700 ]]
[[ "$(stat -c '%u:%g:%a:%h' -- "$password")" == 0:0:600:1 ]]
[[ "$(stat -c '%u:%g:%a:%h' -- "$config")" == "$alpha_uid:$alpha_gid:400:1" ]]
[[ "$(find "$secrets" -mindepth 1 -printf '%f\n' | sort | tr '\n' ' ')" == 'files-admin-password files-config.yaml ' ]]
[[ "$(wc -l < "$password")" == 1 ]]
grep -Eqx '[A-Za-z0-9_-]{24,}' "$password"
# The config is the reviewed file plus only the auth block, and the reviewed file has none.
if grep -q '^auth:' "$scripts/../persona-apps/files/filebrowser.yaml"; then exit 1; fi
head -n -4 "$config" | cmp -s - "$scripts/../persona-apps/files/filebrowser.yaml"
[[ "$(tail -n 1 "$config")" == "      adminPassword: \"$(cat "$password")\"" ]]
[[ "$(tail -n 4 "$config" | head -n 3 | tr -d ' \n')" == 'auth:methods:password:' ]]
# Re-provisioning leaves the password and the rendered config untouched.
cp -p -- "$password" "$scratch/password-before"
before="$(stat -c '%i:%z' "$password" "$config")"
leak="$(cat "$password")"
for _ in 1 2; do
  declare_persona alpha hermes,files > "$scratch/out" 2>&1
  declare_persona alpha hermes,files --check >> "$scratch/out" 2>&1
done
cmp -s -- "$password" "$scratch/password-before"
[[ "$(stat -c '%i:%z' "$password" "$config")" == "$before" ]]
if grep -Fq -- "$leak" "$scratch/out"; then exit 1; fi
# A deleted rendered config is restored from the record, not from a new password.
rm -- "$config"
declare_persona alpha hermes,files > "$scratch/out" 2>&1
cmp -s -- "$password" "$scratch/password-before"
[[ "$(stat -c '%u:%g:%a:%h' -- "$config")" == "$alpha_uid:$alpha_gid:400:1" ]]
if grep -Fq -- "$leak" "$scratch/out"; then exit 1; fi
# A hermes-only persona has no secrets directory and a disabled files app keeps its record.
[[ ! -e "$data/beta_data/.secrets" || -d "$data/beta_data/files" ]]
[[ "$(declare_persona alpha hermes)" == "$alpha" ]]
[[ -f "$password" ]]
# Unsafe secret storage is refused in both modes and left unchanged.
mv -- "$secrets" "$scratch/secrets-real"
ln -s -- "$scratch/secrets-real" "$secrets"
reject 'Unsafe persona secrets directory' alpha --check
rm -- "$secrets"
mv -- "$scratch/secrets-real" "$secrets"
for mode in 640 604 660; do
  chmod "$mode" -- "$password"
  if declare_persona alpha hermes,files --check > "$scratch/out" 2>&1; then
    echo 'Unexpected success with a readable password record.' >&2
    exit 1
  fi
  grep -Fq 'Unsafe persona secret file' "$scratch/out"
  if grep -Fq -- "$leak" "$scratch/out"; then exit 1; fi
  chmod 600 -- "$password"
done
chmod 440 -- "$config"
if declare_persona alpha hermes,files --check > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a group-readable config.' >&2
  exit 1
fi
chmod 400 -- "$config"
mv -- "$password" "$scratch/password-real"
ln -s -- "$scratch/password-real" "$password"
if declare_persona alpha hermes,files > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a symlinked password record.' >&2
  exit 1
fi
grep -Fq 'Unsafe persona secret file' "$scratch/out"
[[ -L "$password" ]]
rm -- "$password"
mv -- "$scratch/password-real" "$password"
chown 999:998 -- "$config"
if declare_persona alpha hermes,files --check > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a foreign-owned config.' >&2
  exit 1
fi
chown "$alpha_uid:$alpha_gid" -- "$config"
printf 'short\n' > "$password.new" && chmod 600 -- "$password.new"
mv -T -- "$password" "$scratch/password-real"
mv -T -- "$password.new" "$password"
if declare_persona alpha hermes,files > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a weak password record.' >&2
  exit 1
fi
grep -Fq 'Invalid FileBrowser password record' "$scratch/out"
mv -T -- "$scratch/password-real" "$password"
printf 'x\n' > "$secrets/extra"
if declare_persona alpha hermes,files --check > "$scratch/out" 2>&1; then
  echo 'Unexpected success with an unexpected secret entry.' >&2
  exit 1
fi
rm -- "$secrets/extra"
[[ "$(declare_persona alpha hermes,files --check)" == "$alpha_files" ]]
# An existing persona (its FileBrowser already ran) keeps its database and gets no password.
declare_persona legacy hermes >/dev/null
IFS=: read -r _ legacy_uid legacy_gid < <(awk -F: '$1 == "legacy"' "$data/.persona-identities")
mkdir -m 0700 "$data/legacy_data/files"
chown "$legacy_uid:$legacy_gid" "$data/legacy_data/files"
printf 'existing database\n' > "$data/legacy_data/files/database.sqlite"
chown "$legacy_uid:$legacy_gid" "$data/legacy_data/files/database.sqlite"
for _ in 1 2; do declare_persona legacy hermes,files >/dev/null; done
[[ ! -e "$data/legacy_data/.secrets" ]]
[[ "$(cat "$data/legacy_data/files/database.sqlite")" == 'existing database' ]]
declare_persona legacy hermes,files --check >/dev/null
# Canvas (#564): a generated settings-encryption key, never regenerated or printed.
# The app name canvas does not collide with the reserved persona name canvas.
[[ "$(declare_persona dev canvas,files | sed 's/ uid=[0-9]* gid=[0-9]*//')" == "persona=dev apps=canvas,files data_dir=$data" ]]
IFS=: read -r _ dev_uid dev_gid < <(awk -F: '$1 == "dev"' "$data/.persona-identities")
dev_secrets="$data/dev_data/.secrets" key="$dev_secrets/canvas-settings-key" env_file="$dev_secrets/canvas-env"
[[ "$(stat -c '%u:%g:%a' -- "$data/dev_data/canvas")" == "$dev_uid:$dev_gid:700" ]]
[[ "$(stat -c '%u:%g:%a:%h' -- "$key")" == 0:0:600:1 ]]
[[ "$(stat -c '%u:%g:%a:%h' -- "$env_file")" == "$dev_uid:$dev_gid:400:1" ]]
grep -Eqx '[A-Za-z0-9+/]{43}=' "$key"
[[ "$(cat "$env_file")" == "OH_SECRET_KEY='$(cat "$key")'" ]]
cp -p -- "$key" "$scratch/canvas-key-before"
canvas_leak="$(cat "$key")"
before="$(stat -c '%i:%z' "$key" "$env_file")"
for _ in 1 2; do
  declare_persona dev canvas,files > "$scratch/out" 2>&1
  declare_persona dev canvas,files --check >> "$scratch/out" 2>&1
done
cmp -s -- "$key" "$scratch/canvas-key-before"
[[ "$(stat -c '%i:%z' "$key" "$env_file")" == "$before" ]]
if grep -Fq -- "$canvas_leak" "$scratch/out"; then exit 1; fi
# Canvas state that already exists never gets a new key, and a deleted derived file
# is restored from the record rather than from a new key.
rm -- "$env_file"
declare_persona dev canvas,files > "$scratch/out" 2>&1
cmp -s -- "$key" "$scratch/canvas-key-before"
[[ "$(stat -c '%u:%g:%a:%h' -- "$env_file")" == "$dev_uid:$dev_gid:400:1" ]]
if grep -Fq -- "$canvas_leak" "$scratch/out"; then exit 1; fi
declare_persona legacy hermes,canvas >/dev/null
IFS=: read -r _ legacy_uid legacy_gid < <(awk -F: '$1 == "legacy"' "$data/.persona-identities")
printf 'existing conversation\n' > "$data/legacy_data/canvas/state"
chown "$legacy_uid:$legacy_gid" "$data/legacy_data/canvas/state"
rm -f -- "$data/legacy_data/.secrets/canvas-"*
declare_persona legacy hermes,canvas >/dev/null
[[ ! -e "$data/legacy_data/.secrets/canvas-settings-key" ]]
# A different persona gets a different key and a record it alone owns.
declare_persona dev2 canvas >/dev/null
[[ "$(cat "$data/dev2_data/.secrets/canvas-settings-key")" != "$canvas_leak" ]]
# A disabled canvas app keeps its directory and record.
declare_persona dev files >/dev/null
[[ -d "$data/dev_data/canvas" ]] && cmp -s -- "$key" "$scratch/canvas-key-before"
declare_persona dev canvas,files --check >/dev/null
# Unsafe canvas secret entries are refused in both modes.
chmod 640 -- "$key"
if declare_persona dev canvas,files --check > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a readable Canvas key record.' >&2
  exit 1
fi
grep -Fq 'Unsafe persona secret file' "$scratch/out"
if grep -Fq -- "$canvas_leak" "$scratch/out"; then exit 1; fi
chmod 600 -- "$key"
chmod 440 -- "$env_file"
if declare_persona dev canvas,files --check > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a group-readable Canvas env file.' >&2
  exit 1
fi
chmod 400 -- "$env_file"
mv -T -- "$key" "$scratch/canvas-key-real"
printf 'short\n' > "$key" && chmod 600 -- "$key"
if declare_persona dev canvas,files > "$scratch/out" 2>&1; then
  echo 'Unexpected success with a weak Canvas key record.' >&2
  exit 1
fi
grep -Fq 'Invalid Canvas settings key record' "$scratch/out"
mv -T -- "$scratch/canvas-key-real" "$key"
[[ "$(declare_persona dev canvas,files --check | sed 's/ uid=[0-9]* gid=[0-9]*//')" == "persona=dev apps=canvas,files data_dir=$data" ]]
# The reserved persona name stays refused whatever the app list.
if printf 'PERSONA_ID=canvas\nPERSONA_APPS=canvas\n' | provision --declaration; then
  echo 'The persona name canvas must stay reserved.' >&2
  exit 1
fi
# Unexpected names and foreign ownership in persona storage are still refused.
mkdir -m 0700 "$data/beta_data/Unexpected"
if declare_persona beta hermes --check; then
  echo 'Unexpected success with an unexpected storage entry.' >&2
  exit 1
fi
rmdir "$data/beta_data/Unexpected"
mkdir -m 0700 "$data/beta_data/stray"
if declare_persona beta hermes --check; then
  echo 'Unexpected success with root-owned app storage.' >&2
  exit 1
fi
rmdir "$data/beta_data/stray"

printf 'Persona provisioning fixtures passed.\n'

# Exercise the wrapper against the same synthetic identity and an installed
# layout fixture. Use the real terminal interface and bcrypt utility.
export SETUP_APP="$scratch/app" SETUP_STACK="$scratch/stack.env" SETUP_LOCKS="$scratch/locks"
export SETUP_SCRIPT="$scripts/setup-persona.sh"
mkdir "$SETUP_APP" "$SETUP_LOCKS"
touch "$SETUP_LOCKS/"{hybrid-ai-deploy,haven-deploy}.lock
chmod 644 "$HAVEN_ENV_FILE"
printf 'HAVEN_APP_DIR=%s\nHAVEN_STACK_ENV_FILE=%s\n' "$SETUP_APP" "$SETUP_STACK" >> "$HAVEN_ENV_FILE"
cat > "$SETUP_STACK" <<'STACK'
TLS_ENABLED=yes
TLS_DOMAIN=example.org
TLS_VALIDATION=tlsalpn
ACME_EMAIL=operator@example.org
AUTH_ENABLED=on
HAVEN_AUTH_USER=operator
HAVEN_AUTH_HASH=$$2y$$12$$01234567890123456789012345678901234567890123456789012
HAVEN_AUTH_COOKIE_SECRET=0000000000000000000000000000000000000000000000000000000000000000
UNRELATED='preserve $ literally'
STACK

cat > "$scratch/run-setup" <<'RUN'
#!/usr/bin/env bash
# shellcheck disable=SC1090
source "$SETUP_SCRIPT"
setup_canvas "$SETUP_APP" "$HAVEN_ENV_FILE" "$SETUP_STACK" "${1:-}" "$SETUP_LOCKS"
RUN
chmod +x "$scratch/run-setup"

setup_reject() {
  local expected="$1"
  shift
  if "$scratch/run-setup" "$@" > "$scratch/error" 2>&1; then
    echo 'Unexpected Canvas setup success.' >&2
    exit 1
  fi
  grep -Fq -- "$expected" "$scratch/error"
}

setup_terminal() {
  python3 - "$scratch/run-setup" "$@" <<'PYTEST'
import os
import pty
import select
import sys
import termios
import time

password = b'synthetic fixture password!'
pid, terminal = pty.fork()
if pid == 0:
    os.execv(sys.argv[1], sys.argv[1:])
output = b''
for prompt in (b'New Canvas password:', b'Confirm Canvas password:'):
    while prompt not in output:
        assert select.select([terminal], [], [], 10)[0], 'password prompt timed out'
        output += os.read(terminal, 4096)
    deadline = time.monotonic() + 10
    while termios.tcgetattr(terminal)[3] & termios.ECHO:
        assert time.monotonic() < deadline, 'terminal echo was not disabled'
        time.sleep(0.01)
    os.write(terminal, password + b'\n')
while select.select([terminal], [], [], 10)[0]:
    try:
        output += os.read(terminal, 4096)
    except OSError:
        break
else:
    raise AssertionError('setup timed out')
_, status = os.waitpid(pid, 0)
assert password not in output, 'password exposed through terminal'
assert os.waitstatus_to_exitcode(status) == 0, output.decode()
PYTEST
}

cp "$SETUP_STACK" "$scratch/before-setup"
setup_reject 'Missing or invalid Canvas key' --check
cmp "$SETUP_STACK" "$scratch/before-setup"
setup_terminal
grep -Fxq "UNRELATED='preserve \$ literally'" "$SETUP_STACK"
[[ "$(stat -c '%u:%g:%a:%h' "$SETUP_STACK")" == 0:0:600:1 ]]
sed -n 's/^CANVAS_PASSWORD_HASH=/canvas:/p' "$SETUP_STACK" | sed 's/[$][$]/$/g' > "$scratch/htpasswd"
printf '%s\n' 'synthetic fixture password!' | htpasswd -vi "$scratch/htpasswd" canvas >/dev/null
cp "$SETUP_STACK" "$scratch/after-setup"
inode="$(stat -c %i "$SETUP_STACK")"
"$scratch/run-setup" --check
"$scratch/run-setup"
cmp "$SETUP_STACK" "$scratch/after-setup"
[[ "$(stat -c %i "$SETUP_STACK")" == "$inode" ]]
setup_terminal --rotate
for name in CANVAS_SESSION_KEY CANVAS_PASSWORD_HASH; do
  [[ "$(grep "^$name=" "$SETUP_STACK")" != "$(grep "^$name=" "$scratch/after-setup")" ]]
done
[[ "$(grep '^CANVAS_STATE_KEY=' "$SETUP_STACK")" == "$(grep '^CANVAS_STATE_KEY=' "$scratch/after-setup")" ]]

(
  flock -x 9
  setup_reject 'another setup is in progress'
) 9<"$SETUP_LOCKS/haven-deploy.lock"
printf '%s\n' 'mismatched fixture key' > "$data/canvas_data/settings-key.recovered"
setup_reject 'Reconcile the recovered Canvas settings key' --check
rm "$data/canvas_data/settings-key.recovered"

sed -i 's/^CANVAS_UID=.*/CANVAS_UID=980/' "$SETUP_STACK"
setup_reject 'conflicts with the verified persona identity' --check
cp "$scratch/after-setup" "$SETUP_STACK"
sed -i 's/^AUTH_ENABLED=.*/AUTH_ENABLED=off/' "$SETUP_STACK"
setup_reject 'requires TLS and Haven authentication' --check
cp "$scratch/after-setup" "$SETUP_STACK"
printf ' export CANVAS_ENABLED=off\n' >> "$SETUP_STACK"
setup_reject 'Duplicate or noncanonical Canvas setting' --check
mv "$SETUP_STACK" "$scratch/symlink-target"
ln -s "$scratch/symlink-target" "$SETUP_STACK"
setup_reject 'Unsafe configuration path' --check
printf 'Canvas setup fixtures passed.\n'
