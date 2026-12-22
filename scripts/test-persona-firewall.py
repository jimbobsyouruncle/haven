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



def installed(bridge):
    """Tables as prepare() leaves them for one bridge, with routes."""
    tables = {}
    for family in ("ip6tables", "iptables"):
        ipv4 = family == "iptables"
        hooks, chains = firewall.policy(bridge, "eth0" if ipv4 else None, (),
                                        BACKENDS if ipv4 else ())
        for table in ("mangle", "filter"):
            tables[family, table] = {**{chain: list(rules) for chain, rules in hooks.items()},
                                     **{chain: list(rules) for chain, rules in chains.items()}}
    tables["iptables", "raw"] = {
        "PREROUTING": [("-i", firewall.PROXY_BRIDGE, *firewall.TAG, "-j", bridge)],
        bridge: [(*firewall.TAG, "-j", "RETURN")]}
    return tables


def merge(*states):
    result = {}
    for state in states:
        for key, chains in state.items():
            for chain, rules in chains.items():
                result.setdefault(key, {}).setdefault(chain, []).extend(rules)
    return result


def remove(state, current=CURRENT):
    """Run remove() against simulated tables; iptables-restore edits them."""
    calls = []

    def run(*args, data=None):
        calls.append(args)
        if args[0].endswith("-restore"):
            family = args[0][:-len("-restore")]
            table = data.splitlines()[0][1:]
            for line in data.splitlines()[1:-1]:
                action, chain, *rule = line.split(" ")
                chains = state[family, table]
                if action == "-D":
                    chains[chain].remove(tuple(rule))
                elif action == "-F":
                    chains[chain] = []
                elif action == "-X":
                    del chains[chain]
        return ""

    with patch.object(firewall, "network", lambda *_: current), \
            patch.object(firewall, "command", run), \
            patch.object(firewall.firewall, "rules",
                         lambda family, table: state.get((family, table), {})):
        return firewall.remove("haven-persona-a"), calls, state


ours, other = firewall.bridge_name("haven-persona-a"), firewall.bridge_name("haven-persona-b")
removed, calls, state = remove(merge(installed(ours), installed(other)))
check("removal takes the network down before any firewall change",
      calls[0] == (*firewall.DOCKER, "network", "rm", "haven-persona-a")
      and removed == ["network", "firewall rules"])
check("removal leaves no rule or chain of the archived persona",
      not any(ours in rule or chain.startswith(ours) for chains in state.values()
              for chain, rules in chains.items() for rule in rules)
      and not any(chain.startswith(ours) for chains in state.values() for chain in chains))
check("removal keeps another persona's policy intact",
      state == installed(other))
removed, calls, _ = remove(state, current=None)
check("a second removal changes nothing", removed == [] and calls == [])
foreign = merge(installed(ours), {("iptables", "filter"): {f"{ours}-in": [("-j", "ACCEPT")]}})
try:
    remove(foreign)
    check("a foreign rule in a persona chain is refused", False)
except ValueError:
    check("a foreign rule in a persona chain is refused", True)
for label, args in (("a name with path characters", ["--remove", "haven-persona-../a"]),
                    ("a name without the persona prefix", ["--remove", "haven-proxy"]),
                    ("extra arguments", ["--remove", "haven-persona-a", "true"])):
    result = subprocess.run([sys.executable, "-B", str(PATH), *args], capture_output=True, text=True)
    check(f"removal refuses {label}",
          result.returncode != 0 and result.stderr.startswith("usage:"))

# --check: read-only verification of the live rules against the prepared policy.
def live_tables(bridge, internet, backends):
    """Tables exactly as prepare() leaves them, built from the same policy."""
    tables = {}
    for family in ("ip6tables", "iptables"):
        ipv4 = family == "iptables"
        hooks, chains = firewall.policy(bridge, "eth0" if internet and ipv4 else None, (),
                                        backends if ipv4 else ())
        for table in ("mangle", "filter"):
            tables[family, table] = {**{c: list(r) for c, r in hooks.items()},
                                     **{c: list(r) for c, r in chains.items()}}
    hooks, chains = firewall.proxy_policy(bridge, backends)
    tables["iptables", "raw"] = {**{c: list(r) for c, r in hooks.items()},
                                 **{c: list(r) for c, r in chains.items()}}
    return tables


def run_check(tables, current=CURRENT, internet=False):
    calls = []

    def fake_command(*args, **_):
        calls.append(args)
        raise AssertionError("check() must not run a command")

    with patch.object(firewall, "network", return_value=current), \
            patch.object(firewall.firewall, "public_uplink", return_value=("eth0", ())), \
            patch.object(firewall.firewall, "rules", lambda family, table: tables[family, table]), \
            patch.object(firewall, "command", fake_command):
        return firewall.check("haven-persona-a", internet, 900, ROUTES), calls


bridge_a = firewall.bridge_name("haven-persona-a")
problems, calls = run_check(live_tables(bridge_a, False, BACKENDS))
check("check passes on the policy prepare() installs", problems == [] and calls == [])
problems, _ = run_check(live_tables(bridge_a, True, BACKENDS), internet=True)
check("check passes with internet access when the policy matches", problems == [])
broken = live_tables(bridge_a, False, BACKENDS)
broken["iptables", "filter"][f"{bridge_a}-out"].pop()
problems, _ = run_check(broken)
check("check names a table whose chain lost a rule", problems == ["iptables-filter"])
missing = live_tables(bridge_a, False, BACKENDS)
missing["iptables", "raw"]["PREROUTING"].clear()
problems, _ = run_check(missing)
check("check names the raw table when its hook is gone", problems == ["iptables-raw"])
problems, _ = run_check(live_tables(bridge_a, False, BACKENDS), current=None)
check("check reports a missing network", problems == ["network"])
problems, _ = run_check(live_tables(bridge_a, False, BACKENDS), current=LEGACY)
check("check reports an address layout that differs from the UID's /28", problems == ["network-addressing"])
foreign_hook = live_tables(bridge_a, False, BACKENDS)
foreign_hook["iptables", "filter"]["FORWARD"].insert(0, ("-i", bridge_a, "-j", "ACCEPT"))
problems, _ = run_check(foreign_hook)
check("check reports a foreign rule ahead of the persona hooks", problems == ["iptables-filter"])
for label, args in (("a name without the persona prefix", ["--check", "haven-proxy", "true"]),
                    ("a missing internet flag", ["--check", "haven-persona-a"]),
                    ("a UID without routes", ["--check", "haven-persona-a", "true", "900"])):
    result = subprocess.run([sys.executable, "-B", str(PATH), *args], capture_output=True, text=True)
    check(f"check refuses {label}", result.returncode != 0 and result.stderr.startswith("usage:"))

print("---")
if failures:
    sys.exit(f"FAILURES: {failures}")
print("All persona firewall route checks passed.")
