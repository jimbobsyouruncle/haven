#!/usr/bin/env bash
# Offline launcher and deployment-reconcile checks for declared persona apps.
# Docker, the persona firewall and the provisioner are stubbed in a scratch
# copy; the real launcher, reconcile entry point and app checker run. A private
# mount namespace gives the launcher its own /run lock directory.
set -euo pipefail
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${HAVEN_LAUNCHER_TEST_NS:-}" != 1 ]]; then
  ns=(unshare --mount)
  (( EUID == 0 )) || ns=(unshare --map-root-user --mount)
  # Expanded by the child shell.
  exec "${ns[@]}" env HAVEN_LAUNCHER_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && exec bash "$0"' "${BASH_SOURCE[0]}"
fi

scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
root="$scratch/tree"
mkdir -p "$root/scripts" "$root/hermes" "$scratch/bin"
cp "$scripts/persona-hermes.sh" "$scripts/persona-reconcile.sh" "$scripts/persona-app-check.py" \
  "$scripts/persona-matrix-hermes.py" "$scripts/matrix_record.py" "$root/scripts/"
cp -R "$scripts/lib" "$root/scripts/lib"
cp -R "$scripts/../persona-apps" "$root/persona-apps"
mkdir "$root/persona-apps/notes"
# A synthetic owner-selected app: adding it needs no change outside persona-apps/.
cat > "$root/persona-apps/notes/compose.yml" <<'EOF'
services:
  notes:
    image: example.invalid/notes:1@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
EOF
log="$root/scripts/calls.log"

# Stub: echo the verified identity of a literal declaration.
cat > "$root/scripts/provision-persona.sh" <<'EOF'
#!/usr/bin/env bash
input="$(cat)"
id="$(sed -n '1s/^PERSONA_ID=//p' <<< "$input")"
apps="$(sed -n '2s/^PERSONA_APPS=//p' <<< "$input")"
printf 'provision %s\n' "$*" >> "$(dirname "$0")/calls.log"
if [[ -z "$apps" ]]; then printf 'persona=%s disabled\n' "$id"; exit; fi
net="$(sed -n '3s/^PERSONA_INTERNET=//p' <<< "$input")"
printf 'persona=%s uid=995 gid=995 apps=%s%s data_dir=%s\n' "$id" "$apps" "${net:+ internet=$net}" "${STUB_DATA:-/srv/haven}"
EOF

# The account step (#695) is stubbed; test-persona-files-account.py covers it.
cat > "$root/scripts/persona-files-account.py" <<'EOF'
import pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "calls.log", "a") as log:
    log.write("account " + " ".join(sys.argv[1:]) + "\n")
sys.exit(1 if (here / "account-fails").exists() else 0)
EOF
printf -- '-----BEGIN PUBLIC KEY-----\nsynthetic\n-----END PUBLIC KEY-----\n' > "$scratch/files.pub"
export HAVEN_FILES_KEY_FILE="$scratch/files.pub"

cat > "$root/scripts/persona-firewall.py" <<'EOF'
import pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "calls.log", "a") as log:
    log.write("firewall " + " ".join(sys.argv[1:]) + "\n")
control = here / "firewall-fail-once"
if control.exists():
    control.unlink()
    sys.exit("Persona firewall: network setup failed (stub)")
# Derive route addresses as the real firewall does: one /28 per UID.
for route in sys.argv[4:]:
    slot, port = route.split(":")
    offset = int(sys.argv[3]) * 16 + int(slot)
    print((here / "firewall-ip").read_text().strip() if (here / "firewall-ip").exists()
          else f"10.231.{64 + offset // 256}.{offset % 256}", port)
EOF

# Docker stub: emit Compose-shaped JSON for the selected app files and log
# every other call. It never contacts a daemon.
cat > "$scratch/bin/docker" <<EOF
#!/usr/bin/env bash
log="$log"
args=" \$* "
if [[ "\$args" == *" config --format json "* ]]; then
  exec python3 -IB "$scratch/bin/compose-config.py" "\$@"
fi
if [[ "\$args" == *" ps "* ]]; then printf 'abc123\n'; exit; fi
if [[ "\$args" == *" image inspect "* ]]; then printf 'docker %s\\n' "\$*" >> "\$log"; [[ -e "$scratch/matrix-image" ]]; exit; fi
printf 'docker %s\n' "\$*" >> "\$log"
if [[ "\$args" == *" up "* ]]; then printf 'capabilities=%s\n' "\${PERSONA_CAPABILITIES-unset}" >> "\$log"; fi
if [[ "\$args" == *" up "* ]]; then printf 'files-of=%s key=%s\n' "\${PERSONA_NAME-unset}" "\$(head -n 1 <<< "\${PERSONA_FILES_KEY-unset}")" >> "\$log"; fi
if [[ "\$args" == *" up "* && -e "$scratch/build-fails" ]]; then exit 1; fi
EOF
cat > "$scratch/bin/compose-config.py" <<'EOF'
import json, os, re, sys
argv = sys.argv[1:]
files = [argv[i + 1] for i, value in enumerate(argv) if value == "--file"]
apps_dir = argv[argv.index("--project-directory") + 1]
data, user = os.environ["PERSONA_DATA_DIR"], f"{os.environ['PERSONA_UID']}:{os.environ['PERSONA_GID']}"
def bind(source, target, **extra):
    return {"type": "bind", "source": source, "target": target,
            "bind": {"create_host_path": False}, **extra}
base = {"user": user, "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"], "restart": "no"}
services = {}
for path in files:
    app = path.split("/")[-2]
    if app == "hermes":
        services[app] = dict(base, build={"context": os.path.join(apps_dir, "../hermes")},
                             networks={"persona": {"ipv4_address": os.environ["PERSONA_HERMES_IP"]}},
                             expose=["8501"],
                             volumes=[bind(data + "/persona", "/root/.hermes"), bind(data + "/projects", "/w")])
    elif app == "files":
        services[app] = dict(base, image="x@sha256:" + "b" * 64,
                             networks={"persona": {"ipv4_address": os.environ["PERSONA_FILES_IP"]}},
                             volumes=[bind(data + "/files", "/d"),
                                      bind(apps_dir + "/files/filebrowser.yaml", "/c", read_only=True)])
    elif app == "canvas":
        services[app] = dict(base, image="x@sha256:" + "d" * 64,
                             networks={"persona": {"ipv4_address": os.environ["PERSONA_CANVAS_IP"]}},
                             expose=["8000"],
                             volumes=[bind(data + "/canvas", "/persona"), bind(data + "/canvas", "/home/openhands/.openhands"),
                                      bind(data + "/projects", "/projects"),
                                      bind(os.environ["PERSONA_CANVAS_ENV"], "/run/haven-canvas/env", read_only=True)])
    else:
        text = open(path).read()
        image = re.search(r"image: (\S+)", text).group(1)
        services[app] = dict(base, image=image, networks={"persona": None},
                             volumes=[bind(data + "/" + app, "/d")])
        if "privileged" in text:
            services[app]["privileged"] = True
        variable = "PERSONA_" + app.upper().replace("-", "_") + "_IP"
        if variable in os.environ:
            services[app]["networks"] = {"persona": {"ipv4_address": os.environ[variable]}}
print(json.dumps({"name": os.environ["PERSONA_NETWORK"], "services": services,
                  "networks": {"persona": {"name": os.environ["PERSONA_NETWORK"], "external": True}}}))
EOF
chmod +x "$root/scripts/"*.sh "$scratch/bin/docker"
export PATH="$scratch/bin:$PATH"

# #695: the account tool's own offline checks run with these.
python3 -B "$scripts/test-persona-files-account.py"

pass=0
check() { # <label> <command...>
  if "${@:2}"; then pass=$((pass + 1)); printf 'PASS: %s\n' "$1"
  else printf 'FAIL: %s\n' "$1" >&2; printf -- '--- calls\n' >&2; cat "$log" >&2; exit 1; fi
}
launch() { # <verb> <declaration>
  : > "$log"
  printf '%b' "$2" | "$root/scripts/persona-hermes.sh" "$1" > "$scratch/out" 2>&1
}
calls() { grep -c -- "$1" "$log" || true; }
first_line() { grep -n -m1 -- "$1" "$log" | cut -d: -f1; }

second='PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\n'
check "a second app reconciles without core changes" launch reconcile "$second"
check "reconcile keeps running services (no compose down)" test "$(calls ' down')" = 0
check "reconcile verifies the firewall before starting apps" \
  test "$(first_line '^firewall haven-persona-alpha true 995 4:8501$')" -lt "$(first_line ' up ')"
check "each enabled app definition is selected" \
  grep -q -- "--file $root/persona-apps/hermes/compose.yml --file $root/persona-apps/notes/compose.yml up --build --detach --remove-orphans hermes notes" "$log"
check "the shared project is unchanged" grep -q -- '--project-name haven-persona-alpha' "$log"

check "up stops the project before the firewall" launch up "$second"
check "up starts from a stopped project" \
  test "$(first_line ' down --remove-orphans')" -lt "$(first_line '^firewall ')"

touch "$root/scripts/firewall-fail-once"
check "reconcile replaces the network only after stopping the project" launch reconcile "$second"
check "network replacement stops, then reapplies the firewall" \
  test "$(calls '^firewall ')" = 2 -a "$(first_line ' down ')" -lt "$(first_line ' up ')"

# ADR-0014 (#570): restart one app after its env file changed.
restart_decl='PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\n'
restart_app() { # <app> <declaration>
  : > "$log"
  printf '%b' "$2" | "$root/scripts/persona-hermes.sh" restart "$1" > "$scratch/out" 2>&1
}
check "restart restarts only the named app" restart_app hermes "$restart_decl"
check "restart verifies the firewall before the app starts" \
  test "$(first_line '^firewall haven-persona-alpha true 995 4:8501$')" -lt "$(first_line ' up ')"
check "restart recreates one app without its neighbours" \
  grep -q -- 'up --detach --no-deps --force-recreate hermes$' "$log"
check "restart never stops the project" test "$(calls ' down')" = 0
check "restart never rebuilds" test "$(calls ' --build')" = 0
check "restart touches no other app" test "$(calls 'notes$')" = 0
touch "$root/scripts/firewall-fail-once"
if restart_app hermes "$restart_decl"; then check "a failed firewall check stops the restart" false; fi
check "a failed firewall check starts nothing" test "$(calls ' up ')" = 0
check "a failed firewall check stops nothing" test "$(calls ' down')" = 0
if restart_app files "$restart_decl"; then check "an app the persona does not run is refused" false; fi
check "an app the persona does not run starts nothing" test "$(calls 'docker')" = 0
if restart_app 'x;y' "$restart_decl"; then check "an invalid app name is refused" false; fi
check "an invalid app name touches nothing" test "$(calls 'docker')" = 0
if printf '%b' "$restart_decl" | "$root/scripts/persona-hermes.sh" restart > /dev/null 2>&1; then
  check "restart needs an app" false
fi
if printf '%b' "$restart_decl" | "$root/scripts/persona-hermes.sh" up hermes > /dev/null 2>&1; then
  check "other verbs take no app" false
fi
if restart_app hermes 'PERSONA_ID=alpha\nPERSONA_APPS=\n'; then check "a disabled persona cannot be restarted" false; fi
check "a disabled persona restart touches no container" test "$(calls ' up ')" = 0
rm -f "$root/scripts/firewall-fail-once"

check "disabling an app removes only its container" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\n'
check "the disabled app is removed as an orphan" grep -q -- 'up --build --detach --remove-orphans hermes$' "$log"

# #603: the capability selection reaches this persona's build and survives every
# network command.
selected='PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\nPERSONA_INTERNET=false\nPERSONA_CAPABILITIES=finance-calc,owl-retirement\n'
check "a capability selection reconciles" launch reconcile "$selected"
check "the selection reaches the build" grep -qx 'capabilities=finance-calc,owl-retirement' "$log"
check "only this persona's project is rebuilt" test "$(calls 'haven-persona-')" = "$(calls 'haven-persona-alpha')"
check "only the Hermes build reads the selection" \
  test "$(grep -l PERSONA_CAPABILITIES "$root"/persona-apps/*/compose.yml)" = "$root/persona-apps/hermes/compose.yml"
for verb in internet-on:true internet-off:false lan-only:lan tailscale-only:tailscale; do
  check "${verb%:*} rewrites the declaration" launch "${verb%:*}" "$selected"
  check "${verb%:*} keeps the selection" test "$(cat "$scratch/out")" = \
    "$(printf 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\nPERSONA_INTERNET=%s\nPERSONA_CAPABILITIES=finance-calc,owl-retirement' "${verb#*:}")"
done
check "a network command keeps the owner" launch lan-only "${selected}PERSONA_OWNER=11111111-0000-4000-8000-000000000000\n"
check "the owner line stays last" test "$(tail -n 1 "$scratch/out")" = PERSONA_OWNER=11111111-0000-4000-8000-000000000000
check "removing the selection reconciles" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\n'
check "removing it builds without capabilities" grep -qx 'capabilities=' "$log"
check "a declaration without the line stays three lines" launch lan-only 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\n'
check "no empty capability line is written" test "$(grep -c CAPABILITIES "$scratch/out" || true)" = 0

# #604: a failed build leaves the running containers alone.
touch "$scratch/build-fails"
if launch reconcile "$selected"; then check "a failed build is reported" false; fi
check "a failed build stops and removes nothing" test "$(calls ' down\| stop \| rm ')" = 0
rm -- "$scratch/build-fails"

check "FileBrowser keeps its reserved route" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,files\n'
check "the firewall reserves the address from the persona UID" grep -qx 'firewall haven-persona-alpha true 995 2:8080 4:8501' "$log"
# FileBrowser admin password (#428): the launcher mounts the rendered config only
# when provisioning created it as a regular file, and the checker verifies its
# owner and mode. A namespace root cannot create a 995-owned file, so the owner
# check is the negative here; the positive case is in test-persona-app-check.py.
export STUB_DATA="$scratch/data"
mkdir -p "$STUB_DATA/alpha_data/.secrets"
chmod 700 "$STUB_DATA/alpha_data/.secrets"
files='PERSONA_ID=alpha\nPERSONA_APPS=hermes,files\n'
# #695: the files app gets this persona's name and the sign-in's public key, and
# its account is made ready before it starts.
check "the files app launches" launch reconcile "$files"
check "the account step runs for this persona, before the start" \
  test "$(first_line "^account start $STUB_DATA alpha$")" -lt "$(first_line ' up ')"
check "the persona name and the public key reach Compose" \
  grep -qx 'files-of=alpha key=-----BEGIN PUBLIC KEY-----' "$log"
touch "$root/scripts/account-fails"
for verb in reconcile up; do
  if launch "$verb" "$files"; then check "a failed account step is reported ($verb)" false; fi
  check "a failed account step starts the other apps only ($verb)" \
    grep -q -- 'up --build --detach --remove-orphans hermes$' "$log"
done
if launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=files\n'; then check "a failed account step alone is reported" false; fi
check "with only the files app held back, nothing is started" test "$(calls ' up ')" = 0
if restart_app files "$files"; then check "a failed account step stops the restart" false; fi
check "a failed account step restarts nothing" test "$(calls ' up ')" = 0
check "restarting another app skips the account step" restart_app hermes "$files"
check "no account step for another app" test "$(calls '^account')" = 0
rm "$root/scripts/account-fails"
for bad in missing not-a-key link; do
  case "$bad" in
    missing) HAVEN_FILES_KEY_FILE="$scratch/none" ;;
    not-a-key) printf 'nothing\n' > "$scratch/bad.pub"; HAVEN_FILES_KEY_FILE="$scratch/bad.pub" ;;
    link) ln -s "$scratch/files.pub" "$scratch/link.pub"; HAVEN_FILES_KEY_FILE="$scratch/link.pub" ;;
  esac
  if launch reconcile "$files"; then check "a $bad sign-in key is reported" false; fi
  check "a $bad sign-in key leaves the files app alone" test "$(calls '^account')" = 0
  check "a $bad sign-in key starts the other apps" grep -q -- 'up --build --detach --remove-orphans hermes$' "$log"
done
check "stopping a persona needs no sign-in key" launch down "$files"
export HAVEN_FILES_KEY_FILE="$scratch/files.pub"
unset STUB_DATA
# Agent Canvas (#564): the generic secret-file convention passes .secrets/<app>-env
# as PERSONA_<APP>_ENV for any enabled app, with no Canvas-only launcher path.
export STUB_DATA="$scratch/data"
mkdir -p "$STUB_DATA/alpha_data/.secrets"
canvas='PERSONA_ID=alpha\nPERSONA_APPS=canvas,files\n'
printf "OH_SECRET_KEY='synthetic-canvas-secret'\n" > "$STUB_DATA/alpha_data/.secrets/canvas-env"
chmod 400 "$STUB_DATA/alpha_data/.secrets/canvas-env"
if launch reconcile "$canvas"; then check "a Canvas env file with the wrong owner is refused" false; fi
check "the Canvas env file reaches the app check (generic secret rule)" \
  grep -q 'app canvas secret config has unsafe ownership or mode' "$scratch/out"
# Arguments are passed to the child shell.
check "the Canvas refusal prints no secret value or path" \
  bash -c '! grep -Eq "synthetic|\.secrets|OH_SECRET" "$1"' _ "$scratch/out"
check "a refused Canvas env file starts nothing" test "$(calls ' up ')" = 0
check "a refused Canvas env file never reaches the firewall" test "$(calls '^firewall ')" = 0
mv "$STUB_DATA/alpha_data/.secrets/canvas-env" "$scratch/real-canvas-env"
ln -s "$scratch/real-canvas-env" "$STUB_DATA/alpha_data/.secrets/canvas-env"
if launch reconcile "$canvas"; then check "a symlinked Canvas env file is refused" false; fi
check "a symlinked Canvas env file is refused" grep -q 'canvas secret file is not a regular file' "$scratch/out"
check "a symlinked Canvas env file touches no container" test "$(calls 'docker')" = 0
rm "$STUB_DATA/alpha_data/.secrets/canvas-env"
# A disabled app's leftover env file is not passed to other apps' launches.
check "an unselected Canvas env file does not matter" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=files\n'
unset STUB_DATA
# Mapped owner (#587): under userns-remap the provisioner chowns rendered files to
# uid + base, so the launcher must hand the checker the one validated offset. A
# namespace root cannot create a mapped-owner file, so a recording python3 shim
# proves the offset reaches the real checker; the owner arithmetic itself is
# tested in test-persona-app-check.py. The unmapped owner is refused when remapped.
mkdir "$scratch/shim"
real_python="$(command -v python3)"
cat > "$scratch/shim/python3" <<SHIM
#!/usr/bin/env bash
if [[ "\$*" == *persona-app-check.py* && "\$#" == 8 ]]; then printf 'checker-base %s\n' "\${8}" >> "$log"; fi
exec "$real_python" "\$@"
SHIM
chmod +x "$scratch/shim/python3"
export STUB_DATA="$scratch/data"
mkdir -p "$STUB_DATA/alpha_data/.secrets"
both='PERSONA_ID=alpha\nPERSONA_APPS=canvas,files\n'
printf "OH_SECRET_KEY='synthetic-canvas-secret'\n" > "$STUB_DATA/alpha_data/.secrets/canvas-env"
chmod 400 "$STUB_DATA/alpha_data/.secrets/canvas-env"
offset_launch() { # <offset> <declaration>
  : > "$log"
  printf '%b' "$2" | env PATH="$scratch/shim:$PATH" HAVEN_USERNS_BASE="$1" \
    "$root/scripts/persona-hermes.sh" up > "$scratch/out" 2>&1
}
if offset_launch 196608 "$both"; then check "an unmapped owner is refused when remapped" false; fi
check "the unmapped owner of the canvas file is refused when remapped" \
  grep -q 'secret config has unsafe ownership or mode' "$scratch/out"
check "the checker receives the validated offset" grep -qx 'checker-base 196608' "$log"
check "a refused owner under remap starts nothing" test "$(calls ' up ')" = 0
if offset_launch 0 "$both"; then check "an owner outside the offset is refused when rootful" false; fi
check "the rootful offset reaches the checker as 0" grep -qx 'checker-base 0' "$log"
for bad in 65535 abc 4294901760 -1; do
  if offset_launch "$bad" "$both"; then check "an invalid offset $bad is refused" false; fi
  check "an invalid offset $bad never reaches the checker" test "$(calls '^checker-base')" = 0
  check "an invalid offset $bad names the offset" grep -q 'not a valid mapped-ID offset' "$scratch/out"
done
rm -f "$STUB_DATA/alpha_data/.secrets/canvas-env"
unset STUB_DATA
canvas_ip() { printf '10.231.%s.%s' "$(( 64 + (995 * 16 + 5) / 256 ))" "$(( (995 * 16 + 5) % 256 ))"; }
check "other apps launch once the Canvas env file is gone" \
  launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=files,hermes\n'
check "Canvas has slot 5 on the same /28 derivation as every app" \
  test "$(python3 -IB "$root/scripts/persona-app-check.py" --routes canvas 995)" = "canvas canvas 5 $(canvas_ip) 8000"
# UID 995 owns the /28 at offset 995*16 in the persona route range.
route_ip() { printf '10.231.%s.%s' "$(( 64 + (995 * 16 + $1) / 256 ))" "$(( (995 * 16 + $1) % 256 ))"; }
files_ip="$(route_ip 2)" sample_ip="$(route_ip 3)" hermes_ip="$(route_ip 4)"
check "the FileBrowser hostname is unchanged" \
  grep -qx "Caddy route: import persona_files_signed alpha files $files_ip 8080" "$scratch/out"
check "a second reviewed route reconciles without core changes" \
  launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,sample-web,files\n'
check "each declared route reaches the firewall in slot order" \
  grep -qx 'firewall haven-persona-alpha true 995 2:8080 3:8000 4:8501' "$log"
check "each declared route prints its Caddy import" \
  test "$(grep -c '^Caddy route: ' "$scratch/out")" = 3
check "sample-web is routed by its host label" \
  grep -qx "Caddy route: import persona_app alpha sample $sample_ip 8000" "$scratch/out"
check "Hermes routes only its WebUI port" \
  grep -qx "Caddy route: import persona_app alpha hermes $hermes_ip 8501" "$scratch/out"
check "apps without a route reserve nothing" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=notes\n'
check "a persona without routes keeps a dynamic network" grep -qx 'firewall haven-persona-alpha true' "$log"
check "a persona without routes prints no Caddy import" test "$(grep -c '^Caddy route: ' "$scratch/out")" = 0
printf '10.231.%s.%s\n' 0 2 > "$root/scripts/firewall-ip"
if launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,files\n'; then check "an unexpected reserved address is refused" false; fi
check "an unexpected reserved address starts nothing" test "$(calls ' up ')" = 0
rm "$root/scripts/firewall-ip"
printf 'host=notes slot=2 port=9000\n' > "$root/persona-apps/notes/route"
if launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=files,notes\n'; then check "two apps cannot share a route address" false; fi
check "a conflicting route is refused before the firewall" test "$(calls '^firewall ')" = 0
rm "$root/persona-apps/notes/route"

printf 'privileged: true\n' >> "$root/persona-apps/notes/compose.yml"
if launch reconcile "$second"; then check "an unsafe definition is refused" false; fi
check "an unsafe definition is refused before the firewall" test "$(calls '^firewall ')" = 0
check "an unsafe definition starts nothing" test "$(calls ' up ')" = 0
sed -i '/privileged/d' "$root/persona-apps/notes/compose.yml"

check "a disabled persona reconciles by stopping its containers" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=\n'
check "disabled persona containers are stopped and removed" grep -q ' rm abc123$' "$log"
check "disabling never touches the firewall" test "$(calls '^firewall ')" = 0
if launch up 'PERSONA_ID=alpha\nPERSONA_APPS=\n'; then check "a disabled persona cannot be started" false; fi

# Deployment reconcile: every declaration, isolated failures, safe inputs.
decl="$scratch/personas"
export HAVEN_PERSONA_DECLARATIONS="$decl"
check "no declaration directory is a no-op" "$root/scripts/persona-reconcile.sh"
mkdir -m 0755 "$decl"
printf 'PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\n' > "$decl/alpha.env"
printf 'PERSONA_ID=other\nPERSONA_APPS=hermes\n' > "$decl/beta.env"
printf 'PERSONA_ID=gamma\nPERSONA_APPS=hermes\n' > "$decl/gamma.env"
chmod 0644 "$decl/"*.env
: > "$log"
if "$root/scripts/persona-reconcile.sh" > "$scratch/out" 2>&1; then check "a mismatched declaration fails deployment" false; fi
check "valid personas still reconcile" grep -qx 'persona gamma: reconciled' "$scratch/out"
check "the mismatched persona is named" grep -q 'persona beta: file name does not match PERSONA_ID' "$scratch/out"
check "the mismatched declaration is never provisioned" test "$(calls 'project-name haven-persona-other')" = 0
check "storage is provisioned before reconcile" grep -qx 'provision --declaration' "$log"
rm "$decl/beta.env"
chmod 0664 "$decl/gamma.env"
if "$root/scripts/persona-reconcile.sh" > "$scratch/out" 2>&1; then check "a group-writable declaration is refused" false; fi
check "a group-writable declaration is named" grep -q 'persona gamma: declaration must be a root-controlled regular file' "$scratch/out"
chmod 0644 "$decl/gamma.env"
check "root-controlled declarations reconcile" "$root/scripts/persona-reconcile.sh"
# #695: a route file from an earlier release is rewritten by the deploy, once.
printf '#!/usr/bin/env bash\necho routes >> "$(dirname "$0")/calls.log"\nexit "$(cat "$(dirname "$0")/routes-rc" 2>/dev/null || echo 0)"\n' \
  > "$root/scripts/persona-routes.sh"
chmod +x "$root/scripts/persona-routes.sh"
mkdir -p "$scratch/data/caddy/persona-files"
printf 'HAVEN_DATA_DIR=%s\n' "$scratch/data" > "$scratch/stack.env"
printf 'import persona_files_signed alpha files 10.231.0.2 8080\nimport persona_app alpha notes 10.231.0.3 80\n' \
  > "$scratch/data/caddy/persona-files/alpha.caddy"
: > "$log"
check "current routes are left alone" env HAVEN_ENV_FILE="$scratch/stack.env" "$root/scripts/persona-reconcile.sh"
check "current routes are not rewritten" test "$(calls '^routes$')" = 0
for old in 'import persona_app alpha files 10.231.0.2 8080' 'import persona_files alpha 10.231.0.2'; do
  printf '%s\n' "$old" > "$scratch/data/caddy/persona-files/alpha.caddy"
  : > "$log"
  check "a deploy rewrites an old file browser route ($old)" \
    env HAVEN_ENV_FILE="$scratch/stack.env" "$root/scripts/persona-reconcile.sh"
  check "the routes script ran once" test "$(calls '^routes$')" = 1
done
echo 1 > "$root/scripts/routes-rc"
if env HAVEN_ENV_FILE="$scratch/stack.env" "$root/scripts/persona-reconcile.sh" > /dev/null 2>&1; then
  check "a route that cannot be rewritten fails the deploy" false
fi
rm "$root/scripts/routes-rc" "$scratch/data/caddy/persona-files/alpha.caddy"
# A console change holding the shared apply lock makes deployment wait.
exec {held}>/run/haven-persona-apply.lock
flock -x "$held"
if timeout 2 "$root/scripts/persona-reconcile.sh" > /dev/null 2>&1; then
  check "reconcile waits for the shared apply lock" false
fi
exec {held}>&-
check "reconcile runs once the apply lock is free" "$root/scripts/persona-reconcile.sh"
chmod 0775 "$decl"
if "$root/scripts/persona-reconcile.sh" > /dev/null 2>&1; then check "a writable declaration directory is refused" false; fi

# #567: the four network settings reach the firewall as declared; old declarations keep theirs.
for word in lan tailscale false; do
  check "a $word declaration passes $word to the firewall" \
    launch reconcile "PERSONA_ID=alpha\\nPERSONA_APPS=hermes\\nPERSONA_INTERNET=$word\\n"
  check "the firewall is called with $word" test "$(calls "^firewall haven-persona-alpha $word 995 ")" = 1
done
check "a declaration without a setting stays Internet" launch reconcile "$second"
check "the firewall is called with true" test "$(calls '^firewall haven-persona-alpha true 995 ')" = 1
if launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=both\n'; then
  check "an invalid network setting is refused" false
fi
for verb in lan-only:lan tailscale-only:tailscale internet-off:false internet-on:true; do
  check "the ${verb%%:*} verb writes PERSONA_INTERNET=${verb##*:}" \
    test "$(printf 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\n' | "$root/scripts/persona-hermes.sh" "${verb%%:*}" | tail -1)" = "PERSONA_INTERNET=${verb##*:}"
done

# #631: the Matrix layer follows the root-only record, and only for that persona.
export HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$scratch/matrix"
mkdir -p "$HAVEN_MATRIX_STATE"
record="$HAVEN_MATRIX_STATE/profiles.json"
overlay="--file $root/persona-apps/hermes/matrix.yml"
matrix='PERSONA_ID=alpha\nPERSONA_APPS=hermes,notes\n'
account() { # <persona>
  printf '{"version":1,"accounts":{"bot":{"persona":"%s","profile":"default","room":"!r:example.invalid"}}}' "$1" > "$record"
  chmod 600 "$record"
}
plain_up="$root/persona-apps/notes/compose.yml up --build --detach"
check "no record builds as before" launch reconcile "$matrix"
check "no record adds nothing" grep -q -- "$plain_up" "$log"
check "a good record never asks about images" test "$(calls 'image inspect')" = 0
account beta
check "another persona's account reconciles" launch reconcile "$matrix"
check "another persona's account changes nothing" test "$(calls 'matrix.yml')" = 0
account alpha
for verb in up reconcile; do
  check "$verb with an account" launch "$verb" "$matrix"
  check "$verb builds with the Matrix layer" grep -q -- "$overlay up --build " "$log"
done
check "restart with an account" restart_app hermes "$matrix"
check "restart uses the Matrix image and does not build" \
  grep -q -- "$overlay up --detach --no-deps --force-recreate hermes$" "$log"
check "a persona without Hermes reconciles" launch reconcile 'PERSONA_ID=alpha\nPERSONA_APPS=notes\n'
check "no layer without Hermes" test "$(calls 'matrix.yml')" = 0
check "the overlay gives the image its own name" grep -qF -- '}-hermes-matrix' "$root/persona-apps/hermes/matrix.yml"
check "the overlay builds with the layer" grep -qx '        HAVEN_MATRIX: "on"' "$root/persona-apps/hermes/matrix.yml"
check "the plain definition never names the layer" test "$(grep -c MATRIX "$root/persona-apps/hermes/compose.yml" || true)" = 0
account beta
check "a removed account reconciles" launch reconcile "$matrix"
check "a removed account builds without the layer" test "$(calls 'matrix.yml')" = 0
bad_record() { # <label>
  rm -f "$scratch/matrix-image"
  check "$1: an unaffected persona still reconciles" launch reconcile "$matrix"
  check "$1: it stays without the layer" test "$(calls 'matrix.yml')" = 0
  check "$1: warned" grep -q 'Matrix record is unreadable or unsafe; persona alpha is built without' "$scratch/out"
  touch "$scratch/matrix-image"
  check "$1: a persona with a Matrix image still reconciles" launch reconcile "$matrix"
  check "$1: it keeps the layer" grep -q -- "$overlay up --build " "$log"
  check "$1: its image is looked up by its own name" grep -q 'image inspect haven-persona-alpha-hermes-matrix' "$log"
}
printf '{"version":1,"accounts":' > "$record"; bad_record "a corrupt record"
printf '{"version":2,"accounts":{}}' > "$record"; bad_record "an unknown version"
account alpha; chmod 660 "$record"; bad_record "a group-writable record"
rm "$record"; account alpha; mv "$record" "$scratch/real-record"; ln -s "$scratch/real-record" "$record"
bad_record "a linked record"
rm "$record"; mkdir "$record"; bad_record "a directory"
rmdir "$record"; rm -f "$scratch/matrix-image"; unset HAVEN_MATRIX_TEST HAVEN_MATRIX_STATE

check "the Matrix restart rules and probe" python3 -B "$scripts/test-persona-matrix-hermes.py"
check "the real firewall derives the same route addresses offline" \
  python3 -B "$scripts/test-persona-firewall.py"
check "the Caddy route files are regenerated from the reviewed routes" \
  bash "$scripts/test-persona-routes.sh"

printf 'All %d persona launcher checks passed.\n' "$pass"
