#!/usr/bin/env python3
"""Offline fixtures for persona-matrix-hermes.py (#631): the restart rules, hostile names and the probe.

The record itself is tested through the launcher in test-persona-launcher.sh.
Run: python3 scripts/test-persona-matrix-hermes.py
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("subject", HERE / "persona-matrix-hermes.py")
subject = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(subject)


class Rules(unittest.TestCase):
    def apply(self, profile, words):
        """Run apply against a fake Hermes that answers check with each word in turn, then the last."""
        hermes, done, answers = subject.Hermes("alpha", profile), [], list(words)

        def probe(mode="check"):
            if mode == "forget":
                done.append("forget")
                return "ok"
            return answers.pop(0) if len(answers) > 1 else answers[0]

        def command(args, *_, **__):
            done.append(" ".join(args[-5:]))
            return ""

        hermes.probe, hermes.container = probe, lambda: "cid"
        hermes.restart_container = lambda: done.append("container")
        with mock.patch.object(subject.time, "sleep"), mock.patch.object(subject, "run", command), \
                contextlib.redirect_stderr(io.StringIO()):
            return hermes.apply(), done

    def test_default_always_restarts_the_container(self):
        for first in ("syncing", "not-connected", "not-syncing", "down", "stopped"):
            self.assertEqual(self.apply("default", [first, "syncing"]), ("syncing", ["forget", "container"]), first)

    def test_a_profile_the_gateway_does_not_serve_restarts_the_container(self):
        for first in ("unserved", "down", "stopped"):
            self.assertEqual(self.apply("work", [first, "syncing"]), ("syncing", ["forget", "container"]), first)

    def test_a_served_profile_waits_for_the_rescan(self):
        self.assertEqual(self.apply("work", ["not-connected"] * 5 + ["syncing"]), ("syncing", ["forget"]))

    def test_then_restarts_only_that_profile(self):
        word, done = self.apply("work", ["not-connected"] * 31 + ["syncing"])
        self.assertEqual((word, done), ("syncing", ["forget", "hermes -p work gateway restart"]))

    def test_the_wait_is_bounded(self):
        word, done = self.apply("work", ["not-connected"])
        self.assertEqual((word, done), ("not-connected", ["forget", "hermes -p work gateway restart"]))

    def test_parked_and_missing_are_left_alone(self):
        for word in ("parked", "missing"):
            self.assertEqual(self.apply("work", [word]), (word, []))

    def test_plan(self):
        for profile, word, plan in (("default", "syncing", "restart"), ("work", "syncing", "rescan"),
                                    ("work", "not-connected", "rescan"), ("work", "unserved", "restart"),
                                    ("work", "parked", "parked"), ("default", "missing", "missing")):
            self.assertEqual(subject.Hermes("alpha", profile).plan(word), plan, (profile, word))

    def test_hostile_names_reach_no_command(self):
        with mock.patch.object(subject, "run") as command:
            for persona, profile in (("alpha", "../x"), ("alpha", "-p"), ("alpha", "a b"), ("alpha", "x;id"),
                                     ("alpha", "A"), ("alpha", ""), ("alpha", "a" * 65), ("alpha", "work\n"),
                                     ("a/b", "default")):
                for verb in ("check", "plan", "apply"):
                    with self.assertRaises(SystemExit):
                        subject.main([verb, persona, profile])
            command.assert_not_called()

    def test_only_fixed_words_leave_the_container(self):
        hermes = subject.Hermes("alpha", "work")
        hermes.container = lambda: "cid"
        for said in ("syt_secret_token", "syncing\nsyt_secret_token", "ok", None):
            with mock.patch.object(subject, "run", return_value=said):
                self.assertEqual(hermes.probe(), "unknown", said)

    def test_the_declaration_must_be_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "alpha.env"
            path.write_text("PERSONA_ID=alpha\n")
            path.chmod(0o620)  # writable by the group: refused for any owner
            with mock.patch.dict(os.environ, HAVEN_PERSONA_DECLARATIONS=tmp), \
                    mock.patch.object(subject, "run") as command:
                with self.assertRaises(SystemExit):
                    subject.Hermes("alpha", "default").restart_container()
                command.assert_not_called()


class Probe(unittest.TestCase):
    """The script that runs in the container, here against a scratch Hermes home."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # A live process with "gateway" as an argument stands in for the gateway.
        self.gateway = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "gateway"])
        self.addCleanup(self.gateway.wait)
        self.addCleanup(self.gateway.kill)
        for home in (self.root, self.root / "profiles/work"):
            (home / "platforms/matrix/haven").mkdir(parents=True)
            (home / "platforms/matrix/haven/synced").touch()
        self.state(served=["default", "work"], matrix="connected", work="connected")

    def state(self, served, matrix=None, work=None, pid=None):
        platforms = {key: {"state": value} for key, value in (("matrix", matrix), ("work:matrix", work)) if value}
        (self.root / "gateway_state.json").write_text(json.dumps(
            {"pid": pid or self.gateway.pid, "served_profiles": served, "platforms": platforms,
             "note": "syt_secret_token"}))

    def probe(self, profile, mode="check"):
        script = subject.PROBE.replace('"/root/.hermes"', repr(str(self.root)))
        done = subprocess.run([sys.executable, "-I", "-", mode, profile], input=script,
                              capture_output=True, text=True, check=True)
        self.assertNotIn("secret", done.stdout + done.stderr)
        return done.stdout.strip()

    def test_words(self):
        self.assertEqual((self.probe("default"), self.probe("work")), ("syncing", "syncing"))
        self.assertEqual(self.probe("gone"), "missing")
        os.utime(self.root / "profiles/work/platforms/matrix/haven/synced", (time.time() - 100,) * 2)
        self.assertEqual(self.probe("work"), "not-syncing")
        self.state(served=["default", "work"], matrix="fatal")
        self.assertEqual((self.probe("default"), self.probe("work")), ("not-connected", "not-connected"))
        self.state(served=[], matrix="connected")
        self.assertEqual((self.probe("default"), self.probe("work")), ("syncing", "unserved"))
        self.state(served=["default"], matrix="connected", pid=os.getpid())  # alive, but not a gateway
        self.assertEqual(self.probe("default"), "down")
        (self.root / "gateway_state.json").write_text("[")
        self.assertEqual(self.probe("default"), "down")

    def test_parked_counts_for_named_profiles_only(self):
        (self.root / "gateway.parked").touch()
        (self.root / "profiles/work/gateway.parked").symlink_to("nowhere")
        self.assertEqual((self.probe("default"), self.probe("work")), ("syncing", "parked"))

    def test_links_are_not_followed(self):
        (self.root / "profiles/link").symlink_to(self.root / "profiles/work")
        self.assertEqual(self.probe("link"), "missing")
        marker = self.root / "platforms/matrix/haven/synced"
        marker.unlink()
        marker.symlink_to(self.root / "profiles/work/platforms/matrix/haven/synced")
        self.assertEqual(self.probe("default"), "not-syncing")
        self.assertEqual(self.probe("default", "forget"), "ok")
        self.assertTrue(marker.is_symlink())
        os.rename(self.root / "gateway_state.json", self.root / "real.json")
        (self.root / "gateway_state.json").symlink_to(self.root / "real.json")
        self.assertEqual(self.probe("default"), "down")

    def test_forget_removes_the_marker(self):
        self.assertEqual(self.probe("work", "forget"), "ok")
        self.assertEqual(self.probe("work"), "not-syncing")


if __name__ == "__main__":
    unittest.main()
