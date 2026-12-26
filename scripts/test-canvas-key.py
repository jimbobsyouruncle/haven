#!/usr/bin/env python3
"""Steps of test-canvas-persona-smoke.sh for Haven's Canvas key (#600). Not a test on its own.

It runs the real CanvasManager and Host from haven-secrets.py against the running container of the
fixture persona. Only OpenRouter's key API and the Pi device key are stand-ins (from
test-haven-secrets.py), kept in CANVAS_KEY_STATE between steps. It prints fixed words, a
connection ID or a digest, never a key.
"""
import hashlib
import importlib.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATE, PERSONA = os.environ['CANVAS_KEY_STATE'], os.environ['CANVAS_KEY_PERSONA']
spec = importlib.util.spec_from_file_location('secrets_fixtures', os.path.join(HERE, 'test-haven-secrets.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
hs = fixtures.hs


class Host(hs.Host):
    def identity(self, persona):       # the fixture persona is not provisioned
        return None


def raises(error, call):
    try:
        call()
    except error:
        return
    raise SystemExit(f'Expected {error.__name__}.')


def active_key(server):
    """The key in Canvas's active settings, read inside the container."""
    program = ('const k=require("fs").readFileSync("/persona/.openhands/agent-canvas/api-key.txt","utf8").trim();'
               'fetch("http://127.0.0.1:18000/api/settings",{headers:{"X-Session-API-Key":k,"X-Expose-Secrets":"plaintext"}})'
               '.then(r=>r.json()).then(s=>process.stdout.write(s.agent_settings.llm.api_key||""))')
    return subprocess.run(['docker', 'exec', server, 'node', '-e', program], capture_output=True, check=True).stdout.decode()


def main(step):
    if not os.path.isdir(STATE):
        os.mkdir(STATE, 0o700)
        os.mkdir(os.path.join(STATE, 'store'), 0o700)
    store = hs.Store(os.path.join(STATE, 'store'), device_key_reader=lambda: fixtures.DEVICE, owner_uid=os.geteuid())
    if not store.get('secret', 'openrouter-management'):
        store.put('secret', 'openrouter-management', {'value': fixtures.MANAGEMENT})
    provider = fixtures.FakeProvider(os.path.join(STATE, 'provider.json'))
    manager = hs.CanvasManager(store, provider, Host())
    entry = store.get('secret', hs.APP_PREFIX['canvas'] + PERSONA) or {}
    if step == 'create':
        assert manager.rotate(PERSONA, create=True) == 'created'
    elif step == 'rotate':
        assert manager.rotate(PERSONA) == 'rotated'
        assert not provider.accepts(entry['value']) and len(provider.keys) == 1
    elif step == 'take-over':
        assert manager.rotate(PERSONA, take_over=True) == 'rotated'
    elif step == 'refuses-outside-change':
        raises(hs.ExternalChange, lambda: manager.rotate(PERSONA))
    elif step == 'refuses-while-down':
        raises(hs.NotReady, lambda: manager.rotate(PERSONA))
        assert provider.accepts(entry['value']) and len(provider.keys) == 1
    elif step == 'idle':
        return 0 if manager.state(PERSONA)[0] == 0 else 1
    elif step == 'connection':
        print(manager.state(PERSONA)[1]['id'])     # from Canvas, not from the record that holds the key
    elif step == 'digest':
        print(hashlib.sha256(entry['value'].encode()).hexdigest())
    elif step == 'active-copy':
        server = Host().containers(PERSONA, 'canvas')[0].decode()
        assert active_key(server) == entry['value'], 'The active settings hold another key.'
    elif step == 'no-leak':
        log = sys.stdin.read()
        assert 'NEWCANARY' not in log and fixtures.MANAGEMENT not in log, 'A key value appears in the container log.'
    else:
        raise SystemExit('Unknown step.')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
