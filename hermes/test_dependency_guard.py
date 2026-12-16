#!/usr/bin/env python3
"""Offline regression fixtures for hermes/dependency-guard.py (issue #331).

Each case builds a fake install dir holding a stub pm.environments whose
committed_venv() answers like upstream pm would, then runs the guard the way
the image CMD does (`python -I -B guard INSTALL_DIR`).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().with_name("dependency-guard.py")


class DependencyGuardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.install = self.tmp / "opt" / "hermes-agent"
        self.volume = self.tmp / "root" / ".hermes"
        (self.install / "pm").mkdir(parents=True)
        (self.install / "pm" / "__init__.py").write_text("")
        self.payload = self.install / "installs" / "k" / "environments" / "u" / "venv"
        self.payload.mkdir(parents=True)
        self.volume_venv = self.volume / "installs" / "k" / "environments" / "v" / "venv"
        self.volume_venv.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def stub(self, body: str) -> None:
        (self.install / "pm" / "environments.py").write_text(
            "from pathlib import Path\n\ndef committed_venv(project_root):\n"
            + textwrap.indent(textwrap.dedent(body), "    "))

    def run_guard(self, mode: str | None = None):
        env = {k: v for k, v in os.environ.items() if k != "HAVEN_HERMES_DEPENDENCY_GUARD"}
        if mode is not None:
            env["HAVEN_HERMES_DEPENDENCY_GUARD"] = mode
        return subprocess.run(
            [sys.executable, "-I", "-B", str(GUARD), str(self.install)],
            env=env, capture_output=True, text=True, timeout=30, check=False)

    def test_payload_selection_passes_silently_in_enforce(self):
        self.stub(f"return Path({str(self.payload)!r})\n")
        result = self.run_guard("enforce")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_no_committed_selection_passes(self):
        self.stub("return None\n")
        self.assertEqual(self.run_guard("enforce").returncode, 0)

    def test_volume_selection_fails_startup_by_default(self):
        self.stub(f"return Path({str(self.volume_venv)!r})\n")
        result = self.run_guard()
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to start", result.stderr)
        self.assertIn(str(self.volume_venv), result.stderr)

    def test_empty_mode_is_enforce(self):
        self.stub(f"return Path({str(self.volume_venv)!r})\n")
        self.assertEqual(self.run_guard("").returncode, 1)

    def test_explicit_warn_override_still_starts(self):
        self.stub(f"return Path({str(self.volume_venv)!r})\n")
        result = self.run_guard("warn")
        self.assertEqual(result.returncode, 0)
        self.assertIn("WARNING", result.stderr)
        self.assertIn(str(self.volume_venv), result.stderr)

    def test_payload_selection_passes_by_default(self):
        self.stub(f"return Path({str(self.payload)!r})\n")
        result = self.run_guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_volume_selection_refused_in_enforce(self):
        self.stub(f"return Path({str(self.volume_venv)!r})\n")
        result = self.run_guard("enforce")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to start", result.stderr)

    def test_unknown_mode_fails_closed(self):
        self.stub(f"return Path({str(self.volume_venv)!r})\n")
        self.assertEqual(self.run_guard("off").returncode, 1)

    def test_symlink_escaping_install_is_outside(self):
        link = self.install / "installs" / "escape"
        link.symlink_to(self.volume_venv, target_is_directory=True)
        self.stub(f"return Path({str(link)!r})\n")
        self.assertEqual(self.run_guard("enforce").returncode, 1)

    def test_resolver_error_is_reported_not_ignored(self):
        self.stub("raise RuntimeError('cannot read dependency environment')\n")
        refused = self.run_guard()
        self.assertEqual(refused.returncode, 1)
        self.assertIn("cannot resolve", refused.stderr)
        warned = self.run_guard("warn")
        self.assertEqual(warned.returncode, 0)
        self.assertIn("cannot resolve", warned.stderr)

    def test_missing_resolver_fails_in_enforce(self):
        # A pin bump that drops pm.environments must not pass silently.
        self.assertEqual(self.run_guard("enforce").returncode, 1)


if __name__ == "__main__":
    unittest.main()
