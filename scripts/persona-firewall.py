#!/usr/bin/env python3
"""Apply Haven's existing bridge-firewall model to a persona network."""
from hashlib import sha256
import importlib.util
from ipaddress import IPv4Network
import re
import json
import os
from pathlib import Path
import stat
import sys
import subprocess

# Share the rule reader and uplink selection with canvas-retire.py. Loaded by
# path: this file is run directly and imported by path in tests.
spec = importlib.util.spec_from_file_location(
    "bridge_firewall", Path(__file__).with_name("bridge_firewall.py")
)
firewall = importlib.util.module_from_spec(spec)
spec.loader.exec_module(firewall)
command = firewall.command
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
TAG = ("-m", "comment", "--comment", "haven-persona")
PROXY_BRIDGE = "haven-files-in"
PROXY_IP = "10.231.32.2"
# Each reserved, non-reused UID owns one /28 for reviewed browser routes.
ROUTE_RANGE = IPv4Network("10.231.64.0/18")
# The four network settings (#567). The declaration words are true (Internet),
# false (Off), lan and tailscale. A persona has exactly one.
MODES = ("true", "false", "lan", "tailscale")
LAN_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
TAILSCALE_RANGES = ("100.64.0.0/10",)
TAILSCALE_IF = "tailscale0"
# The persona route to Matrix (#631): Caddy's listener in status/Caddyfile.tmpl,
# opened to the Hermes address of a connected persona only.
MATRIX_PORT = "8009"
# The root-controlled record of connected accounts, in the format that
# matrix-admin.py (#645) reads. HAVEN_MATRIX_TEST moves it, for tests only.
MATRIX_STATE = (os.environ.get("HAVEN_MATRIX_TEST") == "1"
                and os.environ.get("HAVEN_MATRIX_STATE")) or "/etc/haven/matrix"
MATRIX_OWNER_UID = 0
HERMES_ROUTE = Path(__file__).resolve().parent.parent / "persona-apps/hermes/route"


def egress(mode):
    """(uplink, blocked, allowed) for a mode, or (None, (), ()) for Off.

    LAN only and Tailscale only match the outgoing interface as well as the
    address: another Docker bridge is reached through a different interface, so
    an RFC 1918 range alone never opens another persona or a shared service.
    Raises ValueError when the interface is missing or ineligible.
    """
    # A bool keeps its old meaning: True is Internet, False is Off.
    mode = {True: "true", False: "false", None: "false"}.get(mode, mode)
    if mode not in MODES:
        raise ValueError("unknown network setting")
    if mode == "false":
        return None, (), ()
    if mode == "true":
        uplink, blocked = firewall.public_uplink()
        return uplink, blocked, ()
    if mode == "lan":
        uplink, _ = firewall.public_uplink()
        if uplink == TAILSCALE_IF:
            raise ValueError("the LAN uplink is the Tailscale interface")
        return uplink, (), LAN_RANGES
    if (not Path(f"/sys/class/net/{TAILSCALE_IF}").exists()
            or Path(f"/sys/class/net/{TAILSCALE_IF}/bridge").exists()):
        raise ValueError("the Tailscale interface is not up")
    return TAILSCALE_IF, (), TAILSCALE_RANGES


def connected(persona):
    """Whether the record names an account of this persona.

    No file means no account. A file that cannot be read, is not root's alone or
    is malformed raises ValueError or OSError: the caller then opens nothing.
    """
    try:
        fd = os.open(os.path.join(MATRIX_STATE, "profiles.json"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != MATRIX_OWNER_UID
                or info.st_mode & 0o022 or info.st_size > 64 * 1024):
            raise ValueError("not a root-controlled file")
        text = handle.read(64 * 1024)
    try:
        data = json.loads(text)
        if set(data) != {"version", "accounts"} or data["version"] != 1:
            raise ValueError("unknown record")
        for name, row in data["accounts"].items():
            if not (re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", name)
                    and {"persona", "profile"} <= set(row) <= {"persona", "profile", "room"}
                    and re.fullmatch(r"[a-z][a-z0-9-]{0,25}", row["persona"])
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", row["profile"])
                    and ("room" not in row or re.fullmatch(r"![!-~]{1,254}", row["room"]))):
                raise ValueError("unknown record")
        return any(row["persona"] == persona for row in data["accounts"].values())
    except (TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("unknown record") from None


def matrix_client(name, subnet, routes):
    """(Hermes address that may reach Matrix or None, whether the record is bad)."""
    if subnet is None or not routes:
        return None, False
    reviewed = dict(word.split("=", 1) for line in HERMES_ROUTE.read_text().splitlines()
                    if not line.startswith("#") for word in line.split())
    slot = int(reviewed["slot"])
    if (slot, reviewed["port"]) not in routes:
        return None, False
    try:
        if not connected(name.removeprefix("haven-persona-")):
            return None, False
    except (OSError, ValueError):
        return None, True
    return str(subnet.network_address + slot), False


def network(name, bridge):
    names = command(*DOCKER, "network", "ls", "--filter", f"name=^{name}$",
                    "--format", "{{.Name}}").splitlines()
    if not names:
        return None
    if names != [name]:
        raise ValueError("ambiguous persona network")
    current, = json.loads(command(*DOCKER, "network", "inspect", name))
    options = current["Options"]
    expected_mode = "isolated" if current["Internal"] else "nat"
    if (current["Driver"] != "bridge" or current["Scope"] != "local"
            or (current.get("Labels") or {}).get("dev.haven.persona") != name
            or current["EnableIPv6"] or not current.get("EnableIPv4", True)
            or options.get("com.docker.network.bridge.name") != bridge
            or options.get("com.docker.network.bridge.enable_icc") != "true"
            or options.get("com.docker.network.bridge.gateway_mode_ipv4") != expected_mode
            or options.get("com.docker.network.bridge.trusted_host_interfaces")
            or not Path(f"/sys/class/net/{bridge}/bridge").is_dir()):
        raise ValueError("unexpected persona network configuration")
    return current


def policy(bridge, uplink, blocked, backends=(), allowed=(), matrix=None):
    outgoing, incoming = f"{bridge}-out", f"{bridge}-in"
    hooks = {
        "INPUT": [("-i", bridge, *TAG, "-j", "DROP")],
        "OUTPUT": [("-o", bridge, *TAG, "-j", "DROP")],
        "FORWARD": [
            ("-i", bridge, "!", "-o", bridge, *TAG, "-j", outgoing),
            ("!", "-i", bridge, "-o", bridge, *TAG, "-j", incoming),
        ],
    }
    outbound = []
    inbound = []
    for backend, port in backends:
        # ACCEPT in the filter table lets this specific flow through Docker's
        # unpublished-port drop. Interface matches exclude other bridges.
        # Keep addresses ahead of interfaces, as emitted by iptables -S.
        inbound.append(("-s", PROXY_IP + "/32", "-d", backend + "/32",
                        "-i", PROXY_BRIDGE, "-p", "tcp", "-m", "tcp", "--dport", port,
                        "-m", "conntrack",
                        "--ctstate", "NEW,ESTABLISHED", "--ctdir", "ORIGINAL",
                        "-j", "ACCEPT"))
        outbound.append(("-s", backend + "/32", "-d", PROXY_IP + "/32",
                         "-o", PROXY_BRIDGE, "-p", "tcp", "-m", "tcp", "--sport", port,
                         "-m", "conntrack",
                         "--ctstate", "ESTABLISHED", "--ctdir", "REPLY",
                         "-j", "ACCEPT"))
    if matrix:
        # Hermes may open this one connection; only its replies come back.
        outbound.append(("-s", matrix + "/32", "-d", PROXY_IP + "/32",
                         "-o", PROXY_BRIDGE, "-p", "tcp", "-m", "tcp", "--dport", MATRIX_PORT,
                         "-m", "conntrack",
                         "--ctstate", "NEW,ESTABLISHED", "--ctdir", "ORIGINAL",
                         "-j", "ACCEPT"))
        inbound.append(("-s", PROXY_IP + "/32", "-d", matrix + "/32",
                        "-i", PROXY_BRIDGE, "-p", "tcp", "-m", "tcp", "--sport", MATRIX_PORT,
                        "-m", "conntrack",
                        "--ctstate", "ESTABLISHED", "--ctdir", "REPLY",
                        "-j", "ACCEPT"))
    if uplink:
        outbound.extend([
            ("-m", "conntrack", "--ctstate", "INVALID,DNAT", "-j", "DROP"),
            *(("-d", dest, "-j", "DROP") for dest in blocked),
            *((("-d", dest, "-o", uplink, "-j", "RETURN") for dest in allowed)
              if allowed else (("-o", uplink, "-j", "RETURN"),)),
        ])
        inbound.append(("-i", uplink, "-m", "conntrack", "--ctstate", "ESTABLISHED",
                        "-j", "RETURN"))
    chains = {
        outgoing: [(*rule[:-2], *TAG, *rule[-2:]) for rule in outbound],
        incoming: [(*rule[:-2], *TAG, *rule[-2:]) for rule in inbound],
    }
    for entries in chains.values():
        entries.append((*TAG, "-j", "DROP"))
    return hooks, chains


def verify(listing, bridge, hooks, chains):
    for chain, expected in hooks.items():
        def is_ours(rule):
            return "haven-persona" in rule and bridge in rule

        # Managed Canvas and other persona hooks can precede ours. Require
        # ours ahead of every foreign hook without skipping mismatched rules.
        relevant = [
            rule for rule in listing[chain]
            if is_ours(rule) or not ({"haven-canvas", "haven-persona"} & set(rule))
        ]
        if relevant[:len(expected)] != expected or sum(map(is_ours, relevant)) != len(expected):
            return False
    return all(listing.get(chain) == entries for chain, entries in chains.items())


def apply(family, table, bridge, hooks, chains):
    listing = firewall.rules(family, table)
    if verify(listing, bridge, hooks, chains):
        return
    lines = [f"*{table}"]
    for chain, entries in chains.items():
        if chain in listing:
            if not listing[chain] or any("haven-persona" not in rule for rule in listing[chain]):
                raise ValueError("refusing to replace a foreign firewall chain")
            lines.append(f"-F {chain}")
        else:
            lines.append(f"-N {chain}")
        lines.extend(f"-A {chain} " + " ".join(entry) for entry in entries)
    for chain, entries in hooks.items():
        for rule in listing[chain]:
            if bridge in rule and "haven-persona" in rule:
                lines.append(f"-D {chain} " + " ".join(rule))
        for entry in reversed(entries):
            lines.append(f"-I {chain} 1 " + " ".join(entry))
    command(family + "-restore", "-w", "5", "--noflush",
            data="\n".join([*lines, "COMMIT", ""]))
    if not verify(firewall.rules(family, table), bridge, hooks, chains):
        raise ValueError("persona firewall policy failed verification")


def proxy_policy(bridge, backends, matrix=None):
    # Docker can drop directly routed traffic to NAT bridge endpoints in raw
    # PREROUTING, before the verified mangle and filter policy sees it.
    # This early ACCEPT only ends processing in raw. Forwarding still requires
    # the narrow, stateful companion rules in both later tables.
    hooks = {"PREROUTING": []}
    chains = {}
    if backends:
        hooks["PREROUTING"].append(("-i", PROXY_BRIDGE, *TAG, "-j", bridge))
        chains[bridge] = [
            *(("-s", PROXY_IP + "/32", "-d", backend + "/32", "-p", "tcp", "-m", "tcp",
               "--dport", port, *TAG, "-j", "ACCEPT") for backend, port in backends),
            (*TAG, "-j", "RETURN"),
        ]
    if matrix:
        # Caddy has published ports, so Docker drops direct traffic to its
        # address here. Replies go to the masqueraded source and need no rule.
        hooks["PREROUTING"].append(("-s", matrix + "/32", "-d", PROXY_IP + "/32", "-i", bridge,
                                    "-p", "tcp", "-m", "tcp", "--dport", MATRIX_PORT,
                                    *TAG, "-j", "ACCEPT"))
    return hooks, chains


def apply_proxy_prerouting(bridge, backends, matrix=None):
    hooks, chains = proxy_policy(bridge, backends, matrix)
    apply("iptables", "raw", bridge, hooks, chains)


def bridge_name(name):
    return "hp" + sha256(name.encode()).hexdigest()[:12]


def strip(family, table, bridge, chains):
    """Delete this bridge's tagged hooks and chains; leave every other rule."""
    listing = firewall.rules(family, table)
    lines = []
    for chain, entries in listing.items():
        for rule in entries:
            if bridge in rule and "haven-persona" in rule and chain not in chains:
                lines.append(f"-D {chain} " + " ".join(rule))
    for chain in chains:
        if chain not in listing:
            continue
        if any("haven-persona" not in rule for rule in listing[chain]):
            raise ValueError("refusing to remove a foreign firewall chain")
        lines.extend((f"-F {chain}", f"-X {chain}"))
    if lines:
        command(family + "-restore", "-w", "5", "--noflush",
                data="\n".join([f"*{table}", *lines, "COMMIT", ""]))
    after = firewall.rules(family, table)
    if any(chain in after for chain in chains) or any(
            bridge in rule for entries in after.values() for rule in entries):
        raise ValueError("persona firewall rules remain after removal")
    return bool(lines)


def remove(name):
    """Remove an archived persona's network, then its firewall hooks and chains.

    The network goes first, so no traffic can use the bridge once its policy is
    gone. Docker refuses to remove a network that still has a container.
    """
    bridge = bridge_name(name)
    removed = []
    if network(name, bridge) is not None:
        command(*DOCKER, "network", "rm", name)
        removed.append("network")
    if Path(f"/sys/class/net/{bridge}").exists():
        raise ValueError("the persona bridge still exists")
    changed = False
    for family in ("ip6tables", "iptables"):
        for table in ("mangle", "filter"):
            changed |= strip(family, table, bridge, (f"{bridge}-out", f"{bridge}-in"))
    changed |= strip("iptables", "raw", bridge, (bridge,))
    if changed:
        removed.append("firewall rules")
    return removed


def prepare(name, internet, uid=None, routes=()):
    bridge = bridge_name(name)
    # A reserved, non-reused UID identifies one /28. Keep Docker's dynamic
    # allocation in the upper half so it cannot take a route address (slots
    # 2-7). A network from the former /29 layout is replaced below.
    subnet = IPv4Network((int(ROUTE_RANGE.network_address) + uid * 16, 28)) \
        if uid is not None else None
    ip_range = list(subnet.subnets())[1] if subnet else None
    backends = [(str(subnet.network_address + slot), port) for slot, port in routes]
    expected_ipam = {"Subnet": str(subnet), "IPRange": str(ip_range)}
    current = network(name, bridge)
    if current is not None and (
        current["Internal"] or (
            subnet and not any(
                all(entry.get(key) == value for key, value in expected_ipam.items())
                for entry in current["IPAM"]["Config"]
            )
        )
    ):
        # The launcher has already stopped the project. Docker refuses to
        # remove the network if another container is still attached.
        command(*DOCKER, "network", "rm", name)
        current = None
    if current is None:
        ipam = ("--subnet", str(subnet), "--ip-range", str(ip_range)) if subnet else ()
        command(*DOCKER, "network", "create", "--driver", "bridge", "--ipv6=false",
                "--label", f"dev.haven.persona={name}",
                "--opt", f"com.docker.network.bridge.name={bridge}",
                "--opt", "com.docker.network.bridge.enable_icc=true",
                "--opt", "com.docker.network.bridge.gateway_mode_ipv4=nat",
                *ipam, name)
        current = network(name, bridge)
    if current is None or current["Internal"]:
        raise ValueError("persona network mode failed verification")
    # An interface that is missing (Tailscale not up after a reboot) installs the
    # Off policy first, never a wider or stale one, then stops the launch.
    try:
        uplink, blocked, allowed = egress(internet)
        failure = None
    except ValueError as error:
        uplink, blocked, allowed, failure = None, (), (), error
    matrix, bad_record = matrix_client(name, subnet, routes)
    if bad_record:
        print("Persona firewall: the Matrix record is unreadable; no Matrix access.",
              file=sys.stderr)
    for family in ("ip6tables", "iptables"):
        ipv4 = family == "iptables"
        hooks, chains = policy(bridge, uplink if ipv4 else None, blocked,
                               backends if ipv4 else (), allowed, matrix if ipv4 else None)
        for table in ("mangle", "filter"):
            apply(family, table, bridge, hooks, chains)
    apply_proxy_prerouting(bridge, backends, matrix)
    if failure is not None:
        raise ValueError(f"{failure}; the persona was left with no outside access")
    return backends


def check(name, internet, uid=None, routes=()):
    """Read-only: compare the live network and rules with what prepare() installs.

    Nothing is created, changed or removed. Returns fixed labels for every part
    that differs, or [] when the policy is verified. Reads Docker's network
    metadata and `iptables -S` only.
    """
    bridge = bridge_name(name)
    subnet = IPv4Network((int(ROUTE_RANGE.network_address) + uid * 16, 28)) \
        if uid is not None else None
    ip_range = list(subnet.subnets())[1] if subnet else None
    backends = [(str(subnet.network_address + slot), port) for slot, port in routes]
    try:
        current = network(name, bridge)
    except ValueError:
        return ["network"]
    if current is None or current["Internal"]:
        return ["network"]
    expected_ipam = {"Subnet": str(subnet), "IPRange": str(ip_range)}
    if subnet and not any(all(entry.get(key) == value for key, value in expected_ipam.items())
                          for entry in current["IPAM"]["Config"]):
        return ["network-addressing"]
    try:
        uplink, blocked, allowed = egress(internet)
    except ValueError:
        return ["uplink"]
    matrix, bad_record = matrix_client(name, subnet, routes)
    problems = ["matrix-record"] if bad_record else []
    for family in ("ip6tables", "iptables"):
        ipv4 = family == "iptables"
        hooks, chains = policy(bridge, uplink if ipv4 else None, blocked,
                               backends if ipv4 else (), allowed, matrix if ipv4 else None)
        for table in ("mangle", "filter"):
            if not verify(firewall.rules(family, table), bridge, hooks, chains):
                problems.append(f"{family}-{table}")
    hooks, chains = proxy_policy(bridge, backends, matrix)
    if not verify(firewall.rules("iptables", "raw"), bridge, hooks, chains):
        problems.append("iptables-raw")
    return problems


def parse_routes(values):
    """SLOT:PORT arguments: distinct slots 2-7, ports 1-65535."""
    routes = []
    for value in values:
        match = re.fullmatch(r"([2-7]):([1-9][0-9]{0,4})", value)
        if not match or int(match[2]) > 65535:
            return None
        routes.append((int(match[1]), match[2]))
    slots = [slot for slot, _ in routes]
    return routes if routes and len(set(slots)) == len(slots) else None


if __name__ == "__main__":
    if sys.argv[1:2] == ["--remove"]:
        if len(sys.argv) != 3 or not re.fullmatch(r"haven-persona-[a-z][a-z0-9-]{0,25}", sys.argv[2]):
            sys.exit("usage: persona-firewall.py --remove haven-persona-NAME")
        try:
            print("removed: " + (", ".join(remove(sys.argv[2])) or "nothing left"))
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            reason = str(error) if type(error) is ValueError else type(error).__name__
            sys.exit(f"Persona firewall: removal failed ({reason})")
        sys.exit(0)
    if sys.argv[1:2] == ["--check"]:
        # Read-only verification: the same arguments as a setup run, after --check.
        args = sys.argv[2:]
        checked = len(args) > 2
        parsed = parse_routes(args[3:]) if checked else ()
        if (len(args) < 2 or not re.fullmatch(r"haven-persona-[a-z][a-z0-9-]{0,25}", args[0])
                or args[1] not in MODES
                or (checked and (not re.fullmatch(r"[1-9][0-9]{2}", args[2]) or parsed is None))):
            sys.exit("usage: persona-firewall.py --check haven-persona-NAME {true|false|lan|tailscale} [UID SLOT:PORT...]")
        try:
            problems = check(args[0], args[1], int(args[2]) if checked else None, parsed)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            sys.exit(f"Persona firewall: check failed ({type(error).__name__})")
        print("verified" if not problems else "mismatch: " + ",".join(problems))
        sys.exit(1 if problems else 0)
    routed = len(sys.argv) > 3
    routes = parse_routes(sys.argv[4:]) if routed else ()
    if (len(sys.argv) < 3
            or not re.fullmatch(r"haven-persona-[a-z][a-z0-9-]{0,25}", sys.argv[1])
            or sys.argv[2] not in MODES
            or (routed and (not re.fullmatch(r"[1-9][0-9]{2}", sys.argv[3]) or routes is None))):
        sys.exit("usage: persona-firewall.py haven-persona-NAME {true|false|lan|tailscale} [UID SLOT:PORT...]")
    try:
        for backend, port in prepare(sys.argv[1], sys.argv[2],
                                     int(sys.argv[3]) if routed else None, routes):
            print(backend, port)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        reason = str(error) if type(error) is ValueError else type(error).__name__
        sys.exit(f"Persona firewall: network setup failed ({reason})")
