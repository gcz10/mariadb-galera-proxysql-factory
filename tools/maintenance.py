"""One exclusive operation per shared ProxySQL pair, across controllers and sub-makes."""

import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import uuid

import yaml


RUN = 'ISA_MAINTENANCE_ID'


def coordinator(inventory):
    try:
        data = yaml.safe_load(Path(inventory).read_text(encoding='utf-8'))
        hosts = data['all']['children']['proxysql']['hosts']
        primary = [name for name, cfg in hosts.items() if cfg['proxysql_node_idx'] == 1]
    except (OSError, yaml.YAMLError, TypeError, KeyError, AttributeError) as exc:
        sys.exit(f'Maintenance: cannot determine coordinator in {inventory}: {exc}')
    if len(primary) != 1 or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]*', primary[0]):
        sys.exit('Maintenance: expected exactly one proxysql_node_idx=1 in ' + inventory)
    return primary[0]


def transition(action, inventory, operation, run_id):
    if not re.fullmatch('[a-f0-9]{32}', run_id):
        sys.exit('Maintenance: invalid operation ID')
    host = coordinator(inventory)
    # Public operation ID is not the capability inherited by children.
    public_id = hashlib.sha256(run_id.encode()).hexdigest()
    request = {'id': public_id, 'operation': operation, 'owner': f'{getpass.getuser()}@{socket.gethostname()}',
               'scope': Path(inventory).resolve().parent.name}
    source = Path(__file__).with_name('maintenance_remote.py').read_text(encoding='utf-8')
    with tempfile.TemporaryDirectory(prefix='isa-maintenance-') as tmp:
        script = Path(tmp) / 'transition.py'
        script.write_text(source + f'\ntransition({action!r}, {request!r})\n', encoding='utf-8')
        args = {'cmd': shlex.quote(str(script)), 'executable': 'python3'}
        result = subprocess.run(['ansible', host, '-i', inventory, '--become', '--tree', tmp,
                                 '-m', 'ansible.builtin.script', '-a', json.dumps(args)],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        receipt = Path(tmp) / host
        reply = json.loads(receipt.read_text()) if receipt.is_file() else {}
        if result.returncode or reply.get('rc') != 0 or reply.get('stdout', '').strip() != f'{action}:{public_id}':
            reason = reply.get('stderr') or reply.get('stdout') or reply.get('msg') or result.stderr
            sys.exit(f'Maintenance: {host} {action} {public_id} refused: {reason.strip() or "no receipt"}')


def main(action, inventory, operation, *command):
    if action != 'run':
        transition(action, inventory, operation, os.environ[RUN])
        return 0
    if RUN in os.environ:
        transition('verify', inventory, operation, os.environ[RUN])
        return subprocess.run(command).returncode
    run_id = uuid.uuid4().hex
    transition('acquire', inventory, operation, run_id)
    try:
        result = subprocess.run(command, env={**os.environ, RUN: run_id})
    except KeyboardInterrupt:
        sys.exit('Interrupted: verify remaining processes before clearing the maintenance lock')
    except OSError:
        transition('release', inventory, operation, run_id)
        raise
    if result.returncode >= 0:
        transition('release', inventory, operation, run_id)
    else:
        sys.exit('Child terminated by signal: verify remaining processes before clearing the maintenance lock')
    return result.returncode


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
