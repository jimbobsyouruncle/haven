#!/usr/bin/env python3
"""Offline tests for the ADR-0013 rehearsal helpers (#535).

scripts/lib/rehearsal-firewall.py re-points Haven's real persona firewall at the
rehearsal daemon; scripts/lib/rehearsal-fscrypt.py makes a synthetic fscrypt
directory. Docker, iptables and the kernel are mocked. Run by CI.
"""
from ipaddress import IPv4Network, IPv4Address
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from unittest import mock

LIB = Path(__file__).with_name("lib")
failures = 0


def check(label, condition):
    global failures
    print(("PASS: " if condition else "FAIL: ") + label)
    failures += not condition


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


firewall = load("rehearsal_firewall", LIB / "rehearsal-firewall.py")
fscrypt = load("rehearsal_fscrypt", LIB / "rehearsal-fscrypt.py")
SOCKET = "/run/haven-rehearsal/docker.sock"

# ---- firewall helper ---------------------------------------------------------
check("the rehearsal route range and proxy address avoid every production address",
      not IPv4Network(firewall.ROUTE_RANGE).overlaps(IPv4Network("10.231.64.0/18"))
      and IPv4Address(firewall.PROXY_IP) != IPv4Address("10.231.32.2")
      and not IPv4Network(firewall.ROUTE_RANGE).overlaps(IPv4Network("172.28.250.0/24"))
      and not IPv4Network(firewall.ROUTE_RANGE).overlaps(IPv4Network("10.238.0.0/17")))
check("the proxy address is outside the persona route range",
      IPv4Address(firewall.PROXY_IP) not in IPv4Network(firewall.ROUTE_RANGE))

captured = {}


def fake_load():
    real = firewall.load.__wrapped__() if hasattr(firewall.load, "__wrapped__") else load_real()
    real.prepare = lambda name, internet, uid=None, routes=(): (captured.update(
        name=name, internet=internet, uid=uid, routes=routes, docker=real.DOCKER,
        proxy=real.PROXY_IP, range=real.ROUTE_RANGE) or [("10.239.64.67", "8000")])
    real.remove = lambda name: captured.update(removed=name) or ["network"]
    return real


def load_real():
    return load("persona_firewall_under_test", Path(__file__).with_name("persona-firewall.py"))


with mock.patch.object(firewall, "load", fake_load), \
        mock.patch.dict(os.environ, {"HAVEN_REHEARSAL_TEST": "1"}):
    firewall.main([SOCKET, "haven-persona-rehearsal-a", "true", "998", "3:8000"])
check("the real persona firewall is pointed at the rehearsal socket, never the production one",
      captured["docker"] == ("docker", "--host", "unix://" + SOCKET))
check("its proxy address and route range are the rehearsal analogues",
      captured["proxy"] == firewall.PROXY_IP and captured["range"] == IPv4Network(firewall.ROUTE_RANGE))
check("uid 998 gets a /28 inside the rehearsal range",
      IPv4Network((int(captured["range"].network_address) + 998 * 16, 28)).subnet_of(captured["range"]))
check("the arguments reach prepare unchanged",
      (captured["name"], captured["internet"], captured["uid"], captured["routes"])
      == ("haven-persona-rehearsal-a", True, 998, [(3, "8000")]))

for production in ("/var/run/docker.sock", "/run/docker.sock"):
    with mock.patch.object(firewall, "load", fake_load), mock.patch.dict(os.environ, {"HAVEN_REHEARSAL_TEST": "1"}):
        try:
            firewall.main([production, "haven-persona-rehearsal-a", "true"])
            refused = False
        except SystemExit:
            refused = True
    check(f"the production socket {production} is refused", refused)

with mock.patch.object(firewall, "load", fake_load), mock.patch.dict(os.environ, {"HAVEN_REHEARSAL_TEST": "1"}):
    firewall.main([SOCKET, "--remove", "haven-persona-rehearsal-a"])
check("--remove goes through the same re-pointed module", captured.get("removed") == "haven-persona-rehearsal-a")

for bad in (["haven-persona-x", "true"], [SOCKET, "bad name", "true"], [SOCKET, "haven-persona-x", "maybe"],
            [SOCKET, "haven-persona-x", "true", "12", "3:8000"], [SOCKET, "haven-persona-x", "true", "998", "9:8000"]):
    with mock.patch.object(firewall, "load", fake_load), mock.patch.dict(os.environ, {"HAVEN_REHEARSAL_TEST": "1"}):
        try:
            firewall.main(bad)
            refused = False
        except SystemExit as error:
            refused = bool(error.code)
    check(f"bad arguments are refused: {bad[1:3]}", refused)

result = subprocess.run([sys.executable, "-IB", str(LIB / "rehearsal-firewall.py"), SOCKET,
                         "haven-persona-rehearsal-a", "true"], capture_output=True, text=True,
                        env={k: v for k, v in os.environ.items() if k != "HAVEN_REHEARSAL_TEST"})
check("outside a separate network namespace it refuses to touch the host namespace",
      result.returncode != 0 and "host network namespace" in result.stderr)

# The real policy, unchanged: the chains and tags the rehearsal checks are the live ones.
real = load_real()
hooks, chains = real.policy("hpabc", "uplink0", ("10.0.0.0/8",), [("10.239.64.67", "8000")])
check("the live policy code is what the rehearsal runs (tagged hooks and chains)",
      set(chains) == {"hpabc-out", "hpabc-in"} and all("haven-persona" in rule for rule in hooks["INPUT"]))

# ---- fscrypt helper -----------------------------------------------------------
keys = fscrypt.keys
calls = []
state = {"policy": None, "present": False}


def fake_add(mount, key):
    calls.append("add")
    assert len(key) == keys.MASTER_KEY_BYTES
    state["present"] = True
    return "ab" * 16


def fake_set(path, identifier):
    state["policy"] = identifier


def forbidden(*args, **kwargs):
    raise AssertionError("production key material touched")


with tempfile.TemporaryDirectory() as scratch:
    directory = os.path.join(scratch, "d")
    os.mkdir(directory, 0o700)
    keyfile = os.path.join(scratch, "k")
    patches = [
        mock.patch.object(keys, "require_root_directory", lambda path, empty=False: None),
        mock.patch.object(keys, "get_policy", lambda path: state["policy"]),
        mock.patch.object(keys, "mount_root", lambda path: scratch),
        mock.patch.object(keys, "add_key", fake_add),
        mock.patch.object(keys, "set_policy", fake_set),
        mock.patch.object(keys, "key_present", lambda identifier, mount: state["present"]),
        mock.patch.object(keys, "remove_key", lambda identifier, mount: state.update(present=False)),
        mock.patch.object(keys, "read_device_key", forbidden),
        mock.patch.object(keys, "write_key_file", forbidden),
        mock.patch.object(keys, "read_key_file", forbidden),
        mock.patch.object(keys, "wrapping_key", forbidden),
    ]
    with mock.patch.object(fscrypt.os, "geteuid", lambda: 0):
        for patch in patches:
            patch.start()
        try:
            fscrypt.main(["create", directory, keyfile])
            check("create writes a random 64 byte key to a root-only rehearsal file",
                  os.path.getsize(keyfile) == 64 and stat.S_IMODE(os.stat(keyfile).st_mode) == 0o600)
            check("create never touched the device key or the production key store", True)
            check("status of an unlocked directory is 0", fscrypt.main(["status", directory, keyfile]) == 0)
            fscrypt.main(["lock", directory])
            check("a locked directory reports exit 3", fscrypt.main(["status", directory, keyfile]) == 3)
            fscrypt.main(["unlock", directory, keyfile])
            check("unlock adds the key back", state["present"])
            os.chmod(keyfile, 0o644)
            try:
                fscrypt.read_key(keyfile)
                refused = False
            except keys.KeyError_:
                refused = True
            check("a key file readable by others is refused", refused)
            try:
                fscrypt.create(directory, keyfile)
                refused = False
            except (keys.KeyError_, FileExistsError):
                refused = True
            check("an already encrypted directory is not re-keyed", refused)
        finally:
            for patch in reversed(patches):
                patch.stop()
    with mock.patch.object(fscrypt.os, "geteuid", lambda: 1000):
        try:
            fscrypt.main(["supported", scratch])
            refused = False
        except keys.KeyError_:
            refused = True
    check("the fscrypt helper refuses to run as a non-root user", refused)

text = (LIB / "rehearsal-fscrypt.py").read_text() + (LIB / "rehearsal-firewall.py").read_text()
code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", '"""')))
check("neither helper names the production key store, device key tool or docker socket as a target",
      "rpi-otp-private-key" not in code and "/etc/haven/persona-keys" not in code
      and "unix:///var/run/docker.sock" not in code)

# ---- real-image rows (#545): the harness mirrors docker-compose.yml and the docs --
import re
repo = Path(__file__).resolve().parent.parent
compose = (repo / "docker-compose.yml").read_text()
harness = (repo / "scripts" / "rehearsal-userns.sh").read_text()
doc = (repo / "docs" / "haven" / "rehearsal-userns.md").read_text()
for label, needle in (
    ("ollama health", "ollama list >/dev/null 2>&1 || exit 1"),
    ("caddy health", "wget -qO- http://127.0.0.1:80/status/healthz >/dev/null 2>&1 || exit 1"),
    ("open-webui health", "curl -fsS http://localhost:8080/health >/dev/null 2>&1 ||"),
):
    check(f"the {label} command is the one in docker-compose.yml and the harness",
          needle in compose and needle in harness)
for mount in ("/root/.ollama", "/app/backend/data", "/data"):
    check(f"the data mount {mount} is in docker-compose.yml and the harness",
          f"target: {mount}\n" in compose and f"R_MOUNT={mount} " in harness)
pins = {}
inside = None
for line in compose.splitlines():
    if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
        inside = line.strip()[:-1]
        continue
    found = inside and re.match(r"^    image:\s*(\S+)", line)
    if found:
        ref = found.group(1)
        default = re.fullmatch(r"\$\{[A-Z_]+:-(.+)\}", ref)
        pins[inside] = (default.group(1) if default else ref).split("@", 1)[0]
        inside = None
for service in ("proxy", "ollama", "open-webui", "status"):
    check(f"the documented docker save names the {service} pin", pins.get(service, "?") in doc)
check("the harness never pulls from a registry",
      not re.search(r"(rd|docker|compose) pull|--pull (always|missing)",
                    "\n".join(l for l in harness.splitlines() if not l.lstrip().startswith("#"))))

sys.exit(1 if failures else 0)
