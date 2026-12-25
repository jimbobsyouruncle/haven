#!/usr/bin/env python3
"""The reviewed capability catalog (ADR-0008, #602). Standard library only.

A capability is one directory here: capability.json and a hashed requirements.txt
(plus build-requirements.txt when a dependency ships source only). The image build,
doctor.sh and the tests all use this file, so there is one definition of what a
selection adds to the managed Hermes layer.

  catalog.py check                     validate every catalog entry
  catalog.py config BASE [ID ...]      print the managed config.yaml for a selection
  catalog.py install [ID ...]          (image build, as root) one venv per capability,
                                       the combined managed config and the selection file
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = '/opt/haven/capabilities'
MANAGED_CONFIG = '/etc/hermes/config.yaml'
FIELDS = {'label', 'subject', 'description', 'network', 'command'}
SUBJECTS = {'Finance'}
NETWORKS = {'none', 'internet'}
ID = re.compile(r'[a-z][a-z0-9-]{0,31}')
ARGUMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._=-]{0,63}|--?[A-Za-z0-9][A-Za-z0-9._=-]{0,63}')


class Invalid(Exception):
    """A catalog entry or a selection is not acceptable."""


def entry(ident, root=HERE):
    """One validated entry. Unknown ids and unknown fields are refused."""
    if not ID.fullmatch(ident):
        raise Invalid(f'Not a capability id: {ident!r}')
    folder = os.path.join(root, ident)
    try:
        with open(os.path.join(folder, 'capability.json'), encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        raise Invalid(f'Unknown capability: {ident}') from None
    if not isinstance(data, dict) or set(data) != FIELDS:
        raise Invalid(f'{ident}: capability.json must hold exactly {", ".join(sorted(FIELDS))}')
    for field, limit in (('label', 60), ('description', 200)):
        text = data[field]
        if not isinstance(text, str) or not text or len(text) > limit or not text.isprintable():
            raise Invalid(f'{ident}: bad {field}')
    if data['subject'] not in SUBJECTS or data['network'] not in NETWORKS:
        raise Invalid(f'{ident}: unknown subject or network')
    command = data['command']
    if not (isinstance(command, list) and command and all(isinstance(c, str) and ARGUMENT.fullmatch(c) for c in command)
            and not command[0].startswith('-')):
        raise Invalid(f'{ident}: command must be a program name and plain arguments')
    if not os.path.isfile(os.path.join(folder, 'requirements.txt')):
        raise Invalid(f'{ident}: requirements.txt is missing')
    return data


def all_ids(root=HERE):
    return sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)) and n != '__pycache__')


def selection(words, root=HERE):
    """Sorted unique ids from arguments that may be space or comma separated."""
    ids = sorted({i for word in words for i in re.split(r'[\s,]+', word) if i})
    for ident in ids:
        entry(ident, root)
    return ids


def managed_config(base, ids, root=HERE):
    """The managed config.yaml for a selection. With none it is the base, byte for byte."""
    ids = selection(ids, root)
    if not ids:
        return base
    if re.search(r'(?m)^mcp_servers:', base):
        raise Invalid('The base managed config already declares mcp_servers.')
    lines = ['', '# Capabilities built into this image (hermes/capabilities/, #602).', 'mcp_servers:']
    for ident in ids:
        command = entry(ident, root)['command']
        lines += [f'  {ident}:', f'    command: {PREFIX}/{ident}/bin/{command[0]}',
                  f'    args: {json.dumps(command[1:])}']
    return base + ('' if base.endswith('\n') else '\n') + '\n'.join(lines) + '\n'


def install(words, root=HERE):
    ids = selection(words, root)
    if not ids:
        return
    for ident in ids:
        folder, target = os.path.join(root, ident), f'{PREFIX}/{ident}'
        subprocess.run([sys.executable, '-m', 'venv', target], check=True)
        pip = [f'{target}/bin/python', '-m', 'pip', '--disable-pip-version-check', 'install', '--no-cache-dir',
               '--require-hashes', '--no-deps']
        build = os.path.join(folder, 'build-requirements.txt')
        extra = []
        if os.path.isfile(build):
            subprocess.run(pip + ['-r', build], check=True)
            extra = ['--no-build-isolation']
        subprocess.run(pip + extra + ['-r', os.path.join(folder, 'requirements.txt')], check=True)
        subprocess.run([f'{target}/bin/python', '-m', 'pip', 'check'], check=True)
        if not os.access(f'{target}/bin/{entry(ident, root)["command"][0]}', os.X_OK):
            raise Invalid(f'{ident}: the command was not installed')
    with open(MANAGED_CONFIG, encoding='utf-8') as handle:
        combined = managed_config(handle.read(), ids, root)
    with open(MANAGED_CONFIG, 'w', encoding='utf-8') as handle:
        handle.write(combined)
    with open(f'{PREFIX}/selected', 'w', encoding='ascii') as handle:
        handle.write(' '.join(ids) + '\n')
    os.chmod(f'{PREFIX}/selected', 0o444)


def main(argv):
    try:
        if argv == ['check']:
            for ident in all_ids():
                entry(ident)
        elif len(argv) >= 2 and argv[0] == 'config':
            with open(argv[1], encoding='utf-8', newline='') as handle:
                sys.stdout.write(managed_config(handle.read(), argv[2:]))
        elif argv[:1] == ['install']:
            install(argv[1:])
        else:
            print('Usage: catalog.py check | config BASE [ID ...] | install [ID ...]', file=sys.stderr)
            return 2
    except Invalid as exc:
        print(f'catalog: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
