#!/usr/bin/env python3
"""Offline checks for persona route addressing and rules (scripts/persona-firewall.py).

Docker and iptables are mocked; the kernel behaviour is covered on a disposable
runner by test-persona-network.sh. Run from test-persona-launcher.sh.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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
# No record of connected personas: the checks below must not read the host's.
STATE = tempfile.TemporaryDirectory()
firewall.MATRIX_STATE = STATE.name
firewall.MATRIX_OWNER_UID = os.getuid()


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

# Network settings (#567): Internet, LAN only, Tailscale only and Off.
def verdict(rules, dest, out_if, dnat=False):
    """First terminal verdict of an outbound chain for one new connection."""
    import ipaddress
    for rule in rules:
        words = list(rule)
        def value(flag):
            return words[words.index(flag) + 1] if flag in words else None
        if "conntrack" in words and value("--ctstate") == "INVALID,DNAT":
            if dnat:
                return words[-1]
            continue
        if value("-d") and ipaddress.ip_address(dest) not in ipaddress.ip_network(value("-d")):
            continue
        if value("-o") and value("-o") != out_if:
            continue
        if "--ctstate" in words or "--sport" in words:
            continue
        return words[-1]
reachable = {"true": "8.8.8.8", "lan": "192.168.1.20", "tailscale": "100.101.102.103"}
uplinks = {"true": "eth0", "lan": "eth0", "tailscale": "tailscale0"}
probes = {
    "public": ("8.8.8.8", "eth0"), "home LAN": ("192.168.1.20", "eth0"),
    "10.x LAN": ("10.1.2.3", "eth0"), "172.16 LAN": ("172.20.0.9", "eth0"),
    "tailnet": ("100.101.102.103", "tailscale0"),
    "tailnet by LAN uplink": ("100.101.102.103", "eth0"),
    "another persona bridge": ("10.231.120.66", "hpother"),
    "a Docker bridge": ("172.17.0.2", "docker0"),
    "LAN via the tailnet": ("192.168.1.20", "tailscale0"),
}
expect = {
    "true": {"public": "RETURN"},
    "lan": {"home LAN": "RETURN", "10.x LAN": "RETURN", "172.16 LAN": "RETURN"},
    "tailscale": {"tailnet": "RETURN"},
    "false": {},
}
for mode in ("true", "lan", "tailscale", "false"):
    uplink = uplinks.get(mode)
    allowed = {"lan": firewall.LAN_RANGES, "tailscale": firewall.TAILSCALE_RANGES}.get(mode, ())
    blocked = firewall.firewall.BLOCKED if mode == "true" else ()
    _, chains = firewall.policy("hpx", uplink, blocked, BACKENDS, allowed)
    out = chains["hpx-out"]
    got = {name: verdict([r for r in out if "--sport" not in r], dest, iface) for name, (dest, iface) in probes.items()}
    check(f"mode {mode}: allowed destinations pass and all others are refused",
          all((got[name] == "RETURN") == (name in expect[mode]) for name in probes)
          and got["another persona bridge"] != "RETURN" and got["a Docker bridge"] != "RETURN")
    check(f"mode {mode}: DNAT and invalid connections are dropped first",
          mode == "false" or verdict(out, "8.8.8.8", "eth0", dnat=True) == "DROP")
    check(f"mode {mode}: only replies come back, IPv6 stays dropped",
          mode == "false" or chains["hpx-in"][-2][-1] == "RETURN" and "ESTABLISHED" in chains["hpx-in"][-2])
    _, chains6 = firewall.policy("hpx", None, (), ())
    check(f"mode {mode}: IPv6 has no outside access", chains6["hpx-out"] == [(*firewall.TAG, "-j", "DROP")])
check("an old declaration (bool) keeps its meaning",
      firewall.egress(False) == (None, (), ()) and firewall.egress(None) == (None, (), ()))
check("an unknown setting is refused", firewall.MODES == ("true", "false", "lan", "tailscale")
      and all(subprocess.run([sys.executable, "-B", str(PATH), "haven-persona-a", bad],
                             capture_output=True, text=True).stderr.startswith("usage:")
              for bad in ("both", "LAN", "tailscale,lan", "")))

# Switching between settings: the same chain is rebuilt, nothing is kept.
states = {}
for mode in firewall.MODES:
    uplink = {"true": "eth0", "lan": "eth0", "tailscale": "tailscale0"}.get(mode)
    allowed = {"lan": firewall.LAN_RANGES, "tailscale": firewall.TAILSCALE_RANGES}.get(mode, ())
    blocked = firewall.firewall.BLOCKED if mode == "true" else ()
    hooks, chains = firewall.policy("hpx", uplink, blocked, BACKENDS, allowed)
    states[mode] = (hooks, chains)
check("hooks are identical in every setting, so a switch replaces only the chain bodies",
      len({repr(v[0]) for v in states.values()}) == 1)
listing = {"hpx-out": list(states["lan"][1]["hpx-out"]), "hpx-in": list(states["lan"][1]["hpx-in"])}
check("a LAN rule set does not verify as Tailscale or Internet",
      not firewall.verify({**states["lan"][0], **listing}, "hpx", *states["tailscale"])
      and not firewall.verify({**states["lan"][0], **listing}, "hpx", *states["true"]))
# Interfaces that are missing fail closed.
with patch.object(firewall, "Path") as path:
    path.return_value.exists.return_value = False
    try:
        firewall.egress("tailscale")
        check("a missing tailscale0 is refused", False)
    except ValueError:
        check("a missing tailscale0 is refused", True)
with patch.object(firewall.firewall, "public_uplink", return_value=("tailscale0", ())):
    try:
        firewall.egress("lan")
        check("a LAN uplink of tailscale0 is refused", False)
    except ValueError:
        check("a LAN uplink of tailscale0 is refused", True)
applied = []
with patch.object(firewall, "network", side_effect=[CURRENT, CURRENT]), \
        patch.object(firewall, "egress", side_effect=ValueError("the Tailscale interface is not up")), \
        patch.object(firewall, "apply", lambda *args: applied.append(args)), \
        patch.object(firewall, "command", lambda *a, **k: ""):
    try:
        firewall.prepare("haven-persona-a", "tailscale", 900, ROUTES)
        check("prepare stops when the interface is missing", False)
    except ValueError:
        filt = [a for a in applied if a[0] == "iptables" and a[1] == "filter"]
        check("prepare stops, after installing the Off policy first",
              filt and not any("-o" in " ".join(r) and "RETURN" in r for rules in filt[0][4].values() for r in rules))
    with patch.object(firewall.firewall, "rules", lambda f, t: {}):
        check("check reports a missing interface", firewall.check("haven-persona-a", "tailscale", 900, ROUTES) == ["uplink"])



# The route to Matrix (#631), only for a connected persona's Hermes.
HERMES = "10.231.120.68"
record_file = Path(STATE.name) / "profiles.json"


def record(*personas, text=None, mode=0o600):
    record_file.unlink(missing_ok=True)
    if personas or text is not None:
        record_file.write_text(text if text is not None else json.dumps({"version": 1, "accounts": {
            f"acc{number}": {"persona": name, "profile": "default", "room": "!r:haven.test"}
            for number, name in enumerate(personas)}}))
        record_file.chmod(mode)


def client(routes=ROUTES):
    return firewall.matrix_client("haven-persona-a", firewall.IPv4Network("10.231.120.64/28"),
                                  routes)


def rules_for():
    return prepare([CURRENT])[1]


without = rules_for()
record("b")
check("another persona's account opens nothing", client() == (None, False)
      and rules_for() == without)
record("a", "a", "b")
check("an account opens the route for the Hermes address", client() == (HERMES, False))
check("a persona without Hermes gets no route", client(ROUTES[:2]) == (None, False)
      and client([(4, "9999")]) == (None, False) and client([]) == (None, False))
added = {}
for before, after in zip(without, rules_for()):
    family, table, _, hooks, chains = after
    old = {**before[3], **before[4]}
    added[family, table] = [" ".join(rule) for name, rules in {**hooks, **chains}.items()
                            for rule in rules if rule not in old.get(name, [])]
tag = "-m comment --comment haven-persona -j ACCEPT"
request = (f"-s {HERMES}/32 -d {firewall.PROXY_IP}/32 -o {firewall.PROXY_BRIDGE} -p tcp -m tcp "
           f"--dport 8009 -m conntrack --ctstate NEW,ESTABLISHED --ctdir ORIGINAL {tag}")
reply = (f"-s {firewall.PROXY_IP}/32 -d {HERMES}/32 -i {firewall.PROXY_BRIDGE} -p tcp -m tcp "
         f"--sport 8009 -m conntrack --ctstate ESTABLISHED --ctdir REPLY {tag}")
early = (f"-s {HERMES}/32 -d {firewall.PROXY_IP}/32 -i {firewall.bridge_name('haven-persona-a')} "
         f"-p tcp -m tcp --dport 8009 {tag}")
check("exactly the request, its replies and the raw accept are added", added == {
    **{("ip6tables", table): [] for table in ("mangle", "filter")},
    **{("iptables", table): [request, reply] for table in ("mangle", "filter")},
    ("iptables", "raw"): [early]})
check("the request is accepted ahead of every drop, with or without outside access",
      all(" ".join(firewall.policy("hpx", uplink, (), BACKENDS[:0], matrix=HERMES)[1]["hpx-out"][0])
          == request for uplink in (None, "eth0")))


def connected_tables():
    tables = {}
    for family, table, _, hooks, chains in rules_for():
        tables[family, table] = {**{c: list(r) for c, r in hooks.items()},
                                 **{c: list(r) for c, r in chains.items()}}
    return tables


installed_tables = connected_tables()
differs = ["iptables-mangle", "iptables-filter", "iptables-raw"]
check("check verifies a connected persona's route", run_check(installed_tables)[0] == [])
check("check reports a missing route",
      run_check(live_tables(bridge_a, False, BACKENDS))[0] == differs)
record()
check("after the last account, check reports the leftover rules",
      run_check(installed_tables)[0] == differs)
check("and the policy is the one without a record", rules_for() == without)
removed, _, state = remove(installed_tables)
check("removal takes the Matrix rules too", "firewall rules" in removed
      and not any(HERMES in word for chains in state.values() for rules in chains.values()
                  for rule in rules for word in rule))

good = {"version": 1, "accounts": {"x": {"persona": "a", "profile": "default"}}}
bad = {"not JSON": "{", "not an object": "[]", "another version": json.dumps({**good, "version": 2}),
       "an extra key": json.dumps({**good, "more": 1}),
       "a row without its fields": json.dumps({**good, "accounts": {**good["accounts"], "y": {}}}),
       "a row that is a number": json.dumps({**good, "accounts": {"y": 1}}),
       "a persona that is a list": json.dumps({**good, "accounts": {"x": {"persona": ["a"],
                                                                         "profile": "d"}}}),
       "nested too deeply": "[" * 60000, "too large": json.dumps(good) + " " * 70000}
for label, text in bad.items():
    record(text=text)
    check(f"a record that is {label} opens nothing", client() == (None, True))
record("a", mode=0o620)
check("a record others can write opens nothing", client() == (None, True))
record("a")
with patch.object(firewall, "MATRIX_OWNER_UID", os.getuid() + 1):
    check("a record that is not root's opens nothing", client() == (None, True))
record_file.rename(record_file.with_name("elsewhere"))
record_file.symlink_to("elsewhere")
check("a linked record opens nothing", client() == (None, True))
record(text="{")
check("a bad record installs no route", rules_for() == without)
check("check names a bad record",
      run_check(live_tables(bridge_a, False, BACKENDS))[0] == ["matrix-record"])
record()
STATE.cleanup()

print("---")
if failures:
    sys.exit(f"FAILURES: {failures}")
print("All persona firewall route checks passed.")
