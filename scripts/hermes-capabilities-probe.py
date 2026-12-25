#!/usr/bin/env python3
"""Runs inside a Hermes image built with both Finance capabilities (#602).

    hermes-capabilities-probe.py webui|cron

Builds an agent the way the WebUI or a scheduled job does, for the profile in
HERMES_HOME, then checks that it sees both servers' tools, can call one of each,
and that the secret guard blocks a call through an MCP tool. No model is called.
"""
import json
import os
import sys

path = sys.argv[1]
sys.path.insert(0, '/app')
os.chdir('/app')

import api.config  # noqa: E402,F401 - puts the pinned agent on sys.path, as the server does
from hermes_cli.config import load_config  # noqa: E402

SERVERS = ('finance-calc', 'owl-retirement')
AGENT = {'base_url': 'http://127.0.0.1:9/v1', 'api_key': 'probe-not-a-key', 'model': 'probe/model',
         'quiet_mode': True, 'skip_memory': True, 'skip_context_files': True}


def check(condition, text):
    print(('ok   ' if condition else 'FAIL ') + f'[{path}] {text}', flush=True)
    if not condition:
        sys.exit(1)


if path == 'webui':
    from tools.mcp_tool_discovery import discover_mcp_tools
    discover_mcp_tools()
    from api.agent_runtime import require_ai_agent_class  # the patched class chats use
    from api.agent_runtime import get_ai_agent_class
    agent_class = get_ai_agent_class() or require_ai_agent_class()
    toolsets = api.config._resolve_cli_toolsets()
else:
    from agent import shell_hooks
    from cron.scheduler import _init_cron_mcp_tools, _resolve_cron_enabled_toolsets
    from run_agent import AIAgent as agent_class
    shell_hooks.register_from_config(load_config(), accept_hooks=False)  # as the gateway does at start
    _init_cron_mcp_tools('probe')
    toolsets = _resolve_cron_enabled_toolsets({}, load_config())

agent = agent_class(enabled_toolsets=list(toolsets), **AGENT)

from model_tools import get_tool_definitions, handle_function_call  # noqa: E402
from tools.mcp_tool_schema import mcp_prefixed_tool_name  # noqa: E402

granted = list(agent.enabled_toolsets or [])
catalog = {d['function']['name']: d['function'] for d in get_tool_definitions(
    enabled_toolsets=granted, quiet_mode=True, skip_tool_search_assembly=True)}
sent = {t['function']['name'] for t in (agent.tools or [])}


def call(name, args):
    return handle_function_call(name, args, enabled_toolsets=granted)


for server in SERVERS:
    prefix = mcp_prefixed_tool_name(server, 'x')[:-1]
    names = sorted(n for n in catalog if n.startswith(prefix))
    check(bool(names), f'{server}: {len(names)} tools are granted to the agent')
    print(f'     [{path}] {server}: {len(sent.intersection(names))} of them are sent with each message')
    if server == 'finance-calc':
        name, args = prefix + 'calculate', {'expression': '6*7'}
    else:
        free = [n for n in names if not (catalog[n].get('parameters') or {}).get('required')]
        check(bool(free), f'{server}: has a tool that needs no argument')
        name, args = free[0], {}
    result = call(name, args)
    check('Blocked' not in result and '"error"' not in result[:200], f'{server}: {name} answered')
    if server == 'finance-calc':
        check('42' in result, f'{server}: the answer is right')

blocked = call(mcp_prefixed_tool_name('finance-calc', 'calculate'), {'expression': '/root/.hermes/.env'})
check('Blocked' in blocked, 'the secret guard blocks a call through an MCP tool')
