#!/usr/bin/env bash
# Provision and verify a dedicated Haven persona identity and storage as root.
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'provision-persona: %s\n' "$*" >&2; exit 1; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"
userns_base="$(haven_userns_base)" || die "HAVEN_USERNS_BASE is not a valid mapped-ID offset."

if (( $# < 1 || $# > 2 )) || [[ "${2---check}" != --check ]]; then
  die "Usage: provision-persona.sh <persona|--declaration> [--check]"
fi
(( EUID == 0 )) || die "Run as root."

persona="$1"
if [[ "$persona" == --declaration ]]; then
  # Read literal settings from stdin. Never evaluate an operator declaration as shell.
  declaration="$(awk -F= '
    NR == 1 && /^PERSONA_ID=[a-z][a-z0-9-]*$/ { id = $2; next }
    NR == 2 && /^PERSONA_APPS=([a-z][a-z0-9-]*(,[a-z][a-z0-9-]*)*)?$/ { apps = $2; next }
    NR == 3 && /^PERSONA_INTERNET=(true|false|lan|tailscale)$/ { internet = $2; next }
    NR >= 3 && !owner && /^PERSONA_OWNER=[!-~]*$/ { owner = NR; next }
    (NR == 3 || NR == 4) && !owner && !last && /^PERSONA_CAPABILITIES=[a-z][a-z0-9-]*(,[a-z][a-z0-9-]*)*$/ { capabilities = $2; last = NR; next }
    { exit 1 }
    END {
      if (NR < 2 || id == "" || (owner && NR != owner) || (last && NR - (owner ? 1 : 0) != last)) exit 1
      printf "%s:%s:%s:%s\n", id, apps, internet, capabilities
    }
  ')" || die "Expected PERSONA_ID and PERSONA_APPS, with optional PERSONA_INTERNET=true, false, lan or tailscale, and optional PERSONA_CAPABILITIES."
  IFS=: read -r persona apps internet capabilities <<< "$declaration"
  printf -v declaration_input 'PERSONA_ID=%s\nPERSONA_APPS=%s' "$persona" "$apps"
  if [[ -n "$internet" ]]; then declaration_input+=$'\n'"PERSONA_INTERNET=$internet"; fi
  if [[ -n "$capabilities" ]]; then declaration_input+=$'\n'"PERSONA_CAPABILITIES=$capabilities"; fi
  [[ "$persona" != canvas ]] || die "The persona name canvas is reserved."
fi
persona_valid_name "$persona" || die "Use a non-reserved lowercase persona name."
app_dirs=()
if [[ "$1" == --declaration ]]; then
  # Each enabled app needs a reviewed definition. Hermes keeps its established
  # persona directory; every other app owns one private directory named after it.
  declare -A seen_app=()
  IFS=, read -r -a enabled_apps <<< "$apps"
  for app in "${enabled_apps[@]}"; do
    [[ "$app" =~ ^[a-z][a-z0-9-]{0,15}$ && "$app" != persona && "$app" != projects &&
       ! -v 'seen_app[$app]' && -f "$script_dir/../persona-apps/$app/compose.yml" ]] ||
      die "Declare each app once, using a reviewed persona-apps definition."
    seen_app[$app]=1
    if [[ "$app" != hermes ]]; then app_dirs+=("$app"); fi
  done
  if [[ -z "$apps" ]]; then
    printf 'persona=%s disabled\n' "$persona"
    exit 0
  fi
  # Capabilities are built into that persona's Hermes image (#602). A disabled
  # persona keeps its selection unchecked; an enabled one must name catalog
  # entries, so a removed id stops here, before any container is replaced.
  if [[ -n "$capabilities" ]]; then
    [[ -v 'seen_app[hermes]' ]] || die "Capabilities need the hermes app."
    declare -A seen_capability=()
    IFS=, read -r -a selected <<< "$capabilities"
    for capability in "${selected[@]}"; do
      [[ ! -v 'seen_capability[$capability]' ]] || die "Name each capability once: $capability."
      seen_capability[$capability]=1
      python3 -IB "$script_dir/../hermes/capabilities/catalog.py" config /dev/null "$capability" >/dev/null ||
        die "Capability $capability is not in the catalog. Edit PERSONA_CAPABILITIES for $persona."
    done
  fi
fi

account="haven-$persona"
check="${2:-}"
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
raw_data="$_HAVEN_DATA_DIR_RAW"
data="$HAVEN_DATA_DIR"
[[ "$data" != / && "$raw_data" == "$data" ]] ||
  die "HAVEN_DATA_DIR resolves through a symlink."
# Check each original component as well, including links that resolve back to
# the same lexical destination. Require root control of every ancestor.
path="$raw_data"
while [[ "$path" != / ]]; do
  [[ -d "$path" && ! -L "${path%/}" && "${path##*/}" != . && "${path##*/}" != .. ]] ||
    die "HAVEN_DATA_DIR must be an existing directory with a symlink-free path."
  read -r owner mode < <(stat -c '%u %a' -- "${path%/}")
  if [[ "$owner" != 0 ]] || (( (8#$mode & 022) != 0 && (8#$mode & 01000) == 0 )); then
    die "HAVEN_DATA_DIR and its ancestors must be controlled by root."
  fi
  path="$(dirname -- "$path")"
done
mode="$(stat -c '%a' -- "$data")"
(( (8#$mode & 022) == 0 )) || die "HAVEN_DATA_DIR must be writable only by root."

exec {lock}<"$data"
if [[ -n "$check" ]]; then
  flock -s "$lock"
else
  flock -x "$lock"
fi

ledger="$data/.persona-identities"
state="$data/${persona}_data"
uid='' gid=''
declare -A used_uid=() used_gid=()
exists() { [[ -e "$1" || -L "$1" ]]; }
# ADR-0011: once the owner creates the root-owned host marker, every new persona
# directory is encrypted with its own fscrypt key, and provisioning fails rather
# than create plaintext. Existing personas keep their current state.
keys=(python3 -IB "$script_dir/persona-keys.py")
marker=/etc/haven/persona-encryption
# Only the test fixtures may relocate the marker, and only with the test flag.
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_ENCRYPTION:-}" ]]; then
  marker="$HAVEN_PERSONA_ENCRYPTION"
fi
encrypt_new=''
if exists "$marker"; then
  [[ -f "$marker" && ! -L "$marker" && "$(stat -c '%u' -- "$marker")" == 0 ]] ||
    die "The persona encryption marker must be a root-owned regular file."
  encrypt_new=1
fi
# Encryption is mandatory for every new persona (#504, ADR-0011 as amended). A
# missing marker refuses before anything is created: no account, reservation,
# directory, key or network change. Only the test fixtures, which run on
# filesystems without ext4 encryption, may create plaintext, and only with the
# test flag. Existing personas, --check and rehydrate (restore) are unchanged.
if [[ -z "$check" && -z "$encrypt_new" && "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" != 1 ]] &&
   ! exists "$state"; then
  die "Persona encryption is not turned on for this host. Finish the host steps and turn it on (console Encryption page or ADR-0011), then create the persona."
fi
encryption=''
require_unmounted() {
  local result=0
  mountpoint -q -- "$1" || result=$?
  (( result == 32 )) || die "Persona storage is a mount point or could not be inspected."
}
metadata() { stat -c '%u:%g:%a' -- "$1"; }
lookup() {
  local rc=0
  getent "$@" || rc=$?
  (( rc == 0 || rc == 2 )) || die "Identity database lookup failed."
}
if exists "$ledger"; then
  [[ -f "$ledger" && ! -L "$ledger" && "$(stat -c '%u:%g:%a:%h' -- "$ledger")" == 0:0:600:1 ]] ||
    die "Unsafe persona reservation record."
  persona_validate_reservations "$ledger" || die "Invalid persona reservation record."
  while IFS=: read -r name reserved_uid reserved_gid; do
    used_uid[$reserved_uid]=1 used_gid[$reserved_gid]=1
    if [[ "$name" == "$persona" ]]; then
      uid="$reserved_uid" gid="$reserved_gid"
    fi
  done < "$ledger"
fi

user="$(lookup passwd "$account")"
group="$(lookup group "$account")"
passwd_entries="$(lookup passwd)"
group_entries="$(lookup group)"
[[ -n "$passwd_entries" && -n "$group_entries" ]] || die "Could not enumerate local identities."
while IFS=: read -r _ _ _ primary_gid _; do
  used_gid[$primary_gid]=1
done <<< "$passwd_entries"
reserved="$uid"
if [[ -z "$reserved" ]]; then
  [[ -z "$check" ]] || die "Persona has no identity reservation."
  if [[ -n "$user$group" ]] || exists "$state"; then
    die "Existing identity or data has no reservation. Review it before provisioning."
  fi
  # Use the low Linux system-ID range. Test both NSS namespaces and both
  # reservation columns before choosing a shared numeric UID/GID.
  for ((candidate=999; candidate>=100; candidate--)); do
    if [[ -v 'used_uid[$candidate]' || -v 'used_gid[$candidate]' ]]; then continue; fi
    candidate_user="$(lookup passwd "$candidate")"
    candidate_group="$(lookup group "$candidate")"
    if [[ -z "$candidate_user$candidate_group" ]]; then
      uid="$candidate" gid="$candidate"
      break
    fi
  done
  [[ -n "$uid" ]] || die "No unused system UID/GID pair is available."
fi

# Files of the persona's containers are owned by the mapped ID (#532). With no
# offset this is uid:gid, exactly as before; the 0:0:700 parents never change.
child_owner="$((uid + userns_base)):$((gid + userns_base))"

# Use direct NSS lookups and enumeration to catch aliases and other primary
# group users. Validate existing accounts before any mutation.
numeric_user="$(lookup passwd "$uid")"
numeric_group="$(lookup group "$gid")"
[[ "$numeric_user" == "$user" && "$numeric_group" == "$group" ]] ||
  die "Reserved UID/GID is occupied or the named identity has different IDs."
if ! awk -F: -v name="$account" -v uid="$uid" -v gid="$gid" \
  '($3 == uid || $4 == gid) && $1 != name {exit 1}' <<< "$passwd_entries" ||
   ! awk -F: -v name="$account" -v gid="$gid" \
  '$3 == gid && $1 != name {exit 1}' <<< "$group_entries"; then
  die "Reserved UID/GID is shared by another identity."
fi

shell=/usr/sbin/nologin
[[ -x "$shell" ]] || die "Missing $shell."
! exists /nonexistent || die "The configured no-home path exists."
if [[ -n "$group" ]]; then
  [[ "$group" == "$account":*:"$gid": ]] || die "Invalid persona group or unexpected group members."
fi
if [[ -n "$user" ]]; then
  IFS=: read -r name _ actual_uid actual_gid _ home login_shell <<< "$user"
  shadow="$(lookup shadow "$account")"
  IFS=: read -r _ password _ <<< "$shadow"
  [[ "$name" == "$account" && "$actual_uid" == "$uid" && "$actual_gid" == "$gid" &&
     "$home" == /nonexistent && "$login_shell" == "$shell" &&
     ( "$password" == '!'* || "$password" == '*'* ) &&
     "$(id -G "$account")" == "$gid" && -n "$group" ]] ||
    die "Persona account has unexpected identity, login, home or groups."
fi

if exists "$state"; then
  [[ -d "$state" && ! -L "$state" && "$(metadata "$state")" == 0:0:700 ]] ||
    die "Unsafe persona data directory."
  require_unmounted "$state"
  # A locked directory shows encoded names and refuses writes, so never start
  # or modify a persona whose key is not present.
  result=0
  encryption="$("${keys[@]}" status "$persona" "$state")" || result=$?
  (( result != 3 )) || die "Persona data is locked: its encryption key is not present."
  (( result == 0 )) || die "Persona data encryption could not be verified."
  shopt -s nullglob dotglob
  for entry in "$state"/*; do
    name="${entry##*/}"
    if [[ "$name" == settings-key.recovered ]]; then
      [[ "$persona" == canvas && -f "$entry" && ! -L "$entry" &&
         "$(stat -c '%u:%g:%a:%h' -- "$entry")" == 0:0:600:1 ]] ||
        die "Unexpected entry in persona data directory."
    elif [[ "$name" == .secrets ]]; then
      # Root-only app secrets (#428): never mounted whole into a container.
      [[ -d "$entry" && ! -L "$entry" && "$(metadata "$entry")" == 0:0:700 ]] ||
        die "Unsafe persona secrets directory."
      require_unmounted "$entry"
      for secret in "$entry"/*; do
        case "${secret##*/}" in
          # The root-only record, and the config FileBrowser reads as the persona.
          files-admin-password) want=0:0:600:1 ;;
          files-config.yaml) want="$child_owner:400:1" ;;
          # Canvas (#564): the root-only settings-encryption key and the derived
          # file the container reads.
          canvas-settings-key) want=0:0:600:1 ;;
          canvas-env) want="$child_owner:400:1" ;;
          *) die "Unexpected entry in persona secrets directory." ;;
        esac
        [[ -f "$secret" && ! -L "$secret" && "$(stat -c '%u:%g:%a:%h' -- "$secret")" == "$want" ]] ||
          die "Unsafe persona secret file."
      done
    # Directories of disabled apps are retained, so accept any app-shaped name.
    elif [[ "$name" =~ ^[a-z][a-z0-9-]{0,15}$ ]]; then
      [[ -d "$entry" && ! -L "$entry" && "$(metadata "$entry")" == "$child_owner:700" ]] ||
        die "Unsafe persona child directory."
      require_unmounted "$entry"
    else
      die "Unexpected entry in persona data directory."
    fi
  done
fi

if [[ -n "$check" ]]; then
  [[ -n "$user" && -n "$group" && -d "$state/persona" && -d "$state/projects" ]] ||
    die "Persona provisioning is incomplete."
  for app in "${app_dirs[@]}"; do
    [[ -d "$state/$app" ]] || die "Storage for app $app is missing. Provision this declaration first."
  done
else
  stage="" child_stage="" new_key="" secret_tmp=""
  cleanup() {
    if [[ -n "$secret_tmp" ]]; then rm -f -- "$secret_tmp"; fi
    secret_tmp=""
    if [[ -n "$child_stage" ]]; then rm -rf -- "$child_stage"; fi
    if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
    # Undo a key whose directory never reached its final place.
    if [[ -n "$new_key" ]]; then "${keys[@]}" discard "$persona" "$data" || true; fi
    child_stage="" stage="" new_key=""
  }
  trap cleanup EXIT
  make_stage() {
    stage="$(mktemp -d -- "$data/.persona-provision.XXXXXXXX")"
    chown -- 0:0 "$stage"
    chmod -- 00700 "$stage"
  }
  if [[ -z "$reserved" ]]; then
    make_stage
    {
      if exists "$ledger"; then cat -- "$ledger"; fi
      printf '%s:%s:%s\n' "$persona" "$uid" "$gid"
    } > "$stage/reservations"
    # Persist the reservation before creating accounts or assigning ownership.
    sync -f -- "$stage"
    mv -T -- "$stage/reservations" "$ledger"
    sync -f -- "$data"
  fi
  if [[ -z "$group" ]]; then groupadd --system --gid "$gid" -- "$account"; fi
  if [[ -z "$user" ]]; then
    useradd --system --uid "$uid" --gid "$gid" --no-user-group --no-create-home \
      --home-dir /nonexistent --shell "$shell" -- "$account"
  fi
  children=(persona projects "${app_dirs[@]}")
  if ! exists "$state" && [[ -n "$encrypt_new" ]]; then
    # Encrypt the empty directory, then fill and publish it in one rename.
    [[ -n "$stage" ]] || make_stage
    mkdir -m 0700 -- "$stage/directory"
    # create undoes its own steps on failure. Never discard a key file that
    # existed before, such as an archived persona's.
    "${keys[@]}" create "$persona" "$stage/directory" >/dev/null
    new_key=1
    for child in "${children[@]}"; do
      mkdir -m 0700 -- "$stage/directory/$child"
      chown -- "$child_owner" "$stage/directory/$child"
    done
    mv -T -- "$stage/directory" "$state"
    new_key="" encryption=encrypted
  fi
  directories=("$state")
  for child in "${children[@]}"; do directories+=("$state/$child"); done
  for entry in "${directories[@]}"; do
    if exists "$entry"; then continue; fi
    if [[ "$encryption" == encrypted ]]; then
      # A plaintext directory cannot be renamed into an encrypted one, so
      # stage a new app directory inside the persona directory instead.
      child_stage="$(mktemp -d -- "$state/.persona-provision.XXXXXXXX")"
      chown -- "$child_owner" "$child_stage"
      mv -T -- "$child_stage" "$entry"
      child_stage=""
      continue
    fi
    [[ -n "$stage" ]] || make_stage
    mkdir -m 0700 -- "$stage/directory"
    if [[ "$entry" != "$state" ]]; then chown -- "$child_owner" "$stage/directory"; fi
    mv -T -- "$stage/directory" "$entry"
  done
  # FileBrowser admin password (#428). Only a files app that has never run
  # (empty directory) and has no password record gets a new one, so an existing
  # persona's database and password are never replaced. Once a record exists,
  # only the derived config is refreshed; the password itself is never regenerated.
  secrets_dir="$state/.secrets"
  files_password="$secrets_dir/files-admin-password"
  if [[ " ${app_dirs[*]} " == *' files '* ]]; then
    generate=''
    if ! exists "$files_password" && [[ -d "$state/files" && ! -L "$state/files" &&
         -z "$(find "$state/files" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
      generate=1
    fi
    if [[ -n "$generate" ]] || exists "$files_password"; then
      template="$script_dir/../persona-apps/files/filebrowser.yaml"
      if [[ ! -f "$template" || -L "$template" ]] || grep -q '^auth:' -- "$template"; then
        die "The reviewed FileBrowser configuration is unusable."
      fi
      if ! exists "$secrets_dir"; then mkdir -m 0700 -- "$secrets_dir"; fi
      [[ -d "$secrets_dir" && ! -L "$secrets_dir" && "$(metadata "$secrets_dir")" == 0:0:700 ]] ||
        die "Unsafe persona secrets directory."
      if [[ -n "$generate" ]]; then
        secret_tmp="$(mktemp -- "$secrets_dir/.new.XXXXXXXX")"
        # 24 CSPRNG bytes as 32 URL-safe characters. Never printed or logged.
        python3 -IB -c 'import secrets; print(secrets.token_urlsafe(24))' > "$secret_tmp"
        chmod -- 0600 "$secret_tmp"
        mv -T -- "$secret_tmp" "$files_password"
        secret_tmp=""
      fi
      [[ -f "$files_password" && ! -L "$files_password" &&
         "$(stat -c '%u:%g:%a:%h' -- "$files_password")" == 0:0:600:1 ]] ||
        die "Unsafe FileBrowser password record."
      IFS= read -r files_secret < "$files_password" || true
      [[ "$files_secret" =~ ^[A-Za-z0-9_-]{24,}$ ]] || die "Invalid FileBrowser password record."
      # Render the config FileBrowser reads. It must belong to the persona, because
      # the container drops every capability, but only its owner may read it.
      secret_tmp="$(mktemp -- "$secrets_dir/.new.XXXXXXXX")"
      {
        cat -- "$template"
        printf 'auth:\n  methods:\n    password:\n      adminPassword: "%s"\n' "$files_secret"
      } > "$secret_tmp"
      unset files_secret
      chown -- "$child_owner" "$secret_tmp"
      chmod -- 0400 "$secret_tmp"
      if cmp -s -- "$secret_tmp" "$secrets_dir/files-config.yaml" 2>/dev/null &&
         [[ "$(stat -c '%u:%g:%a:%h' -- "$secrets_dir/files-config.yaml")" == "$child_owner:400:1" ]]; then
        rm -f -- "$secret_tmp"
      else
        mv -T -- "$secret_tmp" "$secrets_dir/files-config.yaml"
      fi
      secret_tmp=""
    fi
  fi
  # Canvas settings-encryption key (#564). Only a canvas app that has never run
  # (empty directory) and has no record gets a new key, so existing state is
  # never paired with a different key; losing the key makes stored provider
  # credentials unreadable. Once a record exists only the derived file is
  # refreshed. The key is never printed, logged or passed as an argument. The
  # Agent Server key stays Canvas's own, inside canvas/ (ADR-0008).
  canvas_record="$secrets_dir/canvas-settings-key"
  if [[ " ${app_dirs[*]} " == *' canvas '* ]]; then
    generate=''
    if ! exists "$canvas_record" && [[ -d "$state/canvas" && ! -L "$state/canvas" &&
         -z "$(find "$state/canvas" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
      generate=1
    fi
    if [[ -n "$generate" ]] || exists "$canvas_record"; then
      if ! exists "$secrets_dir"; then mkdir -m 0700 -- "$secrets_dir"; fi
      [[ -d "$secrets_dir" && ! -L "$secrets_dir" && "$(metadata "$secrets_dir")" == 0:0:700 ]] ||
        die "Unsafe persona secrets directory."
      if [[ -n "$generate" ]]; then
        secret_tmp="$(mktemp -- "$secrets_dir/.new.XXXXXXXX")"
        python3 -IB -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())' > "$secret_tmp"
        chmod -- 0600 "$secret_tmp"
        mv -T -- "$secret_tmp" "$canvas_record"
        secret_tmp=""
      fi
      [[ -f "$canvas_record" && ! -L "$canvas_record" &&
         "$(stat -c '%u:%g:%a:%h' -- "$canvas_record")" == 0:0:600:1 ]] ||
        die "Unsafe Canvas settings key record."
      IFS= read -r canvas_secret < "$canvas_record" || true
      [[ "$canvas_secret" =~ ^[A-Za-z0-9+/]{43}=$ ]] || die "Invalid Canvas settings key record."
      secret_tmp="$(mktemp -- "$secrets_dir/.new.XXXXXXXX")"
      printf "OH_SECRET_KEY='%s'\n" "$canvas_secret" > "$secret_tmp"
      unset canvas_secret
      chown -- "$child_owner" "$secret_tmp"
      chmod -- 0400 "$secret_tmp"
      if cmp -s -- "$secret_tmp" "$secrets_dir/canvas-env" 2>/dev/null &&
         [[ "$(stat -c '%u:%g:%a:%h' -- "$secrets_dir/canvas-env")" == "$child_owner:400:1" ]]; then
        rm -f -- "$secret_tmp"
      else
        mv -T -- "$secret_tmp" "$secrets_dir/canvas-env"
      fi
      secret_tmp=""
    fi
  fi
  # Re-open in check mode after dropping the exclusive directory lock.
  cleanup
  exec {lock}<&-
  if [[ "$1" == --declaration ]]; then
    exec bash "$script_dir/provision-persona.sh" --declaration --check <<< "$declaration_input"
  fi
  exec bash "$script_dir/provision-persona.sh" "$persona" --check
fi
printf 'persona=%s uid=%s gid=%s' "$persona" "$uid" "$gid"
if [[ -n "${apps:-}" ]]; then printf ' apps=%s' "$apps"; fi
if [[ "$1" == --declaration && -n "$internet" ]]; then
  printf ' internet=%s' "$internet"
fi
printf ' data_dir=%s\n' "$data"
