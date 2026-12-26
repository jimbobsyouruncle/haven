#!/usr/bin/env python3
"""Remove the standalone Canvas that earlier Haven releases installed (#566).

install.sh runs this as root. `stop` runs before the stack is rendered and
started: it stops the supervisor and removes its unit and container. `clean`
runs after `compose up`, which detaches the proxy: it removes the two networks
and then the Canvas-tagged firewall rules. It never touches canvas_data, the
settings key or persona rules, and does nothing on a host without Canvas.
"""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

spec = importlib.util.spec_from_file_location(
    "bridge_firewall", Path(__file__).with_name("bridge_firewall.py")
)
firewall = importlib.util.module_from_spec(spec)
spec.loader.exec_module(firewall)
command = firewall.command

UNIT = "haven-canvas.service"
SYSTEMD_DIR = Path("/etc/systemd/system")
RUNTIME_DIRS = (Path(f"/run/systemd/system/{UNIT}.d"), Path("/run/haven-canvas"))
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
CONTAINER = "haven-canvas"
NETWORKS = ("haven-canvas-ingress", "haven-canvas-egress")
TAG = "haven-canvas"
CHAINS = ("HAVEN-CANVAS-LAN", "HAVEN-CANVAS-OUT", "HAVEN-CANVAS-IN")


def names(*args):
    return command(*DOCKER, *args, "--format", "{{.Names}}" if args[0] == "ps" else "{{.Name}}").split()


def stop():
    removed = []
    unit = SYSTEMD_DIR / UNIT
    if unit.exists():
        # The old unit's stop hook calls a script this release no longer
        # ships, so a failed stop is expected; the container is removed below.
        subprocess.run(("systemctl", "stop", UNIT), check=False, timeout=120)
        command("systemctl", "disable", UNIT)
        unit.unlink()
        removed.append("unit")
    if CONTAINER in names("ps", "-a", "--filter", f"name=^/{CONTAINER}$"):
        owner = command(*DOCKER, "inspect", "-f",
                        '{{index .Config.Labels "com.docker.compose.project"}}:'
                        '{{index .Config.Labels "com.docker.compose.service"}}',
                        CONTAINER).strip()
        if owner != "haven:canvas":
            raise ValueError(f"{CONTAINER} is not Haven's Canvas container")
        command(*DOCKER, "rm", "-f", CONTAINER)
        removed.append("container")
    for path in RUNTIME_DIRS:
        if path.is_dir():
            shutil.rmtree(path)
    if "unit" in removed:
        command("systemctl", "daemon-reload")
        subprocess.run(("systemctl", "reset-failed", UNIT), check=False,
                       capture_output=True, timeout=30)
    return removed


def strip_rules(family, table):
    listing = firewall.rules(family, table)
    lines = [f"-D {chain} " + " ".join(rule)
             for chain, entries in listing.items() if chain not in CHAINS
             for rule in entries if TAG in rule]
    present = [chain for chain in CHAINS if chain in listing]
    lines += [f"-F {chain}" for chain in present] + [f"-X {chain}" for chain in present]
    if not lines:
        return False
    command(family + "-restore", "-w", "5", "--noflush",
            data="\n".join([f"*{table}", *lines, "COMMIT", ""]))
    return True


def clean():
    removed = []
    existing = names("network", "ls")
    for network in NETWORKS:
        if network in existing:
            # Refused while anything is attached, which keeps the rules below
            # in force for a bridge that still exists.
            command(*DOCKER, "network", "rm", network)
            removed.append(network)
    stripped = [strip_rules(family, table)
                for family in ("iptables", "ip6tables") for table in ("mangle", "filter")]
    if any(stripped):
        removed.append("firewall-rules")
    return removed


def main(argv):
    if argv not in (["stop"], ["clean"]):
        sys.exit("usage: canvas-retire.py {stop|clean}")
    try:
        removed = stop() if argv == ["stop"] else clean()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        reason = str(error) if type(error) is ValueError else type(error).__name__
        sys.exit(f"Canvas retirement failed ({reason})")
    if removed:
        print("Retired standalone Canvas: " + ", ".join(removed))


if __name__ == "__main__":
    main(sys.argv[1:])
