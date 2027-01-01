#!/usr/bin/env bash
# Offline tests for the Matrix wiring (#629): the owner script, the render
# variants and the install/doctor gates. No root, Docker or network: the key
# tool, installer, terminal and docker are stubs, and files stay caller-owned.
set -uo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
W="$(mktemp -d)"
W="$(realpath -- "$W")"
trap 'rm -rf -- "$W"' EXIT
FAILED=0
ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*" >&2; sed 's/^/     /' "$W/out" >&2 2>/dev/null; FAILED=1; }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
not() { ! "$@"; }

mkdir -p "$W/bin" "$W/data" "$W/fake"
export HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$W/state" HAVEN_MATRIX_MARKER="$W/marker"
export HAVEN_MATRIX_KEYS="$W/bin/keys" HAVEN_MATRIX_INSTALL="$W/bin/install" HAVEN_MATRIX_TTY="$W/tty"
export HAVEN_MATRIX_WAIT=0 HAVEN_ENV_FILE="$W/haven.env" FAKE="$W/fake" PATH="$W/bin:$PATH"
unset HAVEN_DATA_DIR HAVEN_STACK_ENV_FILE TLS_DOMAIN TLS_ENABLED TLS_VALIDATION HAVEN_MATRIX_ACTIVE
: > "$W/marker"

# The key tool: one state word in a file, as persona-keys.py service-status.
cat > "$W/bin/keys" <<'S'
#!/usr/bin/env bash
case "$1" in
  device) [[ ! -e "$FAKE/no-device" ]] ;;
  service-status) cat "$FAKE/dir-state" 2>/dev/null || echo absent ;;
  service-create|service-unlock)
    echo "$1" >> "$FAKE/keys.log"
    [[ ! -e "$FAKE/unlock-fails" ]] || exit 1
    echo encrypted > "$FAKE/dir-state" ;;
esac
S
cat > "$W/bin/install" <<'S'
#!/usr/bin/env bash
echo install >> "$FAKE/install.log"
[[ ! -e "$FAKE/install-fails" ]]
S
# Docker: log argv. `exec ... python -c` is the registration: keep its stdin and
# the config it would have read, then succeed, fail or signal the script.
cat > "$W/bin/docker" <<'S'
#!/usr/bin/env bash
printf '%s\n' "$1 ${2:-} ${3:-}" >> "$FAKE/docker.log"
printf '%s\n' "$*" >> "$FAKE/docker.argv"
if [[ "$1" == exec && "$2" == -i ]]; then
  cat > "$FAKE/stdin"
  cp "$FAKE/config/registration.yaml" "$FAKE/seen-registration"
  if [[ -e "$FAKE/signal" ]]; then kill -"$(cat "$FAKE/signal")" "$PPID"; fi
  [[ ! -e "$FAKE/register-fails" ]]
fi
S
cat > "$W/bin/df" <<'EOF'
#!/usr/bin/env bash
printf "H\nfs 0 0 %s\n" "$(cat "$FAKE/free" 2>/dev/null || echo 99999999)"
EOF
chmod +x "$W/bin/"*

env_file() {  # ENABLED VALIDATION DOMAIN
  printf 'HAVEN_DATA_DIR=%s\nTLS_ENABLED=%s\nTLS_VALIDATION=%s\nTLS_DOMAIN=%s\n' \
    "$W/data" "$1" "$2" "$3" > "$W/haven.env"
}
env_file yes dns example.test
# A shell started in the background ignores INT, which would hide its trap.
ms() { env --default-signal=INT,TERM,HUP bash "$REPO/scripts/matrix-server.sh" "$@" > "$W/out" 2>&1; }
said() { grep -qF -- "$1" "$W/out"; }
refused() { not ms "${@:2}" && said "$1"; }
untouched() { [[ ! -e "$W/state/enabled" && ! -e "$W/state/server-name" && ! -e "$W/data/matrix-server" ]]; }
D="$W/data/matrix-server"
ln -s "$D/config" "$W/fake/config"

# --- off --------------------------------------------------------------------
check "never enabled: status says off" ms status
check "never enabled: boot start does nothing" ms start
check "never enabled: install is refused a config" refused 'not enabled' prepare
check "never enabled: nothing was created" untouched

# --- enable refusals ----------------------------------------------------------
echo example.test > "$W/tty"
env_file no dns example.test;  check "refuses without TLS" refused 'DNS validation' enable
env_file yes http example.test; check "refuses HTTP validation" refused 'DNS validation' enable
env_file yes dns example.test
rm "$W/marker";          check "refuses without persona encryption" refused 'persona encryption' enable; : > "$W/marker"
: > "$W/fake/no-device"; check "refuses without the device key" refused 'persona encryption' enable; rm "$W/fake/no-device"
echo 1000 > "$W/fake/free"; check "refuses a full disk" refused '5 GiB' enable; rm "$W/fake/free"
echo wrong.test > "$W/tty"; check "needs the name typed" refused 'did not match' enable
check "refusals create nothing" untouched
echo example.test > "$W/tty"

# --- enable, interrupted and rerun --------------------------------------------
: > "$W/fake/install-fails"
check "a failed deploy is reported" refused 'deploy failed' enable
rm "$W/fake/install-fails"
sums() { sha256sum "$D/config/signing.key" "$D/config/secrets.yaml" "$W/state/server-name"; }
before="$(sums)"
check "enable finishes when run again" ms enable
check "rerun keeps the name, signing key and secrets" test "$(sums)" = "$before"
check "name recorded" grep -qx example.test "$W/state/server-name"
check "state is readable by the doctor" test "$(stat -c '%a' "$W/state" "$W/state/server-name" | tr '\n' ' ')" = '755 644 '
check "modes" test "$(stat -c %a "$D" "$D/config" "$D/config/signing.key" "$D/synapse" | tr '\n' ' ')" = '700 750 640 700 '
check "signing key format" grep -Eqx 'ed25519 a_[0-9a-f]{4} [A-Za-z0-9+/]{43}' "$D/config/signing.key"
check "config names the server and the read-only key" \
  grep -q '"server_name": "example.test"' "$D/config/homeserver.yaml"
check "module copied" cmp -s "$D/config/modules/haven_guard.py" "$REPO/matrix/synapse/haven_guard.py"
check "registration closed" test "$(cat "$D/config/registration.yaml")" = '{}'
check "only /data is written by Synapse" test "$(ls "$D")" = $'config\nsynapse'

env_file yes dns other.test; echo other.test > "$W/tty"
check "another TLS_DOMAIN is refused" refused 'for good' enable
check "the name is unchanged" grep -qx example.test "$W/state/server-name"
env_file yes dns example.test; echo example.test > "$W/tty"
for state in incomplete:service-create locked:service-unlock; do
  echo "${state%:*}" > "$W/fake/dir-state"; : > "$W/fake/keys.log"
  check "enable recovers a ${state%:*} directory" ms enable
  check "  with ${state#*:}" grep -qx "${state#*:}" "$W/fake/keys.log"
done
for state in unencrypted mismatch missing-key unverified; do
  echo "$state" > "$W/fake/dir-state"
  check "enable stops on $state" refused "directory is $state" enable
  check "prepare stops on $state" refused "directory is $state" prepare
done
echo encrypted > "$W/fake/dir-state"
mv "$D/config/signing.key" "$W/key"; : > "$D/synapse/homeserver.db"
check "a lost signing key is never replaced" refused 'never made' prepare
check "  and none was written" test ! -e "$D/config/signing.key"
mv "$W/key" "$D/config/signing.key"

# --- prepare, start and leftovers ---------------------------------------------
check "prepare prints a config hash" ms prepare
check "  one line, 64 hex" grep -Eqx '[0-9a-f]{64}' "$W/out"
leftover() { echo '{"registration_shared_secret": "LEFT"}' > "$D/config/registration.yaml"; }
for command in prepare start; do
  leftover; : > "$W/fake/docker.log"
  check "$command clears a leftover secret" ms "$command"
  check "  registration closed" test "$(cat "$D/config/registration.yaml")" = '{}'
  check "  server restarted" grep -q '^restart haven-synapse' "$W/fake/docker.log"
done
echo locked > "$W/fake/dir-state"; : > "$W/fake/docker.log"; : > "$W/fake/unlock-fails"
check "boot with a key that will not unlock fails" not ms start
check "  and starts nothing" not grep -q restart "$W/fake/docker.log"
rm "$W/fake/unlock-fails"
check "boot unlocks and starts" ms start

# --- register-admin, for matrix-admin.py (#645) -------------------------------
PW='generated-service-password-of-forty-chars'
admin() { printf '%s\n' "$1" | ms register-admin; }
closed() { [[ "$(cat "$D/config/registration.yaml")" == '{}' ]]; }
check "a short password is refused" not admin short
check "create-owner only points to the tool" refused 'matrix-admin.py account-add' create-owner
check "refusals never open registration" test ! -e "$W/fake/seen-registration"
: > "$W/fake/docker.argv"
check "service account registered" admin "$PW"
check "  fixed name, password on stdin" test "$(cat "$W/fake/stdin")" = "haven-admin"$'\n'"$PW"
check "  registration was open while creating" grep -q registration_shared_secret "$W/fake/seen-registration"
check "  and is closed after" closed
secret="$(python3 -IB -c 'import json,sys; print(json.load(open(sys.argv[1]))["registration_shared_secret"])' "$W/fake/seen-registration")"
check "  neither secret is in arguments" not grep -qF -e "$PW" -e "$secret" "$W/fake/docker.argv"
check "  neither secret is in output" not grep -qF -e "$PW" -e "$secret" "$W/out"
check "  the password is in no file" not grep -rqF -- "$PW" "$D" "$W/state" "$W/haven.env"
: > "$W/fake/register-fails"; : > "$W/fake/docker.log"
check "a refused registration fails" not admin "$PW"
check "  and says so" said 'not created'
check "  and closes registration" closed
check "  with a second restart" test "$(grep -c '^restart' "$W/fake/docker.log")" = 2
rm "$W/fake/register-fails"
for signal in INT TERM HUP; do
  echo "$signal" > "$W/fake/signal"
  check "$signal during registration fails" not admin "$PW"
  check "  and closes registration" closed
done
rm "$W/fake/signal"
check "facts" ms facts
for line in enabled=yes name=example.test directory=encrypted "data=$D" registration=closed; do
  check "  $line" grep -qxF -- "$line" "$W/out"
done

# --- disable ------------------------------------------------------------------
: > "$W/fake/docker.log"
check "disable" ms disable
check "  container removed" grep -q '^rm -f haven-synapse' "$W/fake/docker.log"
check "  off, with data, key and name kept" test ! -e "$W/state/enabled" -a -s "$D/config/signing.key" -a -s "$W/state/server-name"
exec 8>>"$HAVEN_MATRIX_STATE.lock"; flock -n 8
check "a running deploy blocks enable" refused 'deploy is running' enable
exec 8>&-

# --- the name is permanent in install.sh, even while off ------------------------
mkdir -p "$W/app/scripts/lib"
cp "$REPO/install.sh" "$W/app/"
cp "$REPO"/scripts/lib/*.sh "$W/app/scripts/lib/"
env_file yes dns other.test; cp "$W/haven.env" "$W/before.env"
HAVEN_APP_DIR="$W/app" HAVEN_INSTALL_LOG="$W/install.log" HAVEN_STACK_ENV_FILE="$W/haven.env" \
  bash "$W/app/install.sh" --dry-run > "$W/out" 2>&1
check "install.sh refuses a changed TLS_DOMAIN while off" test "$?" != 0
check "  and says why" said 'for good'
check "  and writes nothing" cmp -s "$W/haven.env" "$W/before.env"
check "  nor renders" test ! -e "$W/app/docker-compose.yml"

# --- what a deploy includes ---------------------------------------------------
# shellcheck source=scripts/lib/tls.sh
source "$REPO/scripts/lib/tls.sh"
# shellcheck source=scripts/lib/matrix.sh
source "$REPO/scripts/lib/matrix.sh"
warn() { printf '%s\n' "$*"; }
event() { printf 'EVENT %s\n' "$*"; }
env_file yes dns example.test
gate() {  # TLS VALIDATION -> "ACTIVE HASHLENGTH"
  ( TLS_ENABLED="$1" TLS_VALIDATION="$2"; matrix_deploy_gate "$REPO" > "$W/out" 2>&1
    echo "$HAVEN_MATRIX_ACTIVE ${#HAVEN_MATRIX_CONFIG_HASH}" )
}
check "a deploy with Matrix off leaves it out, silently" test "$(gate yes dns)$(cat "$W/out")" = '0 0'
mkdir -p "$W/state"; : > "$W/state/enabled"
check "enabled and unlocked: included" test "$(gate yes dns)" = '1 64'
for state in locked unencrypted; do
  echo "$state" > "$W/fake/dir-state"
  check "$state: left out, deploy goes on" test "$(gate yes dns)" = '0 0'
  check "  with a warning" said 'left out of this deploy'
done
echo encrypted > "$W/fake/dir-state"
check "without TLS: left out" test "$(gate no dns)" = '0 0'
check "with HTTP validation: left out" test "$(gate yes http)" = '0 0'
# What install.sh reads of the gate's results, and what Compose then inherits.
handed() {  # TLS -> "ACTIVE|HASH LENGTH BEFORE|AFTER THE EXPORT"
  ( TLS_ENABLED="$1" TLS_VALIDATION=dns; matrix_deploy_gate "$REPO" > "$W/out" 2>&1
    seen() { sh -c 'echo "${#HAVEN_MATRIX_CONFIG_HASH}"'; }
    if matrix_active; then echo -n "on|$(seen)|"; else echo -n "off|$(seen)|"; fi
    matrix_export_config_hash; seen )
}
check "the hash reaches Compose only once exported" test "$(handed yes)" = 'on|0|64'
check "a left-out deploy is not active and has no hash" test "$(handed no)" = 'off|0|0'
check "install.sh exports the hash where it adds the overlay" test \
  "$(grep -A1 'matrix/docker-compose.matrix.yml' "$REPO/install.sh" | tail -n1)" = '  matrix_export_config_hash'
# The flag for the status page (#668): in the stack env file, and in the
# environment, where install.sh still holds the previous deploy's value.
flag() {  # TLS VALIDATION PREVIOUS -> "EXPORTED|FILE LINES"
  printf 'A=1\nHAVEN_MATRIX_STATUS=%s\nB=2\n' "$3" > "$W/stack.env"; chmod 600 "$W/stack.env"
  ( export HAVEN_MATRIX_STATUS="$3"; ENV_FILE="$W/stack.env" TLS_ENABLED="$1" TLS_VALIDATION="$2"
    matrix_deploy_gate "$REPO" > "$W/out" 2>&1
    echo "$(sh -c 'echo "$HAVEN_MATRIX_STATUS"')|$(tr '\n' ' ' < "$ENV_FILE")" )
}
check "flag: included is on" test "$(flag yes dns off)" = 'on|A=1 B=2 HAVEN_MATRIX_STATUS=on '
check "flag: without TLS is left_out" test "$(flag no dns on)" = 'left_out|A=1 B=2 HAVEN_MATRIX_STATUS=left_out '
echo locked > "$W/fake/dir-state"
check "flag: a locked directory is left_out" test "$(flag yes dns on)" = 'left_out|A=1 B=2 HAVEN_MATRIX_STATUS=left_out '
echo encrypted > "$W/fake/dir-state"
rm "$W/state/enabled"
check "flag: disabled is off" test "$(flag yes dns on)" = 'off|A=1 B=2 HAVEN_MATRIX_STATUS=off '
check "  and the env file stays 0600" test "$(stat -c %a "$W/stack.env")" = 600
: > "$W/state/enabled"
line() { grep -n -m1 -- "$1" "$REPO/install.sh" | cut -d: -f1; }
check "flag: set after the env file is written, before Compose reads it" test \
  "$(line "^mv -f \"\$TMP_ENV\" \"\$ENV_FILE\"")" -lt "$(line '^matrix_deploy_gate ')" -a \
  "$(line '^matrix_deploy_gate ')" -lt "$(line '^COMPOSE=(')"
for file in docker-compose.yml docker-compose.yml.tmpl; do
  check "flag: $file gives it to status" test "$(sed -n '/^  status:/,/^  [a-z-]*:$/p' "$REPO/$file" |
    grep -c "^      HAVEN_MATRIX_STATUS: \${HAVEN_MATRIX_STATUS:-}\$")" = 1
done

check "install.sh adds the overlay only when included" test \
  "$(grep -B1 'matrix/docker-compose.matrix.yml' "$REPO/install.sh" | head -n1)" = 'if matrix_active; then'

# --- doctor -------------------------------------------------------------------
pass() { printf 'PASS %s\n' "$*"; }
fail() { printf 'FAIL-LINE %s\n' "$*"; }
info() { printf 'INFO %s\n' "$*"; }
env_get() { sed -n "s/^$1=//p" "$W/haven.env"; }
cat > "$W/bin/systemctl" <<'S'
#!/usr/bin/env bash
exit 0
S
chmod +x "$W/bin/systemctl"
pinned="$(sed -n 's/^    image: //p' "$REPO/matrix/docker-compose.matrix.yml")"
cat > "$W/bin/docker" <<EOF
#!/usr/bin/env bash
echo "\$(cat "$W/fake/health") $pinned 0"
EOF
doctor() { HAVEN_DATA_DIR="$W/data" matrix_doctor "$REPO" > "$W/out" 2>&1; }
echo healthy > "$W/fake/health"; : > "$D/synapse/homeserver.db"
rm "$W/state/enabled"
rm -rf "$W/snapshot"; cp -a "$W/data" "$W/snapshot"
doctor; check "doctor: one line while off" test "$(cat "$W/out")" = 'INFO Matrix: off'
: > "$W/state/enabled"
doctor; check "doctor: a healthy server has no failure" not grep -q -e FAIL-LINE -e '^warn' "$W/out"
echo locked > "$W/fake/dir-state"; doctor; check "doctor: a locked directory fails" said 'FAIL-LINE Matrix directory is locked'
echo encrypted > "$W/fake/dir-state"
echo unhealthy > "$W/fake/health"; doctor; check "doctor: an unhealthy server fails" said 'FAIL-LINE Matrix server is unhealthy'
echo healthy > "$W/fake/health"
env_file yes dns other.test; doctor; check "doctor: a changed domain fails" said 'TLS_DOMAIN disagree'
env_file yes dns example.test
echo '{"registration_shared_secret": "LEFT"}' > "$D/config/registration.yaml"
doctor; check "doctor: a leftover secret fails" said 'registration secret was left behind'
check "  and is not printed" not grep -q LEFT "$W/out"
echo '{}' > "$D/config/registration.yaml"
check "doctor changed nothing" diff -r "$W/data" "$W/snapshot"
mkdir "$W/state/cleanup"; : > "$W/state/cleanup/helper.json"; : > "$W/state/cleanup/writer.json"
doctor; check "doctor: unfinished cleanups are named" said 'Matrix account cleanup unfinished: helper writer'
rm "$W/state/enabled"; doctor; check "doctor: and while off" said 'Matrix account cleanup unfinished'
: > "$W/state/enabled"; rm -r "$W/state/cleanup"

# --- the cleanup retry timer (#631): install.sh's function against fakes -------
mkdir -p "$W/units"
# The stubs are programs first on PATH, for the function under test alone.
mkdir -p "$W/timer-bin"
cat > "$W/timer-bin/id" <<'EOF'
#!/usr/bin/env bash
echo 0
EOF
cat > "$W/timer-bin/install" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/install "$@"
EOF
cat > "$W/timer-bin/systemctl" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "$W/units/calls"
EOF
cat > "$W/timer-bin/event" <<'EOF'
#!/usr/bin/env bash
EOF
chmod +x "$W/timer-bin/"*
timer() {
  ( eval "$(sed -n '/^install_matrix_cleanup_timer() {/,/^}/p' "$REPO/install.sh")"
    unset -f event
    PATH="$W/timer-bin:$PATH"
    APP_DIR="$REPO" HAVEN_SYSTEMD_UNIT_DIR="$W/units" install_matrix_cleanup_timer ) > "$W/out" 2>&1
}
rm "$W/state/enabled"; timer
check "cleanup timer: nothing while Matrix was never on" test -z "$(ls -A "$W/units")"
: > "$W/state/enabled"; timer
check "cleanup timer: both units installed" cmp -s "$W/units/haven-matrix-cleanup.service" "$REPO/deploy/haven-matrix-cleanup.service"
check "cleanup timer: enabled and started" grep -qx 'start haven-matrix-cleanup.timer' "$W/units/calls"
check "cleanup timer: install.sh calls it" grep -qx 'install_matrix_cleanup_timer || true' "$REPO/install.sh"

# --- renders ------------------------------------------------------------------
render() {  # VARIANTS
  tls_prepare_render_values "$1"
  tls_render_to_file "$REPO/status/Caddyfile.tmpl" "$1" "$W/caddy.$2"
  tls_render_to_file "$REPO/docker-compose.yml.tmpl" "$1" "$W/compose.$2"
}
variants() { ( TLS_ENABLED="$1" TLS_VALIDATION="$2" AUTH_ENABLED="$3" HAVEN_MATRIX_ACTIVE="$4"; tls_variants ); }
check "no matrix variant while inactive" test "$(variants yes dns on 0)" = 'on dns auth'
check "matrix variant when active" test "$(variants yes dns on 1)" = 'on dns auth matrix matrixroute'
check "never without TLS by DNS" test "$(variants no dns on 1) $(variants yes http off 1)" = 'off on'
check "the persona route needs the login render" test "$(variants yes dns off 1)" = 'on dns matrix'
render off off
render 'on dns auth' on0; render 'on dns auth matrix' on1
render 'on dns auth matrix matrixroute' route; render 'on dns matrix' noauth
check "TLS off renders no Matrix" not grep -qi matrix "$W/caddy.off"
check "Matrix off renders no Matrix text" not grep -qi matrix "$W/caddy.on0"
check "Matrix on only adds lines" test -z "$(diff "$W/caddy.on0" "$W/caddy.on1" | grep '^<')"
check "Compose is the same either way" cmp -s "$W/compose.on0" "$W/compose.on1"
site="$(sed -n '/^https:\/\/matrix\./,/^}/p' "$W/caddy.on1")"
for line in 'import trusted_only' '@matrix_api path_regexp ^/_matrix/(client|media)/' 'max_size 50MiB' \
  'reverse_proxy synapse:8008 {' 'header_up Cookie' 'header_down Set-Cookie' 'respond 404'; do
  check "matrix site: $line" grep -qF -- "$line" <<< "$site"
done
check "matrix site has no Haven sign-in" not grep -qE 'import auth|forward_auth' <<< "$site"
check "well-known only when on" grep -qF '/.well-known/matrix/client' "$W/caddy.on1"

# --- the persona route (#631); test-matrix-route.py probes its behaviour ------
route="$(sed -n '/^http:\/\/:8009 {/,/^}/p' "$W/caddy.route")"
for line in 'bind 10.231.32.2' 'remote_ip 10.231.32.1 10.231.64.0/18' 'max_size 50MiB' \
  'reverse_proxy synapse:8008 {' 'header_up -Cookie' 'respond 404'; do
  check "persona route: $line" grep -qF -- "$line" <<< "$route"
done
check "persona route records no requests and needs no sign-in" \
  not grep -qE '^[[:space:]]*log([[:space:]]|$)|import |forward_auth' <<< "$route"
check "it binds the address Compose gives Caddy" \
  grep -qF 'ipv4_address: 10.231.32.2' "$W/compose.route"
check "the firewall opens the same address" grep -qx 'PROXY_IP = "10.231.32.2"' "$REPO/scripts/persona-firewall.py"
check "and the same port" grep -qx 'MATRIX_PORT = "8009"' "$REPO/scripts/persona-firewall.py"
check "the port is never published" \
  not grep -q 8009 "$W/compose.route" "$REPO/matrix/docker-compose.matrix.yml"
check "the route only adds lines" test -z "$(diff "$W/caddy.on1" "$W/caddy.route" | grep '^<')"
check "no persona route without Matrix or without the login render" \
  not grep -q 8009 "$W/caddy.on0" "$W/caddy.on1" "$W/caddy.noauth" "$W/caddy.off"

(( FAILED )) && { echo 'Matrix server tests FAILED.' >&2; exit 1; }
echo 'Matrix server tests passed.'
