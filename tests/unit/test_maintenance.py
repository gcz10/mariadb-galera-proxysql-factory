"""Exercise the shared lock with two independent controllers and real local Ansible."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which('ansible-playbook') and shutil.which('ansible'), 'requires Ansible')
class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, ANSIBLE_NOCOLOR='1')
        for name in ('ISA_MAINTENANCE_ID', 'MAKEFLAGS', 'MFLAGS', 'ANSIBLE_CONFIG'):
            self.env.pop(name, None)
        self.lock = self.root / 'lease'
        self.marker = self.root / 'mutated'
        for name in ('tenant', 'platform'):
            root = self.root / name
            (root / 'tools').mkdir(parents=True)
            shutil.copytree(REPO / 'playbooks/callback_plugins', root / 'playbooks/callback_plugins')
            shutil.copy(REPO / 'tools/maintenance.py', root / 'tools')
            remote = (REPO / 'tools/maintenance_remote.py').read_text()
            (root / 'tools/maintenance_remote.py').write_text(remote.replace('/var/lib/isa-maintenance.lock', str(self.lock)))
            inventory = {'all': {'vars': {'ansible_connection': 'local', 'ansible_become': False,
                                          'ansible_python_interpreter': sys.executable},
                                 'children': {'proxysql': {'hosts': {
                                     'unreachable': {'proxysql_node_idx': 2, 'ansible_connection': 'invalid'},
                                     'first': {'proxysql_node_idx': 1},
                                 }}}}}
            (root / 'inventory.yml').write_text(yaml.safe_dump(inventory, sort_keys=False))
        self.write_play('platform', 'platform_patch')

    def write_play(self, root, name, *before):
        plays = [{'hosts': 'first', 'gather_facts': False, 'tasks': [task]} for task in (
            *before, {'ansible.builtin.command': {'argv': ['touch', str(self.marker)]}},
        )]
        (self.root / root / 'playbooks' / (name + '.yml')).write_text(yaml.safe_dump(plays))

    def run_play(self, root='platform', play='platform_patch', *args, **env):
        return subprocess.run(['ansible-playbook', '-i', 'inventory.yml', f'playbooks/{play}.yml', *args],
                              cwd=self.root / root, text=True, capture_output=True, timeout=30,
                              env={**self.env, **env})

    def test_second_controller_refused_across_plays_then_released_after_failure(self):
        # Second controller has a different checkout, no inherited environment and a different playbook.
        command = ['ansible-playbook', '-i', 'inventory.yml', 'playbooks/platform_patch.yml']
        self.write_play('tenant', 'f12_rolling_restart',
                        {'ansible.builtin.debug': {'msg': 'stage one'}},
                        {'ansible.builtin.command': {'argv': command, 'chdir': str(self.root / 'platform')}},
                        {'ansible.builtin.fail': {'msg': 'unexpected concurrent entry'}})
        first = self.run_play('tenant', 'f12_rolling_restart')
        self.assertNotEqual(first.returncode, 0)
        self.assertIn('f12_rolling_restart', first.stdout, first.stdout + first.stderr)
        self.assertIn('BUSY', first.stdout, first.stdout + first.stderr)
        self.assertFalse(self.marker.exists())
        second = self.run_play()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.lock.read_text())

    def test_no_access_or_missing_lock_owner_prevents_mutation_even_with_limit(self):
        self.lock.mkdir()
        for trial in ({}, {'ISA_MAINTENANCE_ID': 'b' * 32}):
            refused = self.run_play('platform', 'platform_patch', '--limit', 'first', **trial)
            self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
            self.assertFalse(self.marker.exists())
        self.lock.rmdir()
        refused = self.run_play(ISA_MAINTENANCE_ID='b' * 32)
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_compound_make_holds_one_lock_until_last_child_and_propagates_error(self):
        root = self.root / 'tenant'
        shutil.copy(REPO / 'Makefile', root)
        cluster = root / 'clusters' / 'local'
        cluster.mkdir(parents=True)
        shutil.copy(root / 'inventory.yml', cluster)
        (cluster / 'cluster.yml').write_text('{}')
        for name in ('f2_install', 'site'):
            self.write_play('tenant', name, {'ansible.builtin.command': {'argv': [
                sys.executable, '-c', 'import json,sys; print(json.load(open(sys.argv[1]))["id"])', str(self.lock)
            ]}, 'register': 'lease'}, {'ansible.builtin.debug': {'var': 'lease.stdout'}})
        self.write_play('tenant', 'firewall', {'ansible.builtin.fail': {'msg': 'last step failed'}})
        result = subprocess.run(['make', 'cluster-deploy', 'CLUSTER=local'], cwd=root, text=True,
                                capture_output=True, timeout=40, env={**self.env, 'SST_PASSWORD': 'fixture'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('last step failed', result.stdout, result.stdout + result.stderr)
        ids = [json.loads(line.split(': ', 1)[1]) for line in result.stdout.splitlines()
               if '"lease.stdout": ' in line]
        self.assertEqual(len(ids), 2, result.stdout)
        self.assertEqual(ids[0], ids[1])
        self.assertFalse(self.lock.read_text())
