#!/usr/bin/env python3
"""Offline checks for persona app declarations (scripts/persona-app-check.py).

Runs the checker from a scratch copy of the reviewed definitions plus one
synthetic second app, feeding Compose-shaped JSON. No Docker is required.
"""
import copy
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parent.parent
UID = GID = "995"
NETWORK = "haven-persona-alpha"


def route_ip(slot, uid=995):
    """Reserved route address: slot SLOT in the UID's /28 of the route range."""
    offset = uid * 16 + slot
    return ".".join(map(str, (10, 231, 64 + offset // 256, offset % 256)))


FILES_IP, SAMPLE_IP, HERMES_IP, CANVAS_IP = route_ip(2), route_ip(3), route_ip(4), route_ip(5)
# FileBrowser's address under the former /29 layout, and another UID's address.
LEGACY_IP = ".".join(map(str, (10, 231, (995 * 8 + 2) // 256, (995 * 8 + 2) % 256)))
OTHER_IP = route_ip(2, uid=994)
DIGEST = "example.invalid/notes:1@sha256:" + "a" * 64
SAMPLE = """# A synthetic owner-selected app. Paths are relative to persona-apps/.
services:
  notes:
    image: %s
    user: "${PERSONA_UID}:${PERSONA_GID}"
    security_opt: [no-new-privileges:true]
    cap_drop: [ALL]
    restart: "no"
    networks: [persona]
    volumes:
      - {type: bind, source: "${PERSONA_DATA_DIR}/notes", target: /data, bind: {create_host_path: false}}
      - {type: bind, source: "${PERSONA_DATA_DIR}/projects", target: /shared, bind: {create_host_path: false}}
networks:
  persona: {external: true, name: "${PERSONA_NETWORK}"}
""" % DIGEST


def bind(source, target, **extra):
    return {"type": "bind", "source": str(source), "target": target,
            "bind": {"create_host_path": False}, **extra}


def hardened(**service):
    return {"user": f"{UID}:{GID}", "security_opt": ["no-new-privileges:true"],
            "cap_drop": ["ALL"], "restart": "no", "command": None,
            "entrypoint": None,
            "logging": {"driver": "local", "options": {"max-size": "10m", "max-file": "3"}},
            "ulimits": {"core": {"soft": 0, "hard": 0}}, **service}


def configs(root, data):
    apps = root / "persona-apps"
    hermes = hardened(
        build={"context": str(root / "hermes"), "dockerfile": "Dockerfile",
               "args": {"HAVEN_UID": UID, "HAVEN_GID": GID}},
        networks={"persona": {"ipv4_address": HERMES_IP}}, expose=["8501"],
        environment={"HERMES_WEBUI_SKIP_ONBOARDING": "1"},
        volumes=[bind(data / "persona", "/root/.hermes"),
                 bind(data / "projects", "/root/workspace")])
    files = hardened(
        image="ghcr.io/gtsteffaniak/filebrowser:2.1.0-stable@sha256:" + "b" * 64,
        mem_limit="268435456", environment={"FILEBROWSER_CONFIG": "/etc/haven-filebrowser.yaml"},
        healthcheck={"test": ["CMD", "curl", "-f", "http://127.0.0.1:8080/health"]},
        networks={"persona": {"ipv4_address": FILES_IP}},
        volumes=[bind(data / "projects", "/folder"), bind(data / "files", "/home/filebrowser/data"),
                 bind(apps / "files/filebrowser.yaml", "/etc/haven-filebrowser.yaml", read_only=True)])
    notes = hardened(image=DIGEST, networks={"persona": None},
                     volumes=[bind(data / "notes", "/data"), bind(data / "projects", "/shared")])
    # The committed synthetic WebUI, shaped as `docker compose config` emits it.
    sample = hardened(
        image="python:3.12.16-alpine@sha256:" + "c" * 64, read_only=True,
        mem_limit="67108864", pids_limit=32, expose=["8000"],
        environment={"PYTHONDONTWRITEBYTECODE": "1"},
        command=["python", "-m", "http.server", "8000", "--directory", "/shared"],
        networks={"persona": {"ipv4_address": SAMPLE_IP}},
        volumes=[bind(data / "projects", "/shared", read_only=True)])
    # The committed Agent Canvas app, shaped as `docker compose config` emits it.
    canvas = hardened(
        image="ghcr.io/openhands/agent-canvas@sha256:" + "d" * 64, platform="linux/arm64", init=True,
        mem_limit="2147483648", cpus=2.0, pids_limit=512, expose=["8000"],
        entrypoint=["/bin/sh", "-c", "set -eu; . /run/haven-canvas/env; export OH_SECRET_KEY; "
                    "exec /opt/agent-canvas/entrypoint.sh"],
        environment={"HOME": "/persona", "OH_PERSISTENCE_DIR": "/persona/.openhands"},
        networks={"persona": {"ipv4_address": CANVAS_IP}},
        volumes=[bind(data / "canvas", "/persona"), bind(data / "canvas", "/home/openhands/.openhands"),
                 bind(data / "projects", "/projects"),
                 bind(data / ".secrets/canvas-env", "/run/haven-canvas/env", read_only=True)])
    return {"hermes": hermes, "files": files, "notes": notes, "sample-web": sample, "canvas": canvas}


def document(services):
    return {"name": NETWORK, "services": services,
            "networks": {"persona": {"name": NETWORK, "external": True}}}


def committed_definitions():
    """The reviewed persona Hermes skips the first-run wizard and no reviewed
    app or the Hermes image opens the WebUI's local-only gate. Returns failures."""
    failures = 0
    hermes = (REPO / "persona-apps/hermes/compose.yml").read_text()
    sources = [*sorted((REPO / "persona-apps").glob("*/compose.yml")), REPO / "hermes/Dockerfile"]
    checks = [("persona Hermes sets HERMES_WEBUI_SKIP_ONBOARDING=1",
               re.search(r'^      HERMES_WEBUI_SKIP_ONBOARDING: "1"$', hermes, re.M))]
    for path in sources:
        code = [line for line in path.read_text().splitlines()
                if not line.lstrip().startswith("#")]
        for name in ("HERMES_WEBUI_ONBOARDING_OPEN", "HERMES_WEBUI_TRUST_FORWARDED_FOR"):
            checks.append((f"{path.relative_to(REPO)} never sets {name}",
                           not any(name in line for line in code)))
    # #398: every reviewed app bounds its container logs and disables core dumps.
    for path in sorted((REPO / "persona-apps").glob("*/compose.yml")):
        text = path.read_text()
        checks.append((f"{path.relative_to(REPO)} bounds its logs (local driver, size and file limits)",
                       re.search(r'^    logging: \{driver: local, options: \{max-size: 10m, max-file: "3"\}\}$',
                                 text, re.M)))
        checks.append((f"{path.relative_to(REPO)} sets ulimits core 0",
                       re.search(r"^    ulimits: \{core: 0\}$", text, re.M)))
    for label, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
        failures += not ok
    return failures


def mapped_owner_checks(module, private_dir, config, env_file, expect):
    """#587: under userns-remap the provisioner chowns the rendered files to
    uid + base. Exactly that owner passes; the unmapped, another mapped or a
    range-edge owner never does, for FileBrowser and Canvas alike, and the mode
    and link rules still apply. base 0 is the rootful case."""
    import os
    from unittest import mock

    real, base, bad = Path.lstat, 196608, []
    owner = {}

    def fake(self, **_):
        result = real(self)
        uid, gid = (0, 0) if self == private_dir else owner["ids"]
        return os.stat_result((result.st_mode, result.st_ino, result.st_dev, result.st_nlink,
                               uid, gid, result.st_size, result.st_atime,
                               result.st_mtime, result.st_ctime))

    def attempt(app, source, ids, offset):
        owner["ids"] = ids
        try:
            with mock.patch.object(Path, "lstat", fake):
                module.check_volume(app, bind(source, "/x", read_only=True),
                                    private_dir.parent, UID, GID, offset)
            return None
        except module.Rejected as error:
            return str(error)

    u, g = int(UID), int(GID)
    for app, source in (("files", config), ("canvas", env_file)):
        cases = (
            ("accepts the mapped owner", True, (u + base, g + base), base),
            ("refuses the unmapped owner when remapped", False, (u, g), base),
            ("refuses a different mapped uid", False, (u + base + 1, g + base), base),
            ("refuses a different mapped gid", False, (u + base, g + base + 1), base),
            ("refuses a mapped uid with an unmapped gid", False, (u + base, g), base),
            ("refuses the mapped owner on a rootful runtime", False, (u + base, g + base), 0),
            ("accepts the unmapped owner on a rootful runtime", True, (u, g), 0),
        )
        for label, ok, ids, offset in cases:
            got = attempt(app, source, ids, offset)
            expect(f"{app} secret {label}", ok, got)
        source.chmod(0o440)
        expect(f"{app} secret with a wrong mode is still refused when remapped", False,
               attempt(app, source, (u + base, g + base), base))
        source.chmod(0o400)
    # The command line requires a valid offset and never reads a missing one as 0.
    script = REPO / "scripts/persona-app-check.py"
    for label, extra, ok in (("a valid offset", ["196608"], True), ("zero", ["0"], True),
                             ("no offset", [], False), ("a below-range offset", ["65535"], False),
                             ("an above-range offset", ["4294901760"], False),
                             ("a non-decimal offset", ["0x30000"], False)):
        result = subprocess.run([sys.executable, "-IB", str(script), "hermes", UID, GID,
                                 "/srv/haven/alpha_data", NETWORK, *extra],
                                input="{}", capture_output=True, text=True)
        refused_offset = "offset" in result.stderr or "usage" in result.stderr
        expect(f"the checker command line takes {label}", ok, "refused" if refused_offset else None)


def rendered_config_checks():
    """The rendered FileBrowser config (#428) is mounted only when it is a
    read-only, regular, persona-owned 0400 file in a root-owned 0700 directory.
    The scratch files belong to this user, so lstat reports the owners the
    provisioner sets (root for the directory, the persona for the file)."""
    import importlib.util
    import os
    from unittest import mock

    spec = importlib.util.spec_from_file_location("persona_app_check", REPO / "scripts/persona-app-check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    failures = 0
    me = os.getuid()
    with tempfile.TemporaryDirectory() as scratch:
        data = Path(scratch) / "alpha_data"
        private_dir = data / ".secrets"
        private_dir.mkdir(parents=True, mode=0o700)
        private_dir.chmod(0o700)
        config = private_dir / "files-config.yaml"
        config.write_text("synthetic: config\n")
        config.chmod(0o400)
        real = Path.lstat

        owners = {"file": me, "dir": 0}

        def fake(self, **_):
            result = real(self)
            owner = owners["dir"] if self == private_dir else owners["file"]
            return os.stat_result((result.st_mode, result.st_ino, result.st_dev, result.st_nlink,
                                   owner, result.st_gid, result.st_size, result.st_atime,
                                   result.st_mtime, result.st_ctime))

        def attempt(app="files", read_only=True, source=config):
            try:
                with mock.patch.object(Path, "lstat", fake):
                    module.check_volume(app, bind(source, "/etc/haven-filebrowser.yaml",
                                                  read_only=read_only), data, str(me), str(me))
                return None
            except module.Rejected as error:
                return str(error)

        def expect(label, ok, got):
            nonlocal failures
            leaked = str(data) in (got or "") or "synthetic" in (got or "")
            good = (got is None) == ok and not leaked
            print(f"{'PASS' if good else 'FAIL'}: {label}" + ("" if good else f": {got}"))
            failures += not good

        expect("the rendered FileBrowser config is accepted read-only", True, attempt())
        expect("the rendered config must be read-only", False, attempt(read_only=False))
        expect("another app cannot mount the FileBrowser config", False, attempt(app="notes"))
        # Canvas (#564): the same rule covers <app>-env, for that app only.
        env_file = private_dir / "canvas-env"
        env_file.write_text("synthetic\n")
        env_file.chmod(0o400)
        expect("the rendered Canvas env file is accepted read-only", True,
               attempt(app="canvas", source=env_file))
        expect("the rendered Canvas env file must be read-only", False,
               attempt(app="canvas", read_only=False, source=env_file))
        expect("another app cannot mount the Canvas env file", False, attempt(app="files", source=env_file))
        expect("FileBrowser cannot mount its config under another kind of name", False,
               attempt(app="files", source=private_dir / "files-other"))
        # The whole committed Canvas definition, with the real secret-file rules.
        env_file.chmod(0o400)
        whole = configs(REPO, data)
        def persona_owned(self, **_):
            result = real(self)
            owner = 0 if self == private_dir else int(UID)
            return os.stat_result((result.st_mode, result.st_ino, result.st_dev, result.st_nlink,
                                   owner, 0 if self == private_dir else int(GID), result.st_size,
                                   result.st_atime, result.st_mtime, result.st_ctime))

        for apps in ("canvas,files", "hermes,canvas"):
            names = apps.split(",")
            try:
                with mock.patch.object(Path, "lstat", persona_owned):
                    module.check(document({name: whole[name] for name in names}), names,
                                 UID, GID, data, NETWORK)
                got = None
            except module.Rejected as error:
                got = str(error)
            expect(f"the committed Canvas app is accepted with {apps.replace('canvas,', '').replace(',canvas', '')}",
                   True, got)
        env_file.chmod(0o440)
        expect("a group-readable Canvas env file is refused", False, attempt(app="canvas", source=env_file))
        env_file.chmod(0o400)
        mapped_owner_checks(module, private_dir, config, env_file, expect)
        env_file.unlink()
        record = private_dir / "files-record"
        record.write_text("x\n")
        record.chmod(0o600)
        expect("the root-only record is never mountable", False, attempt(source=record))
        for mode in (0o440, 0o404, 0o600):
            config.chmod(mode)
            expect(f"a {mode:o} config is refused", False, attempt())
        config.chmod(0o400)
        link = private_dir / "link.yaml"
        link.symlink_to(config)
        expect("a symlinked config path is refused", False, attempt(source=link))
        config.rename(private_dir / "real.yaml")
        config.symlink_to(private_dir / "real.yaml")
        expect("a symlinked config is refused", False, attempt())
        config.unlink()
        expect("a missing config is refused", False, attempt())
        (private_dir / "real.yaml").rename(config)
        private_dir.chmod(0o750)
        expect("a group-readable private_dir directory is refused", False, attempt())
        private_dir.chmod(0o700)
        owners["file"] = me + 1
        expect("a config owned by another user is refused", False, attempt())
        owners["file"], owners["dir"] = me, me
        expect("a private_dir directory not owned by root is refused", False, attempt())
    return failures


def main():
    failures = committed_definitions() + rendered_config_checks()
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        (root / "scripts").mkdir()
        (root / "hermes").mkdir()
        shutil.copy(REPO / "scripts/persona-app-check.py", root / "scripts")
        shutil.copytree(REPO / "persona-apps", root / "persona-apps")
        (root / "persona-apps/notes").mkdir()
        (root / "persona-apps/notes/compose.yml").write_text(SAMPLE)
        data = Path("/srv/haven/alpha_data")
        services = configs(root, data)

        def run(apps, config, base="0"):
            return subprocess.run(
                [sys.executable, "-IB", str(root / "scripts/persona-app-check.py"),
                 apps, UID, GID, str(data), NETWORK, base],
                input=json.dumps(config), capture_output=True, text=True)

        def expect(label, ok, apps, config):
            nonlocal failures
            result = run(apps, config)
            leaked = str(data) in result.stderr or "docker.sock" in result.stderr
            if (result.returncode == 0) == ok and not leaked:
                print(f"PASS: {label}")
            else:
                failures += 1
                print(f"FAIL: {label}: rc={result.returncode} {result.stderr.strip()}")

        pair = {name: services[name] for name in ("hermes", "files")}
        expect("existing Hermes + FileBrowser pair is accepted", True,
               "hermes,files", document(pair))
        expect("Hermes alone is accepted", True, "hermes", document({"hermes": services["hermes"]}))
        second = {name: services[name] for name in ("hermes", "notes")}
        expect("a second compatible app is accepted without core changes", True,
               "hermes,notes", document(second))
        expect("three apps share the persona", True, "hermes,files,notes",
               document({name: services[name] for name in ("hermes", "files", "notes")}))
        committed = {name: services[name] for name in ("hermes", "files", "sample-web")}
        expect("the committed sample-web app joins Hermes and FileBrowser", True,
               "hermes,files,sample-web", document(committed))
        canvas_pair = {name: services[name] for name in ("canvas", "files")}
        # sysctls stay refused for every app: persona networks have IPv6 off already
        # (persona-firewall.py creates them with --ipv6=false and refuses EnableIPv6).
        for label, change in (
                ("Canvas cannot set sysctls", {"sysctls": {"net.ipv6.conf.all.disable_ipv6": "1"}}),
                ("Canvas must use its reserved address", {"networks": {"persona": None}}),
                ("Canvas cannot take the FileBrowser address", {"networks": {"persona": {"ipv4_address": FILES_IP}}}),
                ("Canvas cannot expose the Agent Server port", {"expose": ["8000", "18000"]}),
                ("Canvas cannot publish its UI port", {"ports": [{"target": 8000, "published": "8000"}]}),
                ("Canvas cannot mount the Docker socket in place of its env file",
                 {"volumes": canvas_pair["canvas"]["volumes"][:3]
                  + [bind("/var/run/docker.sock", "/var/run/docker.sock")]}),
                ("Canvas cannot mount another persona's canvas state",
                 {"volumes": canvas_pair["canvas"]["volumes"][:3]
                  + [bind("/srv/haven/beta_data/canvas", "/peer")]}),
                ("Canvas cannot mount the root-only settings key record",
                 {"volumes": canvas_pair["canvas"]["volumes"][:3]
                  + [bind(data / ".secrets/canvas-settings-key", "/key", read_only=True)]}),
                ("Canvas cannot run as root", {"user": "0:0"}),
                ("Canvas cannot be added with capabilities", {"cap_add": ["NET_ADMIN"]})):
            changed = copy.deepcopy(canvas_pair)
            changed["canvas"].update(change)
            expect(label, False, "canvas,files", document(changed))
        reserved = copy.deepcopy(committed)
        reserved["sample-web"]["networks"] = {"persona": {"ipv4_address": FILES_IP}}
        expect("sample-web cannot take the FileBrowser ingress address", False,
               "hermes,files,sample-web", document(reserved))
        unreserved = copy.deepcopy(committed)
        unreserved["sample-web"]["networks"] = {"persona": None}
        expect("a routed app must use its reserved address", False,
               "hermes,files,sample-web", document(unreserved))
        extra_port = copy.deepcopy(committed)
        extra_port["sample-web"]["expose"] = ["8000", "9000"]
        expect("a routed app exposes only its route port", False,
               "hermes,files,sample-web", document(extra_port))
        expect("sample-web is routed without FileBrowser", True, "hermes,sample-web",
               document({name: committed[name] for name in ("hermes", "sample-web")}))
        for label, change in (
                ("Hermes must use its reserved address", {"networks": {"persona": None}}),
                ("Hermes cannot take the FileBrowser address",
                 {"networks": {"persona": {"ipv4_address": FILES_IP}}}),
                ("Hermes cannot expose its gateway API port", {"expose": ["8501", "8642"]}),
                ("Hermes cannot publish its WebUI port",
                 {"ports": [{"target": 8501, "published": "8501"}]})):
            hermes = copy.deepcopy(pair)
            hermes["hermes"].update(change)
            expect(label, False, "hermes,files", document(hermes))

        def routes(apps, uid=UID):
            return subprocess.run(
                [sys.executable, "-IB", str(root / "scripts/persona-app-check.py"),
                 "--routes", apps, uid], capture_output=True, text=True)

        def expect_routes(label, apps, expected, uid=UID):
            """expected: the exact --routes output, or None for a refusal."""
            nonlocal failures
            result = routes(apps, uid)
            if (result.returncode != 0 if expected is None
                    else result.returncode == 0 and result.stdout == expected):
                print(f"PASS: {label}")
            else:
                failures += 1
                print(f"FAIL: {label}: rc={result.returncode} {result.stdout!r} {result.stderr.strip()}")

        expect_routes("only apps with a reviewed route get an address", "notes", "")
        expect_routes("Hermes routes only its WebUI on slot 4", "hermes,notes",
                      f"hermes hermes 4 {HERMES_IP} 8501\n")
        expect_routes("routes are listed in slot order", "sample-web,hermes,files",
                      f"files files 2 {FILES_IP} 8080\nsample-web sample 3 {SAMPLE_IP} 8000\n"
                      f"hermes hermes 4 {HERMES_IP} 8501\n")
        expect_routes("Canvas routes only its UI on slot 5", "canvas,files",
                      f"files files 2 {FILES_IP} 8080\ncanvas canvas 5 {CANVAS_IP} 8000\n")
        expect_routes("the Canvas address belongs to the persona's own /28", "canvas",
                      f"canvas canvas 5 {route_ip(5, 994)} 8000\n", uid="994")
        expect_routes("each UID owns a distinct /28", "files", f"files files 2 {OTHER_IP} 8080\n",
                      uid="994")
        expect_routes("the highest UID stays inside the route range", "files",
                      f"files files 2 {route_ip(2, 999)} 8080\n", uid="999")
        expect_routes("routes for an unreviewed app are refused", "hermes,ghost", None)
        route_file = root / "persona-apps/notes/route"
        for label, text in (
                ("a hyphenated route host is refused", "host=a-b slot=5 port=9000\n"),
                ("a gateway or network slot is refused", "host=notes slot=1 port=9000\n"),
                ("a Docker-assigned slot is refused", "host=notes slot=8 port=9000\n"),
                ("an out-of-range port is refused", "host=notes slot=5 port=70000\n"),
                ("a second port is refused", "host=notes slot=5 port=9000\nhost=notes slot=6 port=9001\n"),
                ("a route sharing an address is refused", "host=notes slot=2 port=9000\n"),
                ("a route sharing a hostname is refused", "host=files slot=5 port=9000\n"),
                ("a route taking the Hermes slot is refused", "host=notes slot=4 port=9000\n"),
                ("a route taking the Hermes host is refused", "host=hermes slot=5 port=9000\n")):
            route_file.write_text(text)
            expect_routes(label, "hermes,files,notes", None)
        route_file.write_text("host=notes slot=5 port=9000\n")
        expect_routes("a new app declares its route without core changes", "files,notes",
                      f"files files 2 {FILES_IP} 8080\nnotes notes 5 {route_ip(5)} 9000\n")
        routed = document(copy.deepcopy(second))
        expect("a routed app without its reserved address is refused", False, "hermes,notes", routed)
        routed["services"]["notes"]["networks"] = {"persona": {"ipv4_address": route_ip(5)}}
        expect("a routed app on its reserved address is accepted", True, "hermes,notes", routed)
        route_file.unlink()
        route_file.symlink_to(root / "persona-apps/files/route")
        expect_routes("a symlinked route is refused", "notes", None)
        route_file.unlink()

        def mutated(label, change, apps="hermes,notes", raw=None):
            config = document(copy.deepcopy(second))
            change(config["services"]["notes"], config)
            if raw is not None:
                (root / "persona-apps/notes/compose.yml").write_text(raw)
            expect(label, False, apps, config)
            (root / "persona-apps/notes/compose.yml").write_text(SAMPLE)

        def add_volume(volume):
            return lambda service, _: service["volumes"].append(volume)

        def set_key(key, value):
            return lambda service, _: service.__setitem__(key, value)

        for name in ("HERMES_WEBUI_ONBOARDING_OPEN", "HERMES_WEBUI_TRUST_FORWARDED_FOR"):
            for form, value in (("map", {name: "1"}), ("empty map", {name: ""}),
                                ("list", ["A=1", f"{name}=1"]), ("bare list", [name])):
                mutated(f"{name} in {form} form is rejected", set_key("environment", value))
            opened = copy.deepcopy(pair)
            opened["hermes"]["environment"][name] = "1"
            expect(f"Hermes cannot set {name}", False, "hermes,files", document(opened))
        mutated("a string environment is rejected", set_key("environment", "X=1"))
        listed = document(copy.deepcopy(second))
        listed["services"]["notes"]["environment"] = ["HERMES_WEBUI_SKIP_ONBOARDING=1", "TZ"]
        expect("a list environment without gate switches is accepted", True, "hermes,notes", listed)
        mutated("privileged mode is rejected", set_key("privileged", True))
        mutated("added capabilities are rejected", set_key("cap_add", ["NET_ADMIN"]))
        mutated("missing cap_drop ALL is rejected", set_key("cap_drop", []))
        mutated("supplementary groups are rejected", set_key("group_add", ["docker"]))
        mutated("host networking is rejected", set_key("network_mode", "host"))
        mutated("host PID namespace is rejected", set_key("pid", "host"))
        mutated("published ports are rejected", set_key("ports", [{"target": 80, "published": "80"}]))
        mutated("devices are rejected", set_key("devices", ["/dev/kvm:/dev/kvm"]))
        mutated("a fixed container name is rejected", set_key("container_name", "haven-proxy"))
        mutated("root user is rejected", set_key("user", "0:0"))
        mutated("operator restart policy is rejected", set_key("restart", "always"))
        mutated("unconfined seccomp is rejected",
                set_key("security_opt", ["no-new-privileges:true", "seccomp=unconfined"]))
        mutated("an unpinned image is rejected", set_key("image", "example.invalid/notes:latest"))
        mutated("a reserved ingress address is rejected for other apps",
                set_key("networks", {"persona": {"ipv4_address": FILES_IP}}))
        mutated("other networks are rejected", set_key("networks", {"persona": None, "haven": None}))
        mutated("the Docker socket is rejected",
                add_volume(bind("/var/run/docker.sock", "/var/run/docker.sock")))
        mutated("another persona's storage is rejected",
                add_volume(bind("/srv/haven/beta_data/projects", "/peer")))
        mutated("traversal out of persona storage is rejected",
                add_volume(bind(str(data) + "/notes/../../beta_data/notes", "/peer")))
        mutated("Hermes private state is not mounted by other apps",
                add_volume(bind(data / "persona", "/hermes")))
        mutated("the persona root itself is rejected", add_volume(bind(data, "/all")))
        mutated("host configuration is rejected even read-only",
                add_volume(bind("/etc/haven/stack.env", "/stack.env", read_only=True)))
        mutated("another app's settings are rejected",
                add_volume(bind(root / "persona-apps/files/filebrowser.yaml", "/x", read_only=True)))
        mutated("named volumes are rejected",
                add_volume({"type": "volume", "source": "notes", "target": "/v"}))
        mutated("host path creation is rejected",
                add_volume({"type": "bind", "source": str(data / "notes"), "target": "/d",
                            "bind": {"create_host_path": True}}))
        compact = document(copy.deepcopy(second))
        for volume in compact["services"]["notes"]["volumes"]:
            del volume["bind"]
        expect("Compose output that omits create_host_path: false is accepted", True,
               "hermes,notes", compact)
        mutated("bind propagation is rejected",
                add_volume(bind(data / "notes", "/d") | {"bind": {"create_host_path": False,
                                                                  "propagation": "rshared"}}))
        mutated("builds outside the checkout are rejected",
                set_key("build", {"context": "/etc", "dockerfile": "Dockerfile"}))
        mutated("build secrets are rejected",
                set_key("build", {"context": str(root / "hermes"), "ssh": ["default"]}))
        mutated("env_file in a definition is rejected", lambda *_: None,
                raw=SAMPLE.replace("    restart:", "    env_file: /etc/haven/stack.env\n    restart:"))
        mutated("include in a definition is rejected", lambda *_: None,
                raw="include: [/etc/haven/other.yml]\n" + SAMPLE)
        mutated("top-level volumes are rejected",
                lambda _, config: config.__setitem__("volumes", {"notes": {}}))
        mutated("a non-external network is rejected",
                lambda _, config: config["networks"]["persona"].__setitem__("external", False))
        mutated("an undeclared extra service is rejected",
                lambda _, config: config["services"].__setitem__("extra", copy.deepcopy(services["notes"])))
        mutated("an app without a reviewed definition is rejected", lambda *_: None,
                apps="hermes,notes,ghost")
        mutated("reserved directory names are rejected as apps", lambda *_: None,
                apps="hermes,notes,projects")
        mutated("duplicate apps are rejected", lambda *_: None, apps="hermes,notes,notes")
        for label, address in (("FileBrowser must use its reserved address", OTHER_IP),
                               ("FileBrowser cannot keep its former /29 address", LEGACY_IP)):
            moved = copy.deepcopy(pair)
            moved["files"]["networks"] = {"persona": {"ipv4_address": address}}
            expect(label, False, "hermes,files", document(moved))
    print("---")
    if failures:
        print(f"FAILURES: {failures}")
        return 1
    print("All persona app declaration checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
