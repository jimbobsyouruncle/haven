#!/usr/bin/env python3
"""Offline fixtures for the optional Matrix library layer (ADR-0015, #630).

Hermes' own uv.lock is not in this repository, so the lock files record the pin
they were copied from and the image build checks them against the real one
(hermes/matrix/verify_lock.py). This suite holds what can be checked here.

Run: python3 hermes/test_matrix_lock.py
"""
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MATRIX = HERE / "matrix"
_spec = importlib.util.spec_from_file_location("verify_lock", MATRIX / "verify_lock.py")
verify_lock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify_lock)

# [project.optional-dependencies] matrix at this commit. A pin bump changes both.
COMMIT = "3d0a61ac94e1181985177fdd975c4efeb478e9b7"
EXTRA = ["mautrix[encryption]==0.21.1", "aiosqlite==0.22.1", "asyncpg==0.31.0",
         "aiohttp-socks==0.11.0", "aiohttp==3.14.3"]
ADDED = {"aiohttp-socks", "aiosqlite", "asyncpg", "base58", "mautrix", "pycryptodome",
         "python-olm", "python-socks", "unpaddedbase64"}


class MatrixLockTest(unittest.TestCase):
    def test_locks_belong_to_the_pinned_hermes(self):
        text = (MATRIX / "requirements.lock").read_text()
        dockerfile = (HERE / "Dockerfile").read_text()
        self.assertEqual(re.search(r"^ARG HERMES_COMMIT=(\w+)$", dockerfile, re.M)[1], COMMIT)
        self.assertEqual(verify_lock.header(text, "hermes-commit"), [COMMIT])
        self.assertEqual(verify_lock.header(text, "matrix-extra"), EXTRA)

    def test_every_package_is_pinned_and_hashed(self):
        locked = verify_lock.entries((MATRIX / "requirements.lock").read_text())
        url, digest = (MATRIX / "python-olm.lock").read_text().split()[-2:]
        self.assertTrue(url.endswith("/python-olm-3.2.16.tar.gz"))
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(set(locked) | {"python-olm"}, ADDED)
        build = verify_lock.entries((MATRIX / "build-requirements.lock").read_text())
        self.assertEqual(set(build), {"setuptools", "cffi", "pycparser"})
        # aiohttp is the one direct pin the payload already carries.
        for requirement in EXTRA[:4]:
            name, version = re.match(r"([a-z-]+)(?:\[\w+\])?==(.+)", requirement).groups()
            self.assertEqual(locked[name][0], version)

    def test_unhashed_or_loose_pins_are_refused(self):
        for line in ("mautrix==0.21.1", "mautrix>=0.21 --hash=sha256:" + "0" * 64,
                     "mautrix==0.21.1 --hash=md5:abc"):
            with self.assertRaises(verify_lock.Mismatch):
                verify_lock.entries(line)

    def test_build_check_against_the_hermes_lock(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requirements.lock").write_text(
                "# matrix-extra: mautrix==1.0 aiohttp==2.0\n"
                f"mautrix==1.0 \\\n    --hash={digest}\n")
            (root / "build-requirements.lock").write_text(f"setuptools==3.0 --hash={digest}\n")
            (root / "python-olm.lock").write_text("https://x/olm.tar.gz " + "a" * 64 + "\n")

            def upstream(mautrix="1.0", extra=("mautrix==1.0", "aiohttp==2.0"), sdist=digest):
                packages = [("mautrix", mautrix), ("setuptools", "3.0"), ("python-olm", "1")]
                (root / "uv.lock").write_text("".join(
                    f'[[package]]\nname = "{n}"\nversion = "{v}"\n'
                    f'wheels = [{{ hash = "{digest}" }}]\n'
                    f'sdist = {{ url = "https://x/olm.tar.gz", hash = "{sdist}" }}\n'
                    for n, v in packages))
                (root / "pyproject.toml").write_text(
                    f"[project.optional-dependencies]\nmatrix = {json.dumps(list(extra))}\n")

            def check(installed="2.0"):
                verify_lock.verify(root, root, lambda name: installed)

            upstream()
            check()
            with self.assertRaises(verify_lock.Mismatch):
                check(installed="1.9")  # the unlocked direct pin moved
            for change in ({"mautrix": "1.1"}, {"sdist": "sha256:" + "b" * 64},
                           {"extra": ("mautrix==1.0", "aiohttp==2.0", "new==1")}):
                upstream(**change)
                with self.assertRaises(verify_lock.Mismatch):
                    check()


if __name__ == "__main__":
    unittest.main()
