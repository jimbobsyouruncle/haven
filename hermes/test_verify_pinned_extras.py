#!/usr/bin/env python3
"""Offline fixtures for hermes/verify-pinned-extras.py (issue #331)."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import textwrap
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "verify_pinned_extras", Path(__file__).resolve().with_name("verify-pinned-extras.py"))
vpe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(vpe)

PYPROJECT = textwrap.dedent("""
    [project]
    name = "hermes-agent"
    [project.optional-dependencies]
    cron = []
    web = ["fastapi==0.133.1", "starlette==1.3.1"]
    acp = ["agent-client-protocol==0.9.0"]
    loop = ["uvloop>=0.15.1,<0.24; sys_platform != 'win32'"]
    all = ["hermes-agent[cron]", "hermes-agent[web,acp]", "hermes-agent[loop]"]
""")


class VerifyPinnedExtrasTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.install = self.tmp / "opt" / "hermes-agent"
        self.site = self.install / "installs" / "k" / "environments" / "u" / "venv" / "site-packages"
        self.site.mkdir(parents=True)
        (self.install / "pyproject.toml").write_text(PYPROJECT)
        (self.install / "uv.lock").write_text("".join(
            f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n' for n, v in (
                ("fastapi", "0.133.1"), ("starlette", "1.3.1"),
                ("agent-client-protocol", "0.9.0"), ("uvloop", "0.21.0"))))
        self.record(["all"])
        for name, version in (("fastapi", "0.133.1"), ("starlette", "1.3.1"),
                              ("agent_client_protocol", "0.9.0"), ("uvloop", "0.21.0")):
            self.dist(self.site, name, version)

    def record(self, extras):
        facts = self.install / "installs" / "k" / "facts.json"
        facts.write_text(json.dumps({"packages": {"venv": {"environment": "x", "extras": extras}}}))

    @staticmethod
    def dist(site: Path, name: str, version: str) -> None:
        info = site / f"{name}-{version}.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")

    def verify(self, path=None):
        return vpe.verify(self.install, "all", search_path=[str(p) for p in (path or [self.site])])

    def test_complete_payload_passes(self):
        self.assertEqual(self.verify(), [])

    def test_nested_extras_expand(self):
        reqs = vpe.requirements({"project": {"optional-dependencies": {
            "a": ["hermes-agent[b,c]"], "b": ["x==1"], "c": ["hermes-agent[b]", "y==2"]}}}, "a")
        self.assertEqual(sorted(reqs), ["x==1", "y==2"])

    def test_missing_or_wrong_version_fails(self):
        for name in ("agent_client_protocol", "fastapi"):
            for d in self.site.glob(f"{name}-*"):
                (d / "METADATA").unlink()
                d.rmdir()
        self.dist(self.site, "fastapi", "0.1.0")
        problems = self.verify()
        self.assertIn("agent-client-protocol is not installed", problems)
        self.assertIn("fastapi is 0.1.0, expected 0.133.1", problems)
        self.assertIn("fastapi is 0.1.0, uv.lock has 0.133.1", problems)
        for d in self.site.glob("uvloop-*"):  # a range spec is held to the lock
            (d / "METADATA").unlink()
            d.rmdir()
        self.dist(self.site, "uvloop", "0.22.0")
        self.assertIn("uvloop is 0.22.0, uv.lock has 0.21.0", self.verify())

    def test_package_outside_install_fails(self):
        outside = self.tmp / "root" / ".hermes" / "site-packages"
        self.dist(outside, "starlette", "1.3.1")
        for d in self.site.glob("starlette-*"):
            (d / "METADATA").unlink()
            d.rmdir()
        self.assertIn(f"starlette is installed outside {self.install}", self.verify([self.site, outside]))

    def test_unrecorded_or_undeclared_fails(self):
        self.record([])
        self.assertTrue(any("does not list extra 'all'" in p for p in self.verify()))
        (self.install / "uv.lock").unlink()
        self.assertTrue(any("uv.lock is missing" in p for p in self.verify()))
        with self.assertRaises(ValueError):
            vpe.verify(self.install, "nope", search_path=[str(self.site)])

    @unittest.skipUnless(importlib.util.find_spec("packaging"), "needs packaging.markers")
    def test_other_platform_skipped(self):
        text = PYPROJECT.replace('"hermes-agent[loop]"]', '"hermes-agent[loop]", "pywin32==1; sys_platform == \'win32\'"]')
        (self.install / "pyproject.toml").write_text(text)
        self.assertEqual(self.verify(), [])


if __name__ == "__main__":
    unittest.main()
