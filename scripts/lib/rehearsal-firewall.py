#!/usr/bin/env python3
"""Run the REAL scripts/persona-firewall.py policy against the rehearsal daemon.

Only the Docker endpoint and the three network constants are replaced, in
memory; the policy code, chain names, tags and verification are unchanged. It
MUST run inside the rehearsal network namespace (the harness wraps it in
`ip netns exec`), so every iptables call acts on that namespace's private
tables and never on the production chains. It refuses to run in the initial
network namespace.

  rehearsal-firewall.py SOCKET haven-persona-NAME {true|false} [UID SLOT:PORT...]
  rehearsal-firewall.py SOCKET --remove haven-persona-NAME
"""
import importlib.util
import os
from pathlib import Path
from ipaddress import IPv4Network
import re
import subprocess
import sys

# Rehearsal analogues of persona-firewall.py's route range and proxy address.
# They sit outside every production range (10.231.x) and the second daemon's
# own bridge pool.
ROUTE_RANGE = "10.239.64.0/18"
PROXY_IP = "10.239.32.2"


def load():
    path = Path(__file__).resolve().parent.parent / "persona-firewall.py"
    spec = importlib.util.spec_from_file_location("haven_persona_firewall_rehearsal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def same_namespace_as_init():
    """True when this process shares the initial network namespace, or when that
    cannot be established (fail closed)."""
    try:
        return os.stat("/proc/self/ns/net").st_ino == os.stat("/proc/1/ns/net").st_ino
    except OSError:
        return True


def main(argv):
    if (len(argv) < 3 or not re.fullmatch(r"/[A-Za-z0-9_./-]+\.sock", argv[0])
            or re.search(r"(^|/)var/run/docker\.sock$|^/run/docker\.sock$", argv[0])):
        sys.exit("usage: rehearsal-firewall.py SOCKET haven-persona-NAME {true|false} [UID SLOT:PORT...]")
    if os.environ.get("HAVEN_REHEARSAL_TEST") != "1" and same_namespace_as_init():
        sys.exit("rehearsal-firewall: refusing to touch the host network namespace")
    firewall = load()
    firewall.DOCKER = ("docker", "--host", "unix://" + argv[0])
    firewall.PROXY_IP = PROXY_IP
    firewall.ROUTE_RANGE = IPv4Network(ROUTE_RANGE)
    rest = argv[1:]
    try:
        if rest[0] == "--remove":
            if len(rest) != 2 or not re.fullmatch(r"haven-persona-[a-z][a-z0-9-]{0,25}", rest[1]):
                sys.exit("usage: rehearsal-firewall.py SOCKET --remove haven-persona-NAME")
            print("removed: " + (", ".join(firewall.remove(rest[1])) or "nothing left"))
            return
        routed = len(rest) > 2
        routes = firewall.parse_routes(rest[3:]) if routed else ()
        if (not re.fullmatch(r"haven-persona-[a-z][a-z0-9-]{0,25}", rest[0])
                or rest[1] not in ("true", "false")
                or (routed and (not re.fullmatch(r"[1-9][0-9]{2}", rest[2]) or routes is None))):
            sys.exit("usage: rehearsal-firewall.py SOCKET haven-persona-NAME {true|false} [UID SLOT:PORT...]")
        for backend, port in firewall.prepare(rest[0], rest[1] == "true",
                                              int(rest[2]) if routed else None, routes):
            print(backend, port)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        reason = str(error) if type(error) is ValueError else type(error).__name__
        sys.exit(f"rehearsal-firewall: failed ({reason})")


if __name__ == "__main__":
    main(sys.argv[1:])
