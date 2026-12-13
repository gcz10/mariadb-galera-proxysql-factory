"""Exercise F13's service selection on a shared PMM inventory, without HTTP calls."""

import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.unit.test_cluster_upgrade_node import ANSIBLE_PLAYBOOK, REPO, play_named


@unittest.skipIf(ANSIBLE_PLAYBOOK is None, "ansible-playbook not on PATH")
class RemoveNodePmmTests(unittest.TestCase):
    def test_only_exact_galera_services_of_target_node_are_removed(self):
        source = yaml.safe_load((REPO / "playbooks/f13_remove_node.yml").read_text())
        play = play_named(source, "usuń usługi węzła z PMM")
        select_ids = next(
            task for task in play["tasks"]
            if "f13_pmm_service_ids" in task.get("ansible.builtin.set_fact", {})
        )
        services = {
            "mysql": [
                {"service_id": "agentless", "service_name": "db.prod-g1-mysql", "cluster": "db.prod"},
                {"service_id": "native", "service_name": "db.prod-g1-mysql-agent"},
                {"service_id": "sibling", "service_name": "db.prod-g11-mysql", "cluster": "db.prod"},
                {"service_id": "other", "service_name": "other-db.prod-g1-mysql"},
                {"service_id": "regex", "service_name": "dbXprod-g1-mysql"},
                {"service_id": "suffix", "service_name": "db.prod-g1-mysql-backup"},
                {"service_id": "conflict", "service_name": "db.prod-g1-mysql-agent", "cluster": "other"},
            ],
            "external": [
                {"service_id": "exporter", "service_name": "db.prod-g1-node-exporter"},
                {"service_id": "probe", "service_name": "db.prod-g1-app-sql-probe"},
                {"service_id": "wrong-type", "service_name": "db.prod-g1-mysql"},
            ],
            "proxysql": [{"service_id": "proxy", "service_name": "db.prod-g1-proxysql"}],
        }
        fixture = {
            "hosts": "localhost",
            "gather_facts": False,
            "vars": {
                **play["vars"],
                "monitoring": {"pmm": {"cluster_name": "db.prod"}},
                "node": "g1",
                "pmm_services": {"json": services},
            },
            "tasks": [
                select_ids,
                {"ansible.builtin.assert": {
                    "that": ["f13_pmm_service_ids | sort == ['agentless', 'exporter', 'native']"],
                    "fail_msg": "Selected IDs: {{ f13_pmm_service_ids }}",
                }},
            ],
        }
        with tempfile.TemporaryDirectory(prefix="f13-pmm-") as directory:
            site = Path(directory) / "site.yml"
            site.write_text(yaml.safe_dump([fixture]))
            proc = subprocess.run(
                [ANSIBLE_PLAYBOOK, "-i", "localhost,", "-c", "local", str(site)],
                cwd=directory, capture_output=True, text=True, timeout=15,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
