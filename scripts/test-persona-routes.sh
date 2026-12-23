#!/usr/bin/env bash
# Offline checks for scripts/persona-routes.sh. Docker, curl and the
# provisioner are stubbed in a scratch copy; the real route script, app checker
# and reviewed persona-apps routes run. Runs as root or in a user namespace.
set -euo pipefail
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
nobody=()
(( EUID != 0 )) || nobody=(setpriv --reuid=65534 --regid=65534 --clear-groups)
# A non-root caller is refused before anything is read: check once, as the
# invoking user or as nobody, unless already inside a user namespace that
# cannot switch to nobody.
if [[ "${HAVEN_ROUTES_TEST_NS:-}" != 1 ]] && "${nobody[@]}" true 2>/dev/null; then
  # Feed the script on stdin: nobody may not be able to open the checkout.
  refusal="$("${nobody[@]}" bash -s -- --dry-run < "$scripts/persona-routes.sh" 2>&1)" &&
    { printf 'FAIL: a non-root caller is refused\n' >&2; exit 1; }
  [[ "$refusal" == 'persona-routes: run as root.' ]] ||
    { printf 'FAIL: a non-root caller is told to run as root\n' >&2; exit 1; }
fi
if (( EUID != 0 )); then
  exec unshare --map-root-user env HAVEN_ROUTES_TEST_NS=1 bash "${BASH_SOURCE[0]}"
fi
umask 022

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
root="$scratch/tree"
mkdir -p "$root/scripts/lib" "$scratch/bin" "$scratch/data/caddy" "$scratch/personas"
cp "$scripts/persona-routes.sh" "$scripts/persona-app-check.py" "$root/scripts/"
cp "$scripts/lib/haven-env.sh" "$scripts/lib/userns-base.sh" "$root/scripts/lib/"
export HAVEN_USERNS_BASE_FILE="$scratch/userns-base"
cp -R "$scripts/../persona-apps" "$root/persona-apps"
log="$scratch/calls.log"
: > "$log"

# Stub: alpha and beta are provisioned with UIDs 900 and 901; gamma is disabled.
cat > "$root/scripts/provision-persona.sh" <<'EOF'
#!/usr/bin/env bash
input="$(cat)"
id="$(sed -n '1s/^PERSONA_ID=//p' <<< "$input")"
apps="$(sed -n '2s/^PERSONA_APPS=//p' <<< "$input")"
case "$id" in alpha) uid=900 ;; beta) uid=901 ;; delta) uid=903 ;; epsilon) uid=904 ;; *) uid=902 ;; esac
if [[ -z "$apps" ]]; then printf 'persona=%s disabled\n' "$id"; exit; fi
printf 'persona=%s uid=%s gid=%s apps=%s data_dir=/srv/haven\n' "$id" "$uid" "$uid" "$apps"
EOF
chmod +x "$root/scripts/provision-persona.sh"

# Docker stub: logs every call. Control files make validate or reload fail.
cat > "$scratch/bin/docker" <<EOF
#!/usr/bin/env bash
printf 'docker %s\n' "\$*" >> "$log"
case " \$* " in
  *" printenv TLS_DOMAIN "*) printf 'fixture.test\n' ;;
  *" caddy validate "*) [[ ! -e "$scratch/validate-fails" ]] || { echo 'secret-ish detail'; exit 1; } ;;
  *" caddy reload "*) [[ ! -e "$scratch/reload-fails" ]] || exit 1 ;;
esac
EOF
# curl stub: answers as Haven's auth gate unless told the route is open.
cat > "$scratch/bin/curl" <<EOF
#!/usr/bin/env bash
printf 'curl %s\n' "\$*" >> "$log"
url="\${*: -1}"
if [[ -e "$scratch/route-open" ]]; then printf '200 '; exit; fi
printf '302 https://fixture.test/auth/login?next=%s' "\$url"
EOF
chmod +x "$scratch/bin/docker" "$scratch/bin/curl"

export PATH="$scratch/bin:$PATH"
export HAVEN_DATA_DIR="$scratch/data" HAVEN_ENV_FILE="$scratch/layout.env"
export HAVEN_ENV_FILE_FALLBACK="$scratch/none.env"
export HAVEN_PERSONA_DECLARATIONS="$scratch/personas"
printf 'HAVEN_DATA_DIR=%s\n' "$HAVEN_DATA_DIR" > "$HAVEN_ENV_FILE"
printf 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,files\n' > "$scratch/personas/alpha.env"
printf 'PERSONA_ID=beta\nPERSONA_APPS=files,sample-web\nPERSONA_INTERNET=false\n' > "$scratch/personas/beta.env"
printf 'PERSONA_ID=gamma\nPERSONA_APPS=\n' > "$scratch/personas/gamma.env"
routes="$scratch/data/caddy/persona-files"
run=("$root/scripts/persona-routes.sh")

pass=0
check() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else printf 'FAIL: %s\n' "$label" >&2; exit 1; fi
}
calls() { grep -c -- "$1" "$log" || true; }
legacy='import persona_files alpha 10.231.28.34'
# 10.231.64.0/18 + UID*16 + slot: UID 900 -> 10.231.120.64/28, 901 -> .80/28.
alpha=$'import persona_app alpha files 10.231.120.66 8080\nimport persona_app alpha hermes 10.231.120.68 8501'
beta=$'import persona_app beta files 10.231.120.82 8080\nimport persona_app beta sample 10.231.120.83 8000'

# Dry run on a legacy file: shows the diff and commands, changes nothing.
mkdir -m 0755 "$routes"
printf '%s\n' "$legacy" > "$routes/alpha.caddy"
chmod 0600 "$routes/alpha.caddy"
printf 'stale\n' > "$routes/gamma.caddy"
before="$(stat -c '%i %Y %a' "$routes/alpha.caddy")"
check "dry run succeeds" "${run[@]}" --dry-run > "$scratch/out"
check "dry run shows the legacy line removed" grep -qx -- "-$legacy" "$scratch/out"
check "dry run shows the derived line added" grep -qx -- "+$alpha" "$scratch/out"
check "dry run shows every routed app" grep -qx -- "+import persona_app beta sample 10.231.120.83 8000" "$scratch/out"
check "dry run shows a disabled persona's file removed" grep -qx -- "-stale" "$scratch/out"
check "dry run names the validate command" \
  grep -qx 'Would run: docker --host unix:///var/run/docker.sock exec haven-proxy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile' "$scratch/out"
check "dry run names the reload command" grep -q '^Would run: .* caddy reload ' "$scratch/out"
check "dry run names each route to check" grep -qx 'Would check: https://beta-sample.<TLS_DOMAIN>/ redirects to Haven login when signed out' "$scratch/out"
check "dry run leaves the file in place" test "$(stat -c '%i %Y %a' "$routes/alpha.caddy")" = "$before"
check "dry run leaves the content" test "$(cat "$routes/alpha.caddy")" = "$legacy"
check "dry run creates no file" test ! -e "$routes/beta.caddy"
check "dry run never calls Docker or curl" test ! -s "$log"

# A failed validation restores every previous file and does not reload.
touch "$scratch/validate-fails"
if "${run[@]}" > "$scratch/out" 2>&1; then check "a failed validation exits non-zero" false; fi
check "validation failure restores the legacy file" test "$(cat "$routes/alpha.caddy")" = "$legacy"
check "validation failure restores the same inode, time and mode" \
  test "$(stat -c '%i %Y %a' "$routes/alpha.caddy")" = "$before"
check "validation failure removes a new file" test ! -e "$routes/beta.caddy"
check "validation failure restores a removed file" test "$(cat "$routes/gamma.caddy")" = stale
check "validation failure never reloads" test "$(calls 'caddy reload')" = 0
check "Caddy output is not echoed" bash -c "! grep -q secret-ish '$scratch/out'"
check "no stage is left behind" test -z "$(find "$routes" -mindepth 1 -name '.*')"
rm "$scratch/validate-fails"

# A failed reload also restores the previous files.
touch "$scratch/reload-fails"
if "${run[@]}" > "$scratch/out" 2>&1; then check "a failed reload exits non-zero" false; fi
check "reload failure restores the legacy file" test "$(cat "$routes/alpha.caddy")" = "$legacy"
check "reload failure removes a new file" test ! -e "$routes/beta.caddy"
check "reload failure is reported" grep -q 'previous files restored' "$scratch/out"
rm "$scratch/reload-fails"

# Migrate: legacy line replaced, multiple apps written, disabled persona cleared.
: > "$log"
check "the migration run succeeds" "${run[@]}" > "$scratch/out"
check "the legacy persona_files line is replaced" test "$(cat "$routes/alpha.caddy")" = "$alpha"
check "every routed app is written in slot order" test "$(cat "$routes/beta.caddy")" = "$beta"
check "an existing file keeps its mode" test "$(stat -c '%u:%g:%a:%h' "$routes/alpha.caddy")" = 0:0:600:1
check "a new file is root-owned and read-only to others" test "$(stat -c '%u:%g:%a:%h' "$routes/beta.caddy")" = 0:0:644:1
check "a disabled persona's stale route is removed" test ! -e "$routes/gamma.caddy"
check "Caddy validates once" test "$(calls 'caddy validate')" = 1
check "Caddy reloads once" test "$(calls 'caddy reload')" = 1
check "each route is checked against the local proxy" \
  grep -q -- "--resolve beta-sample.fixture.test:443:127.0.0.1 .*https://beta-sample.fixture.test/$" "$log"
check "the check ignores outbound proxies" grep -q -- "--noproxy \\*" "$log"
check "each route's login redirect is reported" \
  grep -qx 'https://alpha-files.fixture.test/: redirects to Haven login when signed out' "$scratch/out"
check "the Hermes WebUI route is checked signed out" \
  grep -qx 'https://alpha-hermes.fixture.test/: redirects to Haven login when signed out' "$scratch/out"
check "four routes are verified" test "$(calls '^curl ')" = 4

# Idempotent: a second run rewrites nothing and does not reload Caddy.
: > "$log"
before="$(stat -c '%i %Y' "$routes/alpha.caddy" "$routes/beta.caddy")"
check "an already-current run succeeds" "${run[@]}" > "$scratch/out"
check "current files are left unchanged" test "$(stat -c '%i %Y' "$routes/alpha.caddy" "$routes/beta.caddy")" = "$before"
check "an unchanged run does not validate or reload" test "$(calls 'caddy ')" = 0
check "an unchanged run still verifies the routes" test "$(calls '^curl ')" = 4
check "an unchanged run says so" grep -qx 'No route file changes; Caddy not reloaded.' "$scratch/out"

# One named persona: only its file is touched.
printf '%s\n' "$legacy" > "$routes/alpha.caddy"
printf 'stale\n' > "$routes/beta.caddy"
: > "$log"
check "a named persona run succeeds" "${run[@]}" alpha > "$scratch/out"
check "the named persona is migrated" test "$(cat "$routes/alpha.caddy")" = "$alpha"
check "another persona's file is untouched" test "$(cat "$routes/beta.caddy")" = stale
check "only the named persona's routes are verified" test "$(calls '^curl ')" = 2
if "${run[@]}" missing > /dev/null 2>&1; then check "an undeclared persona is refused" false; fi
if "${run[@]}" ../alpha > /dev/null 2>&1; then check "an unsafe persona name is refused" false; fi
"${run[@]}" > /dev/null

# A failed signed-out check is reported and fails the run without rollback.
touch "$scratch/route-open"
if "${run[@]}" > "$scratch/out" 2>&1; then check "a route without the login redirect fails" false; fi
check "the unverified route is named" grep -q 'https://alpha-files.fixture.test/: did not redirect to Haven login (got 200)' "$scratch/out"
rm "$scratch/route-open"

# Untrusted route files and directories are refused and left unchanged.
printf '%s\n' "$legacy" > "$routes/alpha.caddy"
chmod 0664 "$routes/alpha.caddy"
if "${run[@]}" alpha > "$scratch/out" 2>&1; then check "a group-writable route file is refused" false; fi
check "the refused route file is unchanged" test "$(cat "$routes/alpha.caddy")" = "$legacy"
chmod 0644 "$routes/alpha.caddy"
mv "$routes/alpha.caddy" "$scratch/elsewhere.caddy"
ln -s "$scratch/elsewhere.caddy" "$routes/alpha.caddy"
if "${run[@]}" alpha > /dev/null 2>&1; then check "a symlinked route file is refused" false; fi
check "the symlink target is unchanged" test "$(cat "$scratch/elsewhere.caddy")" = "$legacy"
rm "$routes/alpha.caddy"
chmod 0775 "$routes"
if "${run[@]}" > /dev/null 2>&1; then check "a group-writable route directory is refused" false; fi
chmod 0755 "$routes"
chmod 0664 "$scratch/personas/alpha.env"
if "${run[@]}" alpha > /dev/null 2>&1; then check "a group-writable declaration is refused" false; fi
check "a refused declaration writes no route" test ! -e "$routes/alpha.caddy"
chmod 0644 "$scratch/personas/alpha.env"

# ADR-0013: under userns-remap Caddy's root is host uid BASE, so route files go to
# it. chown and the owner query are stubbed; a user namespace cannot hold BASE.
cat > "$scratch/bin/chown" <<EOF
#!/usr/bin/env bash
printf 'chown %s\n' "\$*" >> "$log"
EOF
cat > "$scratch/bin/stat" <<EOF
#!/usr/bin/env bash
if [[ "\$2" == %u && "\${*: -1}" == "$scratch/data/caddy/"* && -e "$scratch/route-owner" ]]; then
  cat "$scratch/route-owner"; exit
fi
exec /usr/bin/stat "\$@"
EOF
chmod +x "$scratch/bin/chown" "$scratch/bin/stat"
: > "$log"; echo 165536 > "$scratch/route-owner"
check "mapped: a route directory owned by the mapped root is accepted" \
  env HAVEN_USERNS_BASE=165536 "${run[@]}" alpha > /dev/null
check "mapped: a new route file goes to the mapped root" \
  grep -q '^chown -h -- 165536:165536 .*/alpha.new$' "$log"
if "${run[@]}" alpha > /dev/null 2>&1; then check "rootful: a mapped owner is refused" false; fi
echo 165537 > "$scratch/route-owner"
if HAVEN_USERNS_BASE=165536 "${run[@]}" alpha > /dev/null 2>&1; then check "mapped: another mapped id is refused" false; fi
rm "$scratch/route-owner"
if HAVEN_USERNS_BASE=12 "${run[@]}" alpha > /dev/null 2>&1; then check "an invalid offset is refused" false; fi
rm "$scratch/bin/chown" "$scratch/bin/stat" "$routes/alpha.caddy"

# Agent Canvas (#564): two personas that both enable it get distinct addresses on
# distinct hostnames, each behind the Haven login check, from the same generic route.
printf 'PERSONA_ID=delta\nPERSONA_APPS=canvas,files\n' > "$scratch/personas/delta.env"
printf 'PERSONA_ID=epsilon\nPERSONA_APPS=canvas\nPERSONA_INTERNET=false\n' > "$scratch/personas/epsilon.env"
: > "$log"
check "two personas with Canvas write their routes" "${run[@]}" delta > "$scratch/out"
"${run[@]}" epsilon > "$scratch/out2"
check "Canvas has its own hostname and address in the first persona" \
  grep -qx 'import persona_app delta canvas 10.231.120.117 8000' "$routes/delta.caddy"
check "the second persona's Canvas is a different address and hostname" \
  test "$(cat "$routes/epsilon.caddy")" = 'import persona_app epsilon canvas 10.231.120.133 8000'
# shellcheck disable=SC2016 # Arguments are passed to the child shell.
check "neither persona's route file names the other" \
  bash -c '! grep -q epsilon "$1" && ! grep -q delta "$2"' _ "$routes/delta.caddy" "$routes/epsilon.caddy"
check "the Canvas route is checked signed out for each persona" \
  grep -qx 'https://delta-canvas.fixture.test/: redirects to Haven login when signed out' "$scratch/out"
check "the second persona's Canvas route is also checked signed out" \
  grep -qx 'https://epsilon-canvas.fixture.test/: redirects to Haven login when signed out' "$scratch/out2"
touch "$scratch/route-open"
if "${run[@]}" epsilon > "$scratch/out" 2>&1; then check "an open Canvas route fails the run" false; fi
check "the open Canvas route is named" \
  grep -q 'https://epsilon-canvas.fixture.test/: did not redirect to Haven login (got 200)' "$scratch/out"
rm "$scratch/route-open"
# shellcheck disable=SC2016 # Arguments are passed to the child shell.
check "the route file holds no secret or key line" \
  bash -c '! grep -Eqi "key|secret|authorization|OH_" "$1" "$2"' _ "$routes/delta.caddy" "$routes/epsilon.caddy"
rm "$scratch/personas/delta.env" "$scratch/personas/epsilon.env" "$routes/delta.caddy" "$routes/epsilon.caddy"

# An app route that fails the reviewed checker writes nothing for that persona.
printf 'host=files-x slot=2 port=8080\n' > "$root/persona-apps/files/route"
if "${run[@]}" alpha > /dev/null 2>&1; then check "an invalid reviewed route is refused" false; fi
check "an invalid route writes no file" test ! -e "$routes/alpha.caddy"

printf 'All %d persona route checks passed.\n' "$pass"
