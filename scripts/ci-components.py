#!/usr/bin/env python3
"""Small conservative PR test selector; unknown paths select full validation."""
import argparse
import re
import subprocess

COMPONENTS = ('backup', 'auth', 'proxy', 'status', 'inference', 'hermes', 'doctor',
              'admin', 'secrets', 'persona', 'import', 'userns')
# Not validate.yml components. They decide whether the slow ARM64 Hermes image
# smoke in sast-checks.yml runs, and which of its two long persona steps do.
SMOKE = 'hermes_smoke'
SMOKE_PERSONA = 'smoke_persona'
SMOKE_IMPORT = 'smoke_import'
SMOKE_OUTPUTS = (SMOKE, SMOKE_PERSONA, SMOKE_IMPORT)
OUTPUTS = ('full',) + COMPONENTS + SMOKE_OUTPUTS

# Everything the smoke builds, runs or sources. test-ci-components.py follows
# the scripts from sast-checks.yml and fails when one is missing here.
SMOKE_IMAGE_INPUTS = re.compile(r"""
    hermes/.+
  | scripts/(?:test-hermes-capabilities\.sh|hermes-capabilities-probe\.py)
  | scripts/lib/secret-guard-integrity\.sh
  | \.github/workflows/sast-checks\.yml
  | scripts/ci-components\.py
""", re.X)
SMOKE_PERSONA_INPUTS = re.compile(r"""
    persona-apps/(?!canvas/).+
  | scripts/test-persona-hermes\.sh
  | scripts/(?:provision-persona|persona-hermes|persona-reconcile|persona-routes)\.sh
  | scripts/(?:bridge_firewall|matrix_record|persona-app-check|persona-files-account|persona-firewall|persona-keys|persona-matrix-hermes)\.py
  | scripts/lib/(?:haven-env|userns-base|persona-reservations)\.sh
""", re.X)
SMOKE_IMPORT_INPUTS = re.compile(
    r'scripts/(?:test-persona-import-hermes-image\.sh|persona-import-hermes-profile\.py)')
# Paths that select full validation but cannot reach the smoke. A path in
# neither list is unknown, so it runs the smoke too.
SMOKE_FREE = re.compile(r"""
    install\.sh | collect-diagnostics\.sh | \.env\.example
  | docker-compose\.yml(?:\.tmpl)?
  | (?:admin|deploy|docs|openhands|runpod|tests)/.+
  | persona-apps/canvas/.+
  | status/Caddyfile(?:\.tmpl)?
  | \.github/dependabot\.yml
  | \.github/workflows/(?:agent-context|deploy|pr-update-train|validate|[a-z-]+-arm64)\.yml
  | scripts/test-.+
  | scripts/(?:bootstrap|sandbox-firewall|uninstall|userns-init)\.sh
  | scripts/persona-(?:reconcile|unlock-boot)\.sh
  | scripts/(?:deploy|prune|tls)-[a-z-]+\.(?:sh|py)
  | scripts/lib/(?:admin-network|git-reason|installer-env-render
      |secret-guard-integrity|tls|userns-setup)\.sh
""", re.X)

PERSONA = re.compile(r"""
    persona-apps/.+
  | scripts/(?:test-)?provision-persona\.sh
  | scripts/(?:test-)?persona-(?:archive|delete|encrypt|hermes|restore|routes)\.sh
  | scripts/(?:test-)?persona-app-check\.py
  | scripts/(?:test-)?persona-matrix-hermes\.py
  | scripts/test-persona-(?:boot-units|boot-unlock|encryption|launcher)\.sh
  | scripts/test-canvas-persona-smoke\.sh
""", re.X)
IMPORT = re.compile(
    r'scripts/(?:persona-import-hermes-profile\.(?:py|sh)|test-persona-import-[a-z-]+\.(?:py|sh))')
USERNS = re.compile(r"""
    scripts/(?:rehearsal-userns|userns-cutover)\.sh
  | scripts/lib/rehearsal-(?:firewall|fscrypt)\.py
  | scripts/(?:test-)?persona-reown\.py
  | scripts/test-(?:rehearsal-userns\.sh|rehearsal-helpers\.py)
  | scripts/test-userns-(?:base|cutover|root|setup)\.sh
""", re.X)


def smoke_steps(path, full):
    """The smoke outputs one path turns on."""
    if path.endswith('.md'):
        return ()
    if SMOKE_PERSONA_INPUTS.fullmatch(path):
        return (SMOKE, SMOKE_PERSONA)
    if SMOKE_IMPORT_INPUTS.fullmatch(path):
        return (SMOKE, SMOKE_IMPORT)
    if SMOKE_IMAGE_INPUTS.fullmatch(path) or (full and not SMOKE_FREE.fullmatch(path)):
        return SMOKE_OUTPUTS
    return ()


def select(paths):
    """Union over the changed paths: one unknown path still selects everything."""
    result = dict.fromkeys(OUTPUTS, False)
    for path in paths:
        picked = select_path(path)
        result.update((key, True) for key in picked)
        result.update((key, True) for key in smoke_steps(path, 'full' in picked))
    return result


def select_path(path):
    selected = set()
    everything = {'full', *COMPONENTS}
    # Only prose and the two generated navigation maps are test-free.
    if path.endswith('.md') or path == 'LICENSE':
        return set()
    if path in (
        'scripts/check-agent-context.sh',
        'scripts/generate-agent-context.py',
        'scripts/test-check-agent-context.sh',
    ):
        # The required Agent context job runs the generator and its fixtures.
        return set()
    if path in ('status/Caddyfile', 'status/Caddyfile.tmpl'):
        # Shared routing/auth/backup API trust boundary, not just TLS syntax.
        return everything
    if path.startswith('backup/') or path in (
        'scripts/test-backup.sh', 'scripts/test-backup-system-units.sh',
        'scripts/test-backup-mode-timers.sh', 'scripts/test-backup-containers.sh',
    ):
        selected.update(('backup', 'status', 'doctor'))
    elif path.startswith('auth/') or path in (
        'scripts/reset-passwords.sh', 'scripts/test-reset-passwords.sh',
        'scripts/test-auth-render.sh', 'scripts/test-install-auth-env-leak.sh',
    ):
        selected.update(('auth', 'proxy'))
    elif path.startswith('openwebui/'):
        # The status wake probe and doctor consume the same mesh/API contract.
        selected.update(('inference', 'status', 'doctor'))
    elif path.startswith('caddy/') or path.startswith('scripts/test-tls-') or path in (
        'scripts/tls-check.sh',
        'scripts/test-b77-port80-dynamic.sh',
    ):
        selected.update(('proxy', 'auth'))
    elif path.startswith('status/') or path.startswith('scripts/test-status-'):
        # Status reads backup and wake state. Its contract tests cover those
        # consumers. Changes to shared routing still take the full path above.
        selected.add('status')
    elif path.startswith('hermes/') or path == 'scripts/test-secret-guard.sh':
        selected.add('hermes')
    elif path == 'doctor.sh' or path.startswith('scripts/test-doctor-'):
        selected.update(('doctor', 'backup', 'status', 'inference'))
    elif path.startswith('admin/web/') or path in (
        'admin/agent/haven-admin', 'admin/agent/haven_admin_agent.py',
        'admin/agent/test_haven_admin_agent.py',
    ):
        # The console's unit and Compose file are privileged wiring: full.
        selected.add('admin')
    elif path in ('scripts/haven-secrets.py', 'scripts/test-haven-secrets.py'):
        # The console runs the tool, the deploy wiring installs its timer (#572) and doctor reads its report (#650).
        # The persona delete, archive and restore fixtures load it through the Matrix tool (#631).
        selected.update(('secrets', 'admin', 'doctor', 'persona'))
    elif PERSONA.fullmatch(path):
        # persona-firewall.py, persona-keys.py, the boot scripts and the shared
        # libraries are isolation or deploy boundaries and stay full.
        selected.add('persona')
    elif IMPORT.fullmatch(path):
        selected.add('import')
    elif USERNS.fullmatch(path):
        selected.add('userns')
    else:
        # Shared paths, install/deploy, firewall/isolation, CI, new components:
        # intentionally no inference from directory names for these boundaries.
        return everything
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='exact PR base SHA; omitted means full suite')
    args = parser.parse_args()
    if args.base is None:
        result = dict.fromkeys(OUTPUTS, True)
    else:
        if not re.fullmatch(r'[0-9a-f]{40}', args.base):
            parser.error('base must be a full lowercase commit SHA')
        # No shell or path interpolation. Deleted/renamed paths are included on
        # both sides; NUL records preserve whitespace/newlines in Git filenames.
        raw = subprocess.check_output([
            'git', 'diff', '--name-only', '-z', '--no-renames', args.base, 'HEAD', '--',
        ])
        paths = raw.decode('utf-8', errors='surrogateescape').split('\0')
        result = select([path for path in paths if path])
    for key, value in result.items():
        print(f'{key}={str(value).lower()}')


if __name__ == '__main__':
    main()
