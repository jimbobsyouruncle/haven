#!/usr/bin/env python3
"""Offline checks for persona app declarations (scripts/persona-app-check.py).

Runs the checker from a scratch copy of the reviewed definitions plus one
synthetic second app, feeding Compose-shaped JSON. No Docker is required.
"""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parent.parent
UID = GID = "995"
NETWORK = "haven-persona-alpha"
# Reserved companion address for UID 995, derived as the launcher does.
FILES_IP = ".".join(map(str, (10, 231, (995 * 8 + 2) // 256, (995 * 8 + 2) % 256)))
OTHER_IP = ".".join(map(str, (10, 231, 0, 2)))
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
            "entrypoint": None, **service}


def configs(root, data):
    apps = root / "persona-apps"
    hermes = hardened(
        build={"context": str(root / "hermes"), "dockerfile": "Dockerfile",
               "args": {"HAVEN_UID": UID, "HAVEN_GID": GID}},
        networks={"persona": None},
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
        networks={"persona": None},
        volumes=[bind(data / "projects", "/shared", read_only=True)])
    return {"hermes": hermes, "files": files, "notes": notes, "sample-web": sample}


def document(services):
    return {"name": NETWORK, "services": services,
            "networks": {"persona": {"name": NETWORK, "external": True}}}


def main():
    failures = 0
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

        def run(apps, config, files_ip=""):
            return subprocess.run(
                [sys.executable, "-IB", str(root / "scripts/persona-app-check.py"),
                 apps, UID, GID, str(data), NETWORK, files_ip],
                input=json.dumps(config), capture_output=True, text=True)

        def expect(label, ok, apps, config, files_ip=""):
            nonlocal failures
            result = run(apps, config, files_ip)
            leaked = str(data) in result.stderr or "docker.sock" in result.stderr
            if (result.returncode == 0) == ok and not leaked:
                print(f"PASS: {label}")
            else:
                failures += 1
                print(f"FAIL: {label}: rc={result.returncode} {result.stderr.strip()}")

        pair = {name: services[name] for name in ("hermes", "files")}
        expect("existing Hermes + FileBrowser pair is accepted", True,
               "hermes,files", document(pair), FILES_IP)
        expect("Hermes alone is accepted", True, "hermes", document({"hermes": services["hermes"]}))
        second = {name: services[name] for name in ("hermes", "notes")}
        expect("a second compatible app is accepted without core changes", True,
               "hermes,notes", document(second))
        expect("three apps share the persona", True, "hermes,files,notes",
               document({name: services[name] for name in ("hermes", "files", "notes")}),
               FILES_IP)
        committed = {name: services[name] for name in ("hermes", "files", "sample-web")}
        expect("the committed sample-web app joins Hermes and FileBrowser", True,
               "hermes,files,sample-web", document(committed), FILES_IP)
        reserved = copy.deepcopy(committed)
        reserved["sample-web"]["networks"] = {"persona": {"ipv4_address": FILES_IP}}
        expect("sample-web cannot take the FileBrowser ingress address", False,
               "hermes,files,sample-web", document(reserved), FILES_IP)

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
        expect("FileBrowser must use its reserved address", False, "hermes,files",
               document(pair), OTHER_IP)
    print("---")
    if failures:
        print(f"FAILURES: {failures}")
        return 1
    print("All persona app declaration checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
