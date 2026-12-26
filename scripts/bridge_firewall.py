"""Bridge-firewall primitives: the rule reader and public uplink selection.

Used by persona-firewall.py and canvas-retire.py.
"""
import ipaddress
import json
from pathlib import Path
import re
import shlex
import subprocess

RESOLVERS = ("1.1.1.1", "1.0.0.1")
BLOCKED = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
    "192.0.2.0/24", "192.88.99.0/24", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/3",
)


def command(*args, data=None):
    return subprocess.run(args, input=data, check=True, capture_output=True,
                          text=True, timeout=15).stdout


def public_uplink():
    route, = json.loads(command("ip", "-j", "-4", "route", "get", RESOLVERS[0]))
    uplink = route["dev"]
    if (not route.get("gateway") or not re.fullmatch(r"[A-Za-z0-9_.-]+", uplink)
            or uplink in ("lo", "docker0")
            or Path(f"/sys/class/net/{uplink}/bridge").exists()):
        raise ValueError("no eligible public IPv4 uplink")
    on_link = json.loads(command("ip", "-j", "-4", "route", "show",
                                 "table", "all", "scope", "link", "dev", uplink))
    destinations = {ipaddress.IPv4Network(prefix, strict=False)
                    for prefix in (*BLOCKED, *(route["dst"] for route in on_link))}
    return uplink, tuple(map(str, ipaddress.collapse_addresses(sorted(destinations))))


def rules(family, table):
    listing = {}
    for line in command(family, "-w", "5", "-t", table, "-S").splitlines():
        action, chain, *arguments = shlex.split(line)
        if action in ("-N", "-P"):
            listing[chain] = []
        elif action == "-A":
            listing[chain].append(tuple(arguments))
    return listing
