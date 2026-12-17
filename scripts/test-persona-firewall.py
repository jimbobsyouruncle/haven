#!/usr/bin/env python3
"""Offline checks for persona route addressing and rules (scripts/persona-firewall.py).

Docker and iptables are mocked; the kernel behaviour is covered on a disposable
runner by test-persona-network.sh. Run from test-persona-launcher.sh.
"""
import importlib.util
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

PATH = Path(__file__).with_name("persona-firewall.py")
spec = importlib.util.spec_from_file_location("persona_firewall", PATH)
firewall = importlib.util.module_from_spec(spec)
spec.loader.exec_module(firewall)

ROUTES = [(2, "8080"), (3, "8000"), (4, "8501")]
# UID 900 owns 10.231.64.0/18 + 900*16 = 10.231.120.64/28.
BACKENDS = [("10.231.120.66", "8080"), ("10.231.120.67", "8000"), ("10.231.120.68", "8501")]
CURRENT = {"Internal": False, "IPAM": {"Config": [
    {"Subnet": "10.231.120.64/28", "IPRange": "10.231.120.72/29"}]}}
LEGACY = {"Internal": False, "IPAM": {"Config": [
    {"Subnet": "10.231.28.32/29", "IPRange": "10.231.28.36/30"}]}}
failures = 0


def check(label, condition):
    global failures
    print(("PASS: " if condition else "FAIL: ") + label)
    failures += not condition


def prepare(networks, routes=ROUTES):
    applied, commands = [], []
    with patch.object(firewall, "network", side_effect=networks), \
            patch.object(firewall, "apply", lambda *args: applied.append(args)), \
            patch.object(firewall, "command", lambda *args, **_: commands.append(args)):
        return firewall.prepare("haven-persona-a", False, 900, routes), applied, commands


check("distinct slots 2-7 with valid ports are accepted",
      firewall.parse_routes(["2:8080", "3:8000", "4:8501"]) == ROUTES)
for label, value in (("a shared slot", ["2:8080", "2:8000"]), ("the gateway slot", ["1:80"]),
                     ("a Docker-assigned slot", ["8:80"]), ("port 0", ["2:0"]),
                     ("an out-of-range port", ["2:70000"]), ("no route", [])):
    check(f"{label} is refused", firewall.parse_routes(value) is None)

backends, applied, commands = prepare([CURRENT])
check("each route gets its slot in the UID's /28", backends == BACKENDS)
check("a current /28 network is kept", commands == [])
raw = [args for args in applied if args[1] == "raw"]
check("raw PREROUTING admits exactly the declared backends",
      len(raw) == 1 and len(raw[0][4][raw[0][2]]) == len(BACKENDS) + 1)

_, chains = firewall.policy("hpx", None, (), BACKENDS)
inbound = [" ".join(rule) for rule in chains["hpx-in"]]
outbound = [" ".join(rule) for rule in chains["hpx-out"]]
check("Caddy reaches each backend only on its declared port",
      [rule for rule in inbound if "--dport" in rule] == [
          f"-s {firewall.PROXY_IP}/32 -d {ip}/32 -i {firewall.PROXY_BRIDGE} -p tcp -m tcp "
          f"--dport {port} -m conntrack --ctstate NEW,ESTABLISHED --ctdir ORIGINAL "
          "-m comment --comment haven-persona -j ACCEPT" for ip, port in BACKENDS])
check("only replies leave toward Caddy",
      all("--ctstate ESTABLISHED --ctdir REPLY" in rule for rule in outbound if "--sport" in rule)
      and len([rule for rule in outbound if "--sport" in rule]) == len(BACKENDS))
check("the Hermes gateway API port is never admitted",
      not any("--dport 8642" in rule for rule in inbound))
check("everything else is dropped", inbound[-1].endswith("-j DROP")
      and outbound[-1].endswith("-j DROP"))
check("no routes add no ingress", firewall.policy("hpx", None, (), ())[1]["hpx-in"]
      == [(*firewall.TAG, "-j", "DROP")])

_, _, commands = prepare([LEGACY, CURRENT], routes=ROUTES[:1])
created = [args for args in commands if "create" in args]
check("a former /29 network is replaced by the /28",
      any("rm" in args for args in commands) and len(created) == 1
      and "10.231.120.64/28" in created[0] and "10.231.120.72/29" in created[0])

spec = importlib.util.spec_from_file_location("persona_app_check",
                                              PATH.with_name("persona-app-check.py"))
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)
check("the app checker derives addresses from the same range",
      checker.ROUTE_RANGE == firewall.ROUTE_RANGE)
check("the highest UID stays inside the route range",
      firewall.ROUTE_RANGE.supernet_of(firewall.IPv4Network(
          (int(firewall.ROUTE_RANGE.network_address) + 999 * 16, 28))))

for label, args in (("a UID without routes", ["900"]), ("a shared slot", ["900", "2:1", "2:2"]),
                    ("a malformed UID", ["9000", "2:8080"])):
    result = subprocess.run([sys.executable, "-B", str(PATH), "haven-persona-a", "true", *args],
                            capture_output=True, text=True)
    check(f"the command line refuses {label}",
          result.returncode != 0 and result.stderr.startswith("usage:"))

print("---")
if failures:
    sys.exit(f"FAILURES: {failures}")
print("All persona firewall route checks passed.")
