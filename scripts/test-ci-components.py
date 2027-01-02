#!/usr/bin/env python3
"""Offline selector and workflow safety regressions. No third-party modules."""
import importlib.util
import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('components', ROOT / 'scripts/ci-components.py')
COMPONENTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COMPONENTS)


class SelectionTests(unittest.TestCase):
    def selected(self, *paths):
        return {key for key, enabled in COMPONENTS.select(paths).items() if enabled}

    def test_representative_boundaries(self):
        cases = [
            (['backup/restore.sh'], {'backup', 'status', 'doctor'}),
            (['auth/app.py'], {'auth', 'proxy'}),
            (['README.md', 'docs/haven/ARCHITECTURE.md'], set()),
            (['status/app.py'], {'status'}),
            (['status/Dockerfile'], {'status'}),
            (['scripts/generate-agent-context.py', 'scripts/check-agent-context.sh',
              'scripts/test-check-agent-context.sh'], set()),
            (['openwebui/runpod_core.py'], {'inference', 'status', 'doctor'}),
            (['hermes/agent-hooks/secret-guard.py'], {'hermes', *COMPONENTS.SMOKE_OUTPUTS}),
            (['admin/web/haven_admin_web.py', 'admin/agent/haven_admin_agent.py'], {'admin'}),
            (['scripts/haven-secrets.py', 'scripts/test-haven-secrets.py'], {'secrets', 'admin', 'doctor', 'persona'}),
            (['scripts/persona-archive.sh', 'persona-apps/canvas/compose.yml'], {'persona'}),
            (['scripts/provision-persona.sh', 'persona-apps/GUIDE.md'],
             {'persona', 'hermes_smoke', 'smoke_persona'}),
            (['persona-apps/hermes/compose.yml'], {'persona', 'hermes_smoke', 'smoke_persona'}),
            (['persona-apps/GUIDE.md', 'hermes/README.md'], set()),
            (['scripts/persona-import-hermes-profile.sh'], {'import'}),
            (['scripts/persona-import-hermes-profile.py'], {'import', 'hermes_smoke', 'smoke_import'}),
            (['scripts/userns-cutover.sh', 'scripts/test-rehearsal-userns.sh'], {'userns'}),
            (['auth/app.py', 'backup/restore.sh'], {'auth', 'proxy', 'backup', 'status', 'doctor'}),
        ]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(self.selected(*paths), expected)

    def test_shared_unknown_security_and_ci_are_full(self):
        for path in ('scripts/lib/haven-env.sh', 'scripts/lib/tls.sh', 'scripts/lib/installer-env-render.sh',
                     'install.sh', 'docker-compose.yml',
                     '.github/workflows/agent-context.yml',
                     '.github/workflows/agent-context-committer.yml',
                     'scripts/sandbox-firewall.sh', '.github/workflows/validate.yml',
                     'scripts/ci-components.py', 'scripts/test-ci-components.py',
                     'deploy/haven-deploy@.service', '.env.example',
                     'status/Caddyfile', 'status/Caddyfile.tmpl',
                     'new-module/app.py', 'docs/haven/identity/inventory.py',
                     'admin/docker-compose.admin.yml', 'admin/agent/haven-admin-agent.service',
                     'admin/agent/new-helper.py', 'scripts/persona-new-tool.sh',
                     'scripts/persona-firewall.py', 'scripts/persona-keys.py',
                     'scripts/persona-reconcile.sh', 'scripts/lib/userns-base.sh',
                     'scripts/test-new-contract.sh', 'odd\nname.py'):
            with self.subTest(path=path):
                self.assertEqual(self.selected(path) - set(COMPONENTS.SMOKE_OUTPUTS),
                                 set(('full',) + COMPONENTS.COMPONENTS))

    def test_hermes_smoke_runs_for_its_inputs_and_unknown_paths(self):
        for path in ('hermes/Dockerfile', '.github/workflows/sast-checks.yml',
                     'scripts/ci-components.py', 'scripts/persona-firewall.py',
                     'scripts/lib/userns-base.sh', 'scripts/test-persona-hermes.sh',
                     'new-module/app.py', 'scripts/new-tool.sh', 'scripts/lib/new.sh',
                     '.github/workflows/new.yml', 'odd\nname.py'):
            with self.subTest(path=path):
                self.assertIn(COMPONENTS.SMOKE, self.selected(path))
        for path in ('install.sh', 'docker-compose.yml', 'admin/web/haven_admin_web.py',
                     'scripts/haven-secrets.py', 'scripts/test-install-health.sh',
                     '.github/workflows/validate.yml', 'status/Caddyfile', 'README.md'):
            with self.subTest(path=path):
                self.assertNotIn(COMPONENTS.SMOKE, self.selected(path))
        self.assertIn(COMPONENTS.SMOKE, self.selected('install.sh', 'hermes/Dockerfile'))
        # The image, the workflow and anything unknown run the whole smoke.
        for path in ('hermes/Dockerfile', '.github/workflows/sast-checks.yml', 'new-module/app.py'):
            self.assertTrue(set(COMPONENTS.SMOKE_OUTPUTS) <= self.selected(path), path)

    def test_change_detector_script(self):
        # Runs the detector step itself in a scratch repository.
        sast = (ROOT / '.github/workflows/sast-checks.yml').read_text()
        body = sast.split('        id: detect\n        run: |\n', 1)[1].split('\n\n', 1)[0]
        body = '\n'.join(line[10:] for line in body.splitlines())
        keys = ('hermes_image', 'canvas_app', 'smoke_persona', 'smoke_import')

        def detect(path, event='pull_request'):
            with tempfile.TemporaryDirectory() as tmp:
                def git(*args):
                    return subprocess.check_output(
                        ['git', '-C', tmp, '-c', 'user.name=fixture', '-c', 'commit.gpgsign=false',
                         '-c', 'user.email=fixture@example.test', *args],
                        stderr=subprocess.DEVNULL).decode().strip()
                git('init', '-q')
                scripts = Path(tmp) / 'scripts'
                scripts.mkdir()
                (scripts / 'ci-components.py').write_text((ROOT / 'scripts/ci-components.py').read_text())
                git('add', '.')
                git('commit', '-qm', 'base')
                base = git('rev-parse', 'HEAD')
                changed = Path(tmp) / path
                changed.parent.mkdir(parents=True, exist_ok=True)
                changed.write_text('changed')
                git('add', '.')
                git('commit', '-qm', 'change')
                output = Path(tmp) / 'output'
                script = body.replace('/tmp/', tmp + '/')
                subprocess.run(['bash', '-euo', 'pipefail', '-c', script], cwd=tmp, check=True,
                               capture_output=True,
                               env=dict(os.environ, EVENT_NAME=event, BASE_SHA=base,
                                        GITHUB_OUTPUT=str(output)))
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(set(values), set(keys))
            return tuple(values[key] == 'true' for key in keys)

        self.assertEqual(detect('hermes/Dockerfile'), (True, False, True, True))
        self.assertEqual(detect('scripts/persona-hermes.sh'), (True, True, True, False))
        self.assertEqual(detect('scripts/persona-import-hermes-profile.py'), (True, False, False, True))
        self.assertEqual(detect('admin/web/haven_admin_web.py'), (False, False, False, False))
        self.assertEqual(detect('README.md'), (False, False, False, False))
        self.assertEqual(detect('new-module/app.py'), (True, False, True, True))
        self.assertEqual(detect('README.md', event='schedule'), (True, True, True, True))
        self.assertIn("if: needs.changes.outputs.smoke_persona != 'false'", sast)
        self.assertIn("if: needs.changes.outputs.smoke_import != 'false'", sast)

    @staticmethod
    def repository_references():
        """Return a function listing the tracked files that some text names."""
        files = [f for f in subprocess.check_output(
            ['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0') if f]
        names = {}
        for path in files:
            names.setdefault(path.rsplit('/', 1)[-1], []).append(path)
        # A bare name counts when it is a file name used only once in the tree.
        unique = {name: paths[0] for name, paths in names.items()
                  if '.' in name and len(paths) == 1}

        def references(text):
            code = '\n'.join(line for line in text.splitlines()
                             if not line.lstrip().startswith('#'))
            found = {path for path in files if path in code}
            words = set(re.findall(r'[\w@.-]+', code))
            return found | {path for name, path in unique.items() if name in words}
        return references

    def test_hermes_smoke_inputs_cover_the_scripts_it_runs(self):
        # Scripts named only in messages or docstrings of a smoke script. Systemd
        # units are skipped too: haven-env.sh holds their names, not their files.
        # The reconcile and route writer only warn when the owner map fails, so
        # the smoke cannot check persona-owner.py.
        not_run = {
            'scripts/persona-owner.py',
            'scripts/persona-import-hermes-profile.sh',
            'scripts/persona-archive.sh', 'scripts/persona-restore.sh',
        }
        references = self.repository_references()
        smoke = (ROOT / '.github/workflows/sast-checks.yml').read_text().split(
            '  hermes-nonroot-smoke:\n', 1)[1].split('\n  canvas-persona-smoke:\n', 1)[0]
        reached = {}
        for step in re.split(r'^      - name: ', smoke, flags=re.M)[1:]:
            condition = re.search(r'^        if: needs\.changes\.outputs\.(\w+)', step, re.M)
            output = condition[1] if condition else COMPONENTS.SMOKE
            todo, seen = references(step), reached.setdefault(output, set())
            while todo:
                path = todo.pop()
                if path in seen or path in not_run or path.endswith(('.md', '.service', '.timer')):
                    continue
                seen.add(path)
                if path.startswith('scripts/'):
                    todo |= references((ROOT / path).read_text())
        self.assertEqual(set(reached), set(COMPONENTS.SMOKE_OUTPUTS))
        self.assertIn('scripts/lib/userns-base.sh', reached['smoke_persona'])
        self.assertIn('scripts/persona-app-check.py', reached['smoke_persona'])
        self.assertIn('scripts/persona-import-hermes-profile.py', reached['smoke_import'])
        for output, paths in reached.items():
            for path in sorted(paths):
                with self.subTest(output=output, path=path):
                    self.assertTrue({COMPONENTS.SMOKE, output} <= self.selected(path))

    def test_narrow_components_select_every_test_that_names_the_file(self):
        # A test that starts using an admin, secrets, persona, import or userns
        # file must also run when that file changes.
        narrow = {'admin', 'secrets', 'persona', 'import', 'userns'}
        references = self.repository_references()
        workflow = (ROOT / '.github/workflows/validate.yml').read_text()
        checked = 0
        for block in re.split(r'^      - name: ', workflow, flags=re.M)[1:]:
            condition = re.search(r'^        if: (.+)$', block, re.M)
            enabled = set(re.findall(r'outputs\.(\w+) ==', condition[1])) if condition else set()
            if not enabled:
                continue
            todo, seen, used = references(block.split('        run:')[-1]), set(), set()
            used |= todo
            while todo:
                path = todo.pop()
                # Follow test scripts, including the ones a test runs.
                if path in seen or not re.search(r'/test[-_][^/]+\.(py|sh)$', path):
                    continue
                seen.add(path)
                found = references((ROOT / path).read_text())
                used |= found
                todo |= found
            for path in sorted(used):
                flags = self.selected(path)
                if 'full' not in flags and flags & narrow:
                    checked += 1
                    with self.subTest(step=block.splitlines()[0], path=path):
                        self.assertTrue(flags & enabled)
        self.assertGreater(checked, 50)

    def test_cli_git_diff_deletion_rename_and_invalid_base(self):
        script = str(ROOT / 'scripts/ci-components.py')
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], stderr=subprocess.DEVNULL).decode().strip()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.test')
            git('config', 'commit.gpgsign', 'false')
            path = Path(tmp) / 'backup/restore.sh'
            path.parent.mkdir()
            path.write_text('fixture')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            path.rename(Path(tmp) / 'README.md')
            git('add', '-A')
            git('commit', '-qm', 'rename code to docs')
            result = subprocess.run(['python3', script, '--base', base], cwd=tmp, capture_output=True, text=True, check=True)
            self.assertIn('backup=true\n', result.stdout)
            self.assertIn('full=false\n', result.stdout)
            for bad in ('', '--output=bad', 'a' * 40):
                result = subprocess.run(['python3', script, '--base', bad], cwd=tmp, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b'')
            result = subprocess.check_output(['python3', script], cwd=tmp, text=True)
            self.assertIn('full=true\n', result)

    def test_selected_workflow_steps(self):
        workflow = (ROOT / '.github/workflows/validate.yml').read_text()
        blocks = re.split(r'^      - name: ', workflow, flags=re.M)[1:]

        def steps(path):
            flags = COMPONENTS.select([path])
            names = set()
            for block in blocks:
                condition = re.search(r'^        if: (.+)$', block, re.M)
                components = re.findall(
                    r"steps.components.outputs.(\w+) == 'true'", condition[1]) if condition else []
                if not components or any(flags[key] for key in components):
                    names.add(block.splitlines()[0])
            return names

        backup = steps('backup/restore.sh')
        self.assertTrue({'Backup script fixture tests', 'Backup mode / timer tests',
                         'Desired-state deployment tests',
                         'Private Backups socket tests'}.issubset(backup))
        self.assertNotIn('Pipe behavioural tests', backup)
        self.assertNotIn('Auth service tests', backup)
        auth = steps('auth/app.py')
        self.assertTrue({'Auth service tests', 'Auth render tests',
                         'Install auth env-leak tests',
                         'Validate rendered Caddyfiles with real Caddy (TLS x auth matrix)',
                         'Assert proxy allowlist is intact'}.issubset(auth))
        self.assertNotIn('Backup script fixture tests', auth)
        status = steps('status/app.py')
        self.assertTrue({'Private Backups socket tests', 'GPU pod wake-readiness tile tests',
                         'Desired-state deployment tests', 'Compose schema check'}.issubset(status))
        self.assertTrue({'Backup script fixture tests',
                         'B77 port-80 redirect-only dynamic tests', 'Auth service tests',
                         'Pipe behavioural tests'}.isdisjoint(status))
        docs = steps('README.md')
        self.assertEqual(steps('scripts/generate-agent-context.py'), docs)
        self.assertIn('Assert no secrets are tracked', docs)
        self.assertIn('Shell syntax check', docs)
        self.assertFalse(any('fixture tests' in name or 'Doctor ' in name for name in docs))
        for path in ('scripts/lib/haven-env.sh', '.github/workflows/validate.yml'):
            self.assertEqual(len(steps(path)), len(blocks))
        for label, path in (('backup', 'backup/restore.sh'), ('auth', 'auth/app.py'),
                            ('status', 'status/app.py'),
                            ('docs', 'README.md'), ('shared', 'scripts/lib/haven-env.sh')):
            print(f'{label}: {len(steps(path))}/{len(blocks)} validation steps selected')

    def test_every_step_runs_in_exactly_one_group(self):
        # The groups run as parallel matrix jobs. A test step without a group,
        # or with a group that is not in the matrix, must fail here.
        workflow = (ROOT / '.github/workflows/validate.yml').read_text()
        groups = re.search(r'^        group: \[(.+)\]$', workflow, re.M)[1].split(', ')
        self.assertIn('fail-fast: false', workflow)
        self.assertNotIn('exclude:', workflow)
        self.assertEqual(len(groups), len(set(groups)))
        shared, used = [], set()
        for block in re.split(r'^      - name: ', workflow, flags=re.M)[1:]:
            name = block.splitlines()[0]
            condition = re.search(r'^        if: (.+)$', block, re.M)
            if not condition or 'matrix.' not in condition[1]:
                shared.append(name)
                continue
            with self.subTest(step=name):
                # Parentheses matter: && binds tighter than || in expressions.
                match = re.fullmatch(
                    r"matrix\.group == '(\w+)'"
                    r"(?: && (?:steps\.components\.outputs\.\w+ == 'true'"
                    r"|\(steps\.components\.outputs\.\w+ == 'true'"
                    r"(?: \|\| steps\.components\.outputs\.\w+ == 'true')+\)))?",
                    condition[1])
                self.assertIsNotNone(match, condition[1])
                self.assertIn(match[1], groups)
                used.add(match[1])
        self.assertEqual(used, set(groups))
        self.assertEqual([name.split(' $')[0] for name in shared],
                         ['Checkout', 'Select component tests', 'PR checkout', 'Set up Python'])

    def test_aggregate_gate_fails_closed(self):
        workflow = (ROOT / '.github/workflows/sast-checks.yml').read_text()
        gate = workflow.split('      - name: Require every check to succeed\n', 1)[1]
        body = gate.split('        run: |\n', 1)[1]
        body = '\n'.join(line[10:] for line in body.splitlines())
        keys = re.findall(r'\$\{\{ (.*?) \}\}', body)
        defaults = {key: 'success' for key in keys}
        defaults['needs.changes.outputs.hermes_image'] = 'true'
        defaults['needs.changes.outputs.canvas_app'] = 'true'

        def run(overrides):
            values = dict(defaults, **overrides)
            script = re.sub(r'\$\{\{ (.*?) \}\}', lambda m: values[m[1]], body)
            return subprocess.run(['bash', '-euo', 'pipefail', '-c', script],
                                  capture_output=True).returncode

        self.assertEqual(run({}), 0)
        self.assertEqual(run({'needs.changes.outputs.hermes_image': 'false',
                              'needs.hermes-nonroot-smoke.result': 'skipped'}), 0)
        # #564: the Canvas persona smoke follows the same rule as the Hermes smoke.
        self.assertEqual(run({'needs.changes.outputs.canvas_app': 'false',
                              'needs.canvas-persona-smoke.result': 'skipped'}), 0)
        self.assertNotEqual(run({'needs.changes.outputs.canvas_app': 'false'}), 0)
        self.assertNotEqual(run({'needs.changes.outputs.canvas_app': ''}), 0)
        self.assertNotEqual(run({'needs.changes.outputs.canvas_app': 'true',
                                 'needs.canvas-persona-smoke.result': 'skipped'}), 0)
        for state in ('failure', 'cancelled', 'skipped', ''):
            for key in keys:
                if key.endswith('.result'):
                    with self.subTest(state=state, key=key):
                        self.assertNotEqual(run({key: state}), 0)
        self.assertNotEqual(run({'needs.changes.outputs.hermes_image': ''}), 0)
        self.assertIn('canvas-persona-smoke', workflow.split('  gate:\n', 1)[1].split('needs: [', 1)[1].split(']', 1)[0])

    def test_workflow_contract(self):
        workflow = (ROOT / '.github/workflows/validate.yml').read_text()
        sast = (ROOT / '.github/workflows/sast-checks.yml').read_text()
        deploy = (ROOT / '.github/workflows/deploy.yml').read_text()
        self.assertIn('default: false', workflow)
        self.assertIn('changed_only: true', sast)
        self.assertNotIn('changed_only:', deploy)
        self.assertIn('python3 scripts/test-ci-components.py', workflow)
        self.assertIn('name: Security & SAST gate', sast)
        self.assertIn('if: ${{ always() }}', sast)
        self.assertNotIn('workflow_run:', sast)
        smoke = sast.split('  hermes-nonroot-smoke:\n', 1)[1]
        self.assertIn("!cancelled() && needs.changes.result == 'success'", smoke)
        # Every narrowed step includes the conservative full fallback. Each
        # component has actual executable consumers, not just detector outputs.
        for line in workflow.splitlines():
            if line.strip().startswith('if:') and 'steps.components.outputs' in line:
                self.assertIn("steps.components.outputs.full == 'true'", line)
        self.assertIn("grep -qx 'hermes_smoke=true'", sast)
        for component in COMPONENTS.COMPONENTS:
            self.assertIn(f"steps.components.outputs.{component} == 'true'", workflow)

    def test_non_pr_source_validation_always_runs_full(self):
        # Execute the real workflow shell, without GitHub or a production host.
        # The same SAST caller opts into scoped PR tests. Every non-PR
        # event must stay full, independently of the input or PR base.
        workflow = (ROOT / '.github/workflows/validate.yml').read_text()
        block = workflow.split('      - name: Select component tests\n', 1)[1]
        body = block.split('        run: |\n', 1)[1].split('      - name:', 1)[0]
        body = '\n'.join(line[10:] for line in body.splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'output'
            for event in ('push', 'workflow_dispatch', 'schedule'):
                for changed_only in ('false', 'true'):
                    with self.subTest(event=event, changed_only=changed_only):
                        output.write_text('')
                        result = subprocess.run(
                            ['bash', '-euo', 'pipefail', '-c', body], cwd=ROOT,
                            env=dict(os.environ, EVENT_NAME=event,
                                     CHANGED_ONLY=changed_only, BASE_SHA='invalid',
                                     GITHUB_OUTPUT=str(output)),
                            capture_output=True, text=True, check=True)
                        expected = {f'{key}=true' for key in COMPONENTS.OUTPUTS}
                        self.assertEqual(set(result.stdout.splitlines()), expected)
                        self.assertEqual(set(output.read_text().splitlines()), expected)


if __name__ == '__main__':
    unittest.main()
