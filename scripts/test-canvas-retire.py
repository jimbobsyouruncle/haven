#!/usr/bin/env python3
"""Tests for scripts/canvas-retire.py (#566).

Offline by default: systemctl and Docker are mocked. `--kernel` runs the
firewall case against real iptables; use `sudo unshare --net`.
"""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "canvas_retire", Path(__file__).with_name("canvas-retire.py"))
retire = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retire)
TABLES = [(family, table) for family in ("iptables", "ip6tables") for table in ("mangle", "filter")]


class Host:
    """A host with whatever parts of the standalone Canvas the test names."""

    def __init__(self, containers=(), networks=(), owner="haven:canvas", busy=()):
        self.containers, self.networks = list(containers), list(networks)
        self.owner, self.busy, self.calls = owner, set(busy), []

    def command(self, *args, data=None):
        self.calls.append(args)
        if "ps" in args:
            return "\n".join(self.containers)
        if args[-4:-2] == ("network", "ls"):
            return "\n".join(self.networks)
        if "inspect" in args:
            return self.owner + "\n"
        if "network" in args and "rm" in args and args[-1] in self.busy:
            raise subprocess.CalledProcessError(1, args)
        return ""


class Retirement(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.unit = self.root / retire.UNIT
        self.hold = self.root / "hold"
        self.data = self.root / "canvas_data"
        self.data.mkdir()

    def run_mode(self, host, mode, listing=None):
        with patch.object(retire, "command", host.command), \
                patch.object(retire, "SYSTEMD_DIR", self.root), \
                patch.object(retire, "RUNTIME_DIRS", (self.hold,)), \
                patch.object(retire.firewall, "rules", lambda *_: listing or {}), \
                patch.object(retire.subprocess, "run", lambda args, **_: host.calls.append(tuple(args))):
            return getattr(retire, mode)()

    def test_stop_removes_unit_hold_and_container_but_no_data(self):
        self.unit.write_text("[Service]\n")
        self.hold.mkdir()
        host = Host(containers=["haven-canvas"])
        self.assertEqual(self.run_mode(host, "stop"), ["unit", "container"])
        self.assertFalse(self.unit.exists() or self.hold.exists())
        self.assertTrue(self.data.is_dir())
        flat = [" ".join(call) for call in host.calls]
        order = [next(i for i, line in enumerate(flat) if part in line) for part in
                 (f"systemctl stop {retire.UNIT}", f"systemctl disable {retire.UNIT}",
                  "rm -f haven-canvas", "daemon-reload")]
        self.assertEqual(order, sorted(order))

    def test_foreign_container_is_left_alone(self):
        host = Host(containers=["haven-canvas"], owner="other:canvas")
        with self.assertRaises(ValueError):
            self.run_mode(host, "stop")
        self.assertFalse(any("rm" in call for call in host.calls))

    def test_clean_removes_networks_before_rules(self):
        host = Host(networks=["haven", *retire.NETWORKS, "haven-persona-a"])
        listing = {"INPUT": [("-i", "haven-canvas-in", "--comment", "haven-canvas", "-j", "DROP")]}
        removed = self.run_mode(host, "clean", listing)
        self.assertEqual(removed, [*retire.NETWORKS, "firewall-rules"])
        self.assertEqual([call[-1] for call in host.calls if "rm" in call], list(retire.NETWORKS))

    def test_attached_network_keeps_the_rules(self):
        host = Host(networks=retire.NETWORKS, busy=retire.NETWORKS[:1])
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_mode(host, "clean", {"INPUT": [("--comment", "haven-canvas")]})
        self.assertFalse(any("restore" in call[0] for call in host.calls))

    def test_host_without_canvas_is_untouched(self):
        host = Host(networks=["haven"])
        listing = {"INPUT": [("--comment", "haven-persona", "-j", "DROP")]}
        self.assertEqual(self.run_mode(host, "stop", listing), [])
        self.assertEqual(self.run_mode(host, "clean", listing), [])
        self.assertFalse(any("rm" in call or "systemctl" in call for call in host.calls))


class Doctor(unittest.TestCase):
    """doctor.sh's retired-Canvas block, with and without canvas_data."""

    def report(self, data=False, container=""):
        source = Path(__file__).parent.parent.joinpath("doctor.sh").read_text()
        block = source[source.index("# The standalone Canvas is retired"):
                       source.index("# --- haven-admin console")]
        with tempfile.TemporaryDirectory() as temp:
            if data:
                Path(temp, "canvas_data").mkdir()
            script = ('set -u; pass() { echo "PASS $1"; }; warn() { echo "WARN $1"; }\n'
                      f'docker() {{ printf %s "{container}"; }}\n' + block)
            return subprocess.run(("bash", "-c", script), env={"HAVEN_DATA_DIR": temp},
                                  check=True, capture_output=True, text=True).stdout

    def test_without_canvas_says_nothing(self):
        self.assertEqual(self.report(), "")

    def test_retained_data_passes(self):
        self.assertIn("PASS Retired standalone Canvas removed", self.report(data=True))

    def test_leftover_container_warns(self):
        self.assertIn("WARN", self.report(data=True, container="haven-canvas"))


class Kernel(unittest.TestCase):
    """Real rules: every Canvas rule and chain goes, everything else stays."""

    def test_strip(self):
        def run(family, table, *args):
            subprocess.run([family, "-w", "5", "-t", table, *args], check=True)

        for family, table in TABLES:
            for chain in retire.CHAINS:
                run(family, table, "-N", chain)
                run(family, table, "-A", chain, "-j", "DROP")
            for bridge, target in (("haven-canvas-in", retire.CHAINS[0]), ("haven-canvas-eg", "DROP")):
                run(family, table, "-A", "FORWARD", "-i", bridge, "-m", "comment",
                    "--comment", "haven-canvas", "-j", target)
            run(family, table, "-N", "hp0-out")
            run(family, table, "-A", "hp0-out", "-m", "comment", "--comment", "haven-persona", "-j", "DROP")
            run(family, table, "-A", "FORWARD", "-i", "hp0", "-m", "comment",
                "--comment", "haven-persona", "-j", "hp0-out")
        before = {pair: retire.firewall.rules(*pair) for pair in TABLES}
        for pair in TABLES:
            self.assertTrue(retire.strip_rules(*pair))
            expected = {chain: [rule for rule in rules if "haven-canvas" not in rule]
                        for chain, rules in before[pair].items() if chain not in retire.CHAINS}
            self.assertEqual(retire.firewall.rules(*pair), expected)
            self.assertFalse(retire.strip_rules(*pair))


if __name__ == "__main__":
    kernel = sys.argv[1:] == ["--kernel"]
    load = unittest.defaultTestLoader.loadTestsFromTestCase
    suite = unittest.TestSuite(map(load, (Kernel,) if kernel else (Retirement, Doctor)))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
