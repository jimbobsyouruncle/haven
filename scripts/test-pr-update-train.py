#!/usr/bin/env python3
"""Offline tests for .github/workflows/pr-update-train.yml.

The workflow's single run: script is extracted from the YAML and executed with
bash against a fake `gh` that serves fixture API state and records each call.
No network, no token, no GitHub. Static checks pin the security shape: no
pull_request or pull_request_target trigger (it runs after "Deploy Control
Plane" completes), no checkout, a GITHUB_TOKEN limited to actions: read, and
the PAT only through the main-only environment. Behaviour checks cover the
deploy gate: the train advances only after the deploy of main succeeded.

Usage: python3 scripts/test-pr-update-train.py   (exit 0 pass, 1 failure)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, '.github', 'workflows', 'pr-update-train.yml')
REPO = 'owner/repo'
MAIN = 'a' * 40
CHECKS = ('Check agent context maps', 'Security & SAST gate')
ACTIONS_APP = 15368

FAKE_GH = r'''
import json, os, sys
state = json.load(open(os.environ['FAKE_GH_STATE']))
args = sys.argv[1:]
assert args[0] == 'api', args
method, jq, fields, path, paginate = 'GET', None, {}, None, False
i = 1
while i < len(args):
    a = args[i]
    if a == '-X':
        method = args[i + 1]; i += 2
    elif a == '--jq':
        jq = args[i + 1]; i += 2
    elif a in ('-f', '-F'):
        k, v = args[i + 1].split('=', 1); fields[k] = v; i += 2
    elif a == '--paginate':
        paginate = True; i += 1
    else:
        assert path is None, args
        path = a; i += 1
with open(os.environ['FAKE_GH_LOG'], 'a') as log:
    log.write(json.dumps({'method': method, 'path': path, 'fields': fields,
                          'token': os.environ.get('GH_TOKEN', '')}) + '\n')
repo = 'repos/' + state['repo'] + '/'
assert path.startswith(repo), path
rest = path[len(repo):]
parts = rest.split('/')

def fail(message, code):
    print(json.dumps({'message': message}))
    print('gh: %s (HTTP %d)' % (message, code), file=sys.stderr)
    sys.exit(1)

if method == 'GET' and rest == 'actions/workflows/deploy.yml/runs':
    assert fields.get('head_sha') == state['main'] and fields.get('event') == 'push' \
        and fields.get('branch') == 'main', fields
    out = {'workflow_runs': state['deploy']}
elif method == 'GET' and rest == 'git/ref/heads/main':
    out = {'object': {'sha': state['main']}}
elif method == 'GET' and rest.startswith('pulls?'):
    assert paginate and 'base=main' in rest and 'direction=asc' in rest, rest
    out = state['pulls']
elif method == 'GET' and parts[0] == 'compare':
    base, head = parts[1].split('...')
    assert base == state['main'], base
    out = {'behind_by': state['behind'][head]}
elif method == 'GET' and parts[0] == 'commits' and parts[2] == 'check-runs':
    assert fields.get('filter') == 'latest', fields
    runs = [r for r in state['checks'].get(parts[1], [])
            if r['name'] == fields['check_name']]
    out = {'total_count': len(runs), 'check_runs': runs}
elif method == 'PUT' and parts[0] == 'pulls' and parts[2] == 'update-branch':
    result = state['update'].get(parts[1], 'ok')
    if result == 'conflict':
        fail('merge conflict between base and head', 422)
    if result == 'moved':
        fail("expected head sha didn't match current head ref.", 422)
    if result == 'forbidden':
        fail('Resource not accessible by personal access token', 403)
    out = {'message': 'Updating pull request branch.'}
elif method in ('POST', 'DELETE') and parts[0] == 'issues':
    out = {}
else:
    raise SystemExit('fake gh: unexpected call %s %s' % (method, path))
if jq is not None:
    for key in jq.strip('.').split('.'):
        out = out[key]
    print(out)
else:
    print(json.dumps(out))
'''


def run_script():
    """Return the bash body of the workflow's only run: step."""
    lines = open(WORKFLOW, encoding='utf-8').read().splitlines()
    starts = [n for n, line in enumerate(lines) if line.strip() == 'run: |']
    assert len(starts) == 1, 'expected exactly one run: | block'
    indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip()) + 2
    body = []
    for line in lines[starts[0] + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:] if line.strip() else '')
    return '\n'.join(body) + '\n'


def job_env():
    """Literal (non-expression) values of the job's env: block."""
    env, inside = {}, False
    for line in open(WORKFLOW, encoding='utf-8').read().splitlines():
        if line == '    env:':
            inside = True
            continue
        if inside:
            if not line.startswith('      '):
                break
            m = re.match(r'\s+([A-Z_]+):\s*"?([^"#]*)"?\s*$', line)
            if m and '${{' not in m.group(2):
                env[m.group(1)] = m.group(2).strip()
    return env


def pr(number, sha, auto=True, draft=False, fork=False, labels=()):
    return {
        'number': number, 'draft': draft,
        'auto_merge': {'merge_method': 'merge'} if auto else None,
        'head': {'sha': sha, 'repo': {'full_name': 'someone/fork' if fork else REPO}},
        'labels': [{'name': name} for name in labels],
    }


def checks(conclusion='success', status='completed', app=ACTIONS_APP, names=CHECKS):
    return [{'name': n, 'status': status, 'conclusion': conclusion if status == 'completed' else None,
             'app': {'id': app}} for n in names]


SHA = {n: format(n, 'x') * 40 for n in range(1, 10)}


def deploy_run(conclusion='success', status='completed', run_id=77):
    return [{'id': run_id, 'status': status,
             'conclusion': conclusion if status == 'completed' else None}]


class Harness:
    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        fake = os.path.join(self.tmp, 'fake_gh.py')
        with open(fake, 'w', encoding='utf-8') as f:
            f.write(FAKE_GH)
        # gh is a shell function, so no file needs an executable mode. Bash
        # resolves functions before PATH, including in $(...) and pipelines.
        self.script = os.path.join(self.tmp, 'run.sh')
        with open(self.script, 'w', encoding='utf-8') as f:
            f.write('gh() { "$FAKE_GH_PYTHON" "$FAKE_GH" "$@"; }\n' + run_script())
        self.fake = fake
        self.env_values = job_env()

    def run(self, pulls, behind=None, check_map=None, update=None, token='fixture-token',
            deploy=None):
        state_path = os.path.join(self.tmp, 'state.json')
        log_path = os.path.join(self.tmp, 'calls.log')
        if os.path.exists(log_path):
            os.remove(log_path)
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'repo': REPO, 'main': MAIN, 'pulls': pulls, 'behind': behind or {},
                       'checks': check_map or {}, 'update': update or {},
                       'deploy': deploy_run() if deploy is None else deploy}, f)
        env = {
            'PATH': os.environ.get('PATH', ''),
            'HOME': self.tmp, 'REPO': REPO, 'GH_TOKEN': token,
            'DEPLOY_READ_TOKEN': 'read-token', 'GITHUB_STEP_SUMMARY': os.devnull,
            'FAKE_GH_PYTHON': sys.executable, 'FAKE_GH': self.fake,
            'FAKE_GH_STATE': state_path, 'FAKE_GH_LOG': log_path,
        }
        env.update(self.env_values)
        proc = subprocess.run(['bash', self.script], env=env, capture_output=True, text=True,
                              timeout=60, check=False)
        calls = []
        if os.path.exists(log_path):
            with open(log_path, encoding='utf-8') as f:
                calls = [json.loads(line) for line in f]
        return proc, calls


def writes(calls):
    return [(c['method'], c['path'].split('/', 3)[3], c['fields']) for c in calls
            if c['method'] != 'GET']


def put(number, sha):
    return ('PUT', f'pulls/{number}/update-branch', {'expected_head_sha': sha})


LABEL = ('POST', 'issues/{}/labels', {'labels[]': 'needs-update'})


def label(number):
    return (LABEL[0], LABEL[1].format(number), LABEL[2])


def comment(calls, number):
    return [c for c in calls if c['method'] == 'POST' and c['path'].endswith(f'/issues/{number}/comments')]


def unlabel(number):
    return ('DELETE', f'issues/{number}/labels/needs-update', {})


FAILURES = []


def case(name, condition, proc=None):
    if condition:
        print('PASS:', name)
    else:
        FAILURES.append(name)
        print('FAIL:', name, file=sys.stderr)
        if proc is not None:
            print(textwrap.indent(proc.stdout + proc.stderr, '    '), file=sys.stderr)


def static_checks():
    text = open(WORKFLOW, encoding='utf-8').read()
    trigger = text.split('\npermissions:', 1)[0].split('\non:', 1)[1]
    case('static: triggers are Deploy Control Plane completion on main and workflow_dispatch only',
         re.findall(r'^  (\w+):', trigger, re.M) == ['workflow_run', 'workflow_dispatch']
         and 'workflows: [ "Deploy Control Plane" ]' in trigger
         and 'types: [ completed ]' in trigger and 'branches: [ "main" ]' in trigger)
    case('static: deploy workflow name matches deploy.yml',
         re.search(r'^name: Deploy Control Plane$',
                   open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml'),
                        encoding='utf-8').read(), re.M) is not None
         and job_env().get('DEPLOY_WORKFLOW') == 'deploy.yml')
    case('static: only push-triggered deploy runs start the train',
         "github.event.workflow_run.event == 'push'" in text)
    case('static: no pull_request_target anywhere outside comments',
         all('pull_request_target' not in line.split('#', 1)[0] for line in text.splitlines()))
    case('static: GITHUB_TOKEN gets only actions: read, at job level',
         re.search(r'^permissions: \{\}$', text, re.M) and text.count('permissions:') == 2
         and re.search(r'^    permissions:\n      actions: read\n    runs-on:', text, re.M)
         and 'DEPLOY_READ_TOKEN: ${{ github.token }}' in text)
    case('static: no checkout or third-party action', 'uses:' not in text)
    case('static: PAT only via the pr-update-train environment',
         text.count('secrets.') == 1 and 'GH_TOKEN: ${{ secrets.PR_UPDATE_TOKEN }}' in text
         and re.search(r'^    environment: pr-update-train$', text, re.M))
    case('static: never merges or enables auto-merge',
         not re.search(r'/merge\b|enablePullRequestAutoMerge|graphql', run_script()))
    case('static: job only runs on main', "github.ref == 'refs/heads/main' &&" in text)
    case('static: no expression is interpolated into the run script',
         '${{' not in run_script())
    provenance = open(os.path.join(ROOT, 'scripts', 'deploy-provenance.py'), encoding='utf-8').read()
    m = re.search(r'^REQUIRED_CHECKS = \((.*)\)$', provenance, re.M)
    names = tuple(re.findall(r"'([^']+)'", m.group(1))) if m else ()
    case('static: required check names match deploy-provenance.py',
         tuple(job_env().get('REQUIRED_CHECKS', '').split('|')) == names == CHECKS)


def behaviour_checks(h):
    proc, calls = h.run([pr(1, SHA[1])], token='')
    case('no token: notice, exit 0, no API call',
         proc.returncode == 0 and not calls and 'PR_UPDATE_TOKEN is not set' in proc.stdout, proc)

    proc, calls = h.run([pr(1, SHA[1], auto=False), pr(2, SHA[2], draft=True),
                         pr(3, SHA[3], fork=True)])
    case('no eligible PR (no auto-merge, draft, fork): no write',
         proc.returncode == 0 and writes(calls) == [], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 3, SHA[2]: 5})
    case('two behind PRs: only the oldest is updated, with expected_head_sha',
         proc.returncode == 0 and writes(calls) == [put(1, SHA[1])], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5},
                        check_map={SHA[1]: checks(status='in_progress')})
    case('up-to-date PR with pending checks is in flight: no update',
         proc.returncode == 0 and writes(calls) == [] and 'in flight' in proc.stdout, proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5})
    case('up-to-date PR whose checks have not started is in flight',
         proc.returncode == 0 and writes(calls) == [], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5},
                        check_map={SHA[1]: checks()})
    case('up-to-date green PR is in flight (auto-merge lands it)',
         proc.returncode == 0 and writes(calls) == [], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5},
                        check_map={SHA[1]: checks()[:1] + checks('failure')[1:]})
    case('up-to-date PR with a failed required check is skipped; next is updated',
         proc.returncode == 0 and writes(calls) == [put(2, SHA[2])], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5},
                        check_map={SHA[1]: checks('cancelled')})
    case('cancelled required check counts as failed, not in flight',
         proc.returncode == 0 and writes(calls) == [put(2, SHA[2])], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 0, SHA[2]: 5},
                        check_map={SHA[1]: checks('failure', app=999)})
    case('a check from another app is ignored (still pending, in flight)',
         proc.returncode == 0 and writes(calls) == [], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 2, SHA[2]: 5},
                        update={'1': 'conflict'})
    case('conflict: label + one comment, next PR updated, exit 0',
         proc.returncode == 0
         and [w for w in writes(calls) if 'comments' not in w[1]]
         == [put(1, SHA[1]), label(1), put(2, SHA[2])]
         and len(comment(calls, 1)) == 1, proc)

    proc, calls = h.run([pr(1, SHA[1], labels=('needs-update',)), pr(2, SHA[2])],
                        behind={SHA[1]: 2, SHA[2]: 5}, update={'1': 'conflict'})
    case('conflict already labelled: no second label or comment',
         proc.returncode == 0 and writes(calls) == [put(1, SHA[1]), put(2, SHA[2])], proc)

    proc, calls = h.run([pr(1, SHA[1], labels=('needs-update',))], behind={SHA[1]: 2})
    case('labelled PR that now updates cleanly loses the label',
         proc.returncode == 0 and writes(calls) == [put(1, SHA[1]), unlabel(1)], proc)

    proc, calls = h.run([pr(1, SHA[1], labels=('needs-update',))], behind={SHA[1]: 0},
                        check_map={SHA[1]: checks(status='queued')})
    case('labelled PR fixed by hand (up to date) loses the label',
         proc.returncode == 0 and writes(calls) == [unlabel(1)], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 2, SHA[2]: 5},
                        update={'1': 'moved'})
    case('head moved during update: notice, stop, no label',
         proc.returncode == 0 and writes(calls) == [put(1, SHA[1])], proc)

    proc, calls = h.run([pr(1, SHA[1]), pr(2, SHA[2])], behind={SHA[1]: 2, SHA[2]: 5},
                        update={'1': 'forbidden'})
    case('unexpected API error fails the run without touching other PRs',
         proc.returncode != 0 and writes(calls) == [put(1, SHA[1])]
         and '::error::' in proc.stdout and 'click Update branch on #1' in proc.stdout, proc)

    # Deploy gate.
    for status in ('queued', 'in_progress'):
        proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3},
                            deploy=deploy_run(status=status))
        case(f'deploy of main {status}: wait, no PR read or write',
             proc.returncode == 0 and writes(calls) == []
             and not [c for c in calls if 'pulls' in c['path']], proc)

    for conclusion in ('failure', 'cancelled', 'timed_out'):
        proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3},
                            deploy=deploy_run(conclusion))
        case(f'deploy of main {conclusion}: train paused with a warning, no write',
             proc.returncode == 0 and writes(calls) == []
             and '::warning::' in proc.stdout and 'paused' in proc.stdout, proc)

    proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3}, deploy=[])
    case('no deploy run for main yet: wait, no write',
         proc.returncode == 0 and writes(calls) == [], proc)

    proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3}, deploy=deploy_run('skipped'))
    case('deploy of main skipped (automatic deployment off): train advances',
         proc.returncode == 0 and writes(calls) == [put(1, SHA[1])], proc)

    proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3})
    deploy_calls = [c for c in calls if 'actions/workflows' in c['path']]
    case('deploy run is read with the read-only token, PRs with the PAT',
         len(deploy_calls) == 1 and deploy_calls[0]['token'] == 'read-token'
         and all(c['token'] == 'fixture-token' for c in calls if c not in deploy_calls), proc)

    proc, calls = h.run([pr(1, SHA[1])], behind={SHA[1]: 3}, deploy=deploy_run(run_id='x;y'))
    case('malformed deploy run id fails closed before any write',
         proc.returncode != 0 and writes(calls) == [], proc)

    bad = pr(1, SHA[1])
    bad['head']['sha'] = '../../evil'
    proc, calls = h.run([bad], behind={'../../evil': 1})
    case('malformed head SHA from the API fails closed before any write',
         proc.returncode != 0 and writes(calls) == [], proc)


def main():
    if not shutil.which('jq'):
        print('error: jq is required (the workflow uses it on the runner)', file=sys.stderr)
        return 2
    static_checks()
    h = Harness()
    try:
        behaviour_checks(h)
    finally:
        shutil.rmtree(h.tmp, ignore_errors=True)
    if FAILURES:
        print(f'{len(FAILURES)} case(s) failed', file=sys.stderr)
        return 1
    print('OK: PR update train tests passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
