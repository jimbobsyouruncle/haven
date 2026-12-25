#!/usr/bin/env python3
"""Offline fixtures for the Haven WebUI agent guard (issue #401).

The module under test ships only inside hermes/patches/webui/; it is read
straight from the patch, so the test always checks what the build applies.
The Hermes modules it calls are stubbed: the container test covers the real
integration.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

PATCH = Path(__file__).resolve().parent / "patches" / "webui" / "0001-haven-agent-guard.patch"
NEW_FILE = "+++ b/api/haven_agent_guard.py"


def _module_source() -> str:
    lines = PATCH.read_text(encoding="utf-8").splitlines()
    start = lines.index(NEW_FILE)
    body = []
    for line in lines[start + 2:]:  # skip the "@@" hunk header
        if line.startswith("diff --git "):
            break
        if not line.startswith("+"):
            raise AssertionError(f"unexpected line in new-file hunk: {line!r}")
        body.append(line[1:])
    return "\n".join(body) + "\n"


class _Spec:
    def __init__(self, event, command, matcher=".*"):
        self.event, self.command, self.matcher = event, command, matcher


class _Stubs:
    """Minimal stand-ins for the Hermes modules the guard imports."""

    def __init__(self):
        self.cfg = {}
        self.platform_tools = {"browser", "file", "memory", "terminal"}
        self.managed = {}
        self.toolset_members = {
            "browser": {"browser_navigate"}, "file": {"read_file"}, "memory": {"memory"},
            "terminal": {"terminal"}, "safe-composite": {"memory", "browser_navigate"},
            "hermes-cli": {"read_file", "terminal", "memory", "browser_navigate", "execute_code"},
        }
        self.consented = True
        self.registered = set()

        stubs = self
        shell = types.ModuleType("agent.shell_hooks")
        shell._registered = self.registered
        shell._registered_lock = __import__("threading").Lock()
        shell._home_key = lambda: "/home/p"

        def iter_configured_hooks(cfg):
            return [_Spec(e, c) for e, c in cfg.get("_hooks", [])]

        def register_from_config(cfg, *, accept_hooks=False):
            assert accept_hooks is False
            for spec in iter_configured_hooks(cfg):
                if stubs.consented:
                    stubs.registered.add(("/home/p", spec.event, spec.matcher, spec.command))

        shell.iter_configured_hooks = iter_configured_hooks
        shell.register_from_config = register_from_config
        agent = types.ModuleType("agent")
        agent.shell_hooks = shell

        config = types.ModuleType("hermes_cli.config")
        config.load_config = lambda: stubs.cfg
        tools_config = types.ModuleType("hermes_cli.tools_config")
        tools_config._get_platform_tools = lambda cfg, platform: set(stubs.platform_tools)
        hermes_cli = types.ModuleType("hermes_cli")
        managed_scope = types.ModuleType("hermes_cli.managed_scope")
        managed_scope.load_managed_config = lambda: stubs.managed
        hermes_cli.managed_scope = managed_scope
        toolsets = types.ModuleType("toolsets")
        toolsets.resolve_toolset = lambda name: sorted(stubs.toolset_members.get(name, ()))
        self.modules = {
            "agent": agent, "agent.shell_hooks": shell, "hermes_cli": hermes_cli,
            "hermes_cli.config": config, "hermes_cli.managed_scope": managed_scope,
            "hermes_cli.tools_config": tools_config, "toolsets": toolsets,
        }


class HavenAgentGuardTest(unittest.TestCase):
    def setUp(self):
        self.stubs = _Stubs()
        saved = {name: sys.modules.get(name) for name in self.stubs.modules}
        sys.modules.update(self.stubs.modules)

        def restore():
            for name, mod in saved.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod

        self.addCleanup(restore)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        module_path = Path(tmp.name) / "haven_agent_guard.py"
        module_path.write_text(_module_source(), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("haven_agent_guard", module_path)
        self.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guard)

        class Agent:
            def __init__(self, *, model=None, enabled_toolsets=None):
                self.model, self.enabled_toolsets = model, enabled_toolsets

        self.Agent = self.guard.install(Agent)

    def test_install_is_idempotent_and_keeps_the_class(self):
        self.assertIs(self.guard.install(self.Agent), self.Agent)
        init = self.Agent.__init__
        self.guard.install(self.Agent)
        self.assertIs(self.Agent.__init__, init)

    def test_none_becomes_the_effective_platform_set(self):
        self.assertEqual(self.Agent(model="m").enabled_toolsets, ["browser", "file", "memory", "terminal"])

    def test_override_is_capped_to_the_allowed_set(self):
        self.stubs.platform_tools = {"browser", "memory"}
        agent = self.Agent(enabled_toolsets=["file", "memory", "terminal"])
        self.assertEqual(agent.enabled_toolsets, ["memory"])

    def test_composite_kept_only_when_inside_the_allowed_tools(self):
        self.stubs.platform_tools = {"browser", "memory"}
        agent = self.Agent(enabled_toolsets=["safe-composite", "hermes-cli", "unknown"])
        self.assertEqual(agent.enabled_toolsets, ["safe-composite"])

    def test_explicit_empty_list_stays_empty(self):
        self.assertEqual(self.Agent(enabled_toolsets=[]).enabled_toolsets, [])

    def test_managed_capability_servers_are_added_within_the_allowed_set(self):
        self.stubs.managed = {"mcp_servers": {"finance-calc": {}, "blocked": {}}}
        self.stubs.platform_tools = {"memory", "finance-calc"}
        self.assertEqual(self.Agent(enabled_toolsets=["memory"]).enabled_toolsets, ["memory", "finance-calc"])
        self.assertEqual(self.Agent(enabled_toolsets=[]).enabled_toolsets, [])

    def test_declared_and_consented_guard_registers(self):
        self.stubs.cfg = {"_hooks": [("pre_tool_call", "/opt/haven/agent-hooks/secret-guard.py")]}
        self.Agent(model="m")
        self.assertIn(("/home/p", "pre_tool_call", ".*", "/opt/haven/agent-hooks/secret-guard.py"),
                      self.stubs.registered)

    def test_unregistered_pre_tool_call_hook_refuses_the_agent(self):
        self.stubs.cfg = {"_hooks": [("pre_tool_call", "/g.py")]}
        self.stubs.consented = False
        with self.assertRaises(self.guard.HavenAgentGuardError):
            self.Agent(model="m")

    def test_other_unregistered_hooks_do_not_block(self):
        self.stubs.cfg = {"_hooks": [("post_tool_call", "/obs.py")]}
        self.stubs.consented = False
        self.Agent(model="m")

    def test_positional_construction_is_refused(self):
        with self.assertRaises(self.guard.HavenAgentGuardError):
            self.Agent("m")

    def test_patch_wires_the_loader(self):
        text = PATCH.read_text(encoding="utf-8")
        self.assertIn("+++ b/api/agent_runtime.py", text)
        self.assertIn("+    return _haven_install(AIAgent)", text)


if __name__ == "__main__":
    unittest.main()
