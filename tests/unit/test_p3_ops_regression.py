"""Regression tests for strict Primary classification and graceful F13 drain."""

import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.unit.test_cluster_upgrade_node import (
    ANSIBLE_PLAYBOOK,
    FAKE_MARIADB,
    IDENTITY_REAL,
    INVENTORY,
    PEER_IP,
    REPO,
    TARGET_IP,
    TARGET_NODE,
    deep_replace,
    play_named,
    seed_state,
    tail,
)


class BootstrapClassificationTests(unittest.TestCase):
    """Tests regex classification in bootstrap.yml (ISC-65)."""

    def test_bootstrap_uses_anchored_regex_from_shared_classifier(self):
        with open("playbooks/bootstrap.yml", encoding="utf-8") as f:
            bootstrap = f.read()
        with open("playbooks/tasks/galera_state_probe.yml", encoding="utf-8") as f:
            classifier = f.read()

        # Klasyfikator zostal wyniesiony do pliku wspolnego (bootstrap +
        # cold recovery). Kotwiczony wzorzec musi byc w nim, a bootstrap musi
        # go faktycznie wlaczac — inaczej test pilnowalby martwego pliku.
        self.assertIn(
            "tasks/galera_state_probe.yml",
            bootstrap,
            "bootstrap.yml must include the shared Galera state classifier",
        )
        self.assertIn(
            "(?m)^wsrep_cluster_status\\tPrimary$",
            classifier,
            "classifier must use anchored regex for Primary detection",
        )


@unittest.skipIf(ANSIBLE_PLAYBOOK is None, "ansible-playbook not on PATH")
class RemoveNodeDrainSequenceTests(unittest.TestCase):
    """Run the actual ProxySQL and stop guards; replace only the service stop with a marker."""

    def run_case(self, fault="", limit=None, skip_proxy_play=False):
        with tempfile.TemporaryDirectory(prefix="f13-drain-") as directory:
            base = Path(directory)
            fake = base / "mariadb"
            fake.write_text(FAKE_MARIADB)
            fake.chmod(0o755)
            for host in ("px1", "px2"):
                if not (fault == "identity" and host == "px2"):
                    (base / (host + ".cnf")).write_text("[client]\nuser=admin\n")
                status = None if fault == "unregistered" and host == "px2" else "ONLINE"
                seed_state(base / ("state." + host), status)
            if fault == "no_stats":
                with sqlite3.connect(base / "state.px2") as db:
                    db.execute("DELETE FROM stats_mysql_connection_pool WHERE srv_host=?", (TARGET_IP,))

            source = yaml.safe_load((REPO / "playbooks/f13_remove_node.yml").read_text())
            scope = play_named(source, "pełnego zakresu")
            drain = deep_replace(
                play_named(source, "drain + delete"), IDENTITY_REAL, str(base / "{{ inventory_hostname }}.cnf")
            )
            drain["environment"] = {
                "FAKE_MARIADB_HOST": "{{ inventory_hostname }}",
                "FAKE_MARIADB_FAULT": "{{ '" + fault + "' if inventory_hostname == 'px2' else '' }}",
            }
            for task in drain["tasks"]:
                if "until" in task:
                    task.update(retries=1, delay=0)
            stop = play_named(source, "stop mariadbd")
            marker = base / "stopped"
            stop["tasks"][-1] = {
                "ansible.builtin.copy": {"dest": str(marker), "content": "{{ inventory_hostname }}", "mode": "0600"},
            }
            site = base / "site.yml"
            plays = [stop] if skip_proxy_play else [scope, drain, stop]
            site.write_text(yaml.safe_dump(plays))
            inventory = base / "inventory.yml"
            inventory.write_text(yaml.safe_dump(INVENTORY, sort_keys=False))
            cmd = [ANSIBLE_PLAYBOOK, "-i", str(inventory), str(site), "-e", "node=" + TARGET_NODE]
            if limit:
                cmd += ["--limit", limit]
            proc = subprocess.run(
                cmd, cwd=base, capture_output=True, text=True, timeout=20,
                env={
                    **os.environ,
                    "PATH": str(base) + os.pathsep + os.environ["PATH"],
                    "FAKE_MARIADB_STATE": str(base / "state"),
                    "FAKE_SHUN_HOST": TARGET_IP,
                },
            )
            backends = {}
            for host in ("px1", "px2"):
                with sqlite3.connect(base / ("state." + host)) as db:
                    backends[host] = db.execute(
                        "SELECT DISTINCT hostname FROM runtime_mysql_servers ORDER BY hostname"
                    ).fetchall()
            return proc, marker.read_text() if marker.exists() else None, backends

    def test_stop_follows_drain_and_removal_on_both_proxies(self):
        proc, stopped, backends = self.run_case()
        self.assertEqual(proc.returncode, 0, tail(proc.stdout + proc.stderr))
        self.assertEqual(stopped, TARGET_NODE)
        self.assertEqual(backends, {"px1": [(PEER_IP,)], "px2": [(PEER_IP,)]})

    def test_missing_drain_evidence_on_second_proxy_never_reaches_stop(self):
        for fault, reason in (
            ("identity", "Wdróż tożsamość administratora"),
            ("unregistered", "brak dowodu rejestracji"),
            ("monitor_shun", "potwierdź wszystkie wpisy w runtime"),
            ("busy", "potwierdzone zero aktywnych połączeń"),
            ("malformed", "potwierdzone zero aktywnych połączeń"),
            ("no_stats", "potwierdzone zero aktywnych połączeń"),
            ("peer_error", "fake-mariadb: peer unavailable"),
        ):
            with self.subTest(fault=fault):
                proc, stopped, backends = self.run_case(fault)
                self.assertNotEqual(proc.returncode, 0, tail(proc.stdout))
                self.assertIn(reason, proc.stdout, tail(proc.stdout + proc.stderr))
                self.assertIsNone(stopped)
                if fault not in {"identity", "unregistered", "peer_error"}:
                    self.assertIn((TARGET_IP,), backends["px2"])

    def test_limit_with_no_or_partial_proxies_never_reaches_stop(self):
        for limit in (TARGET_NODE, "localhost,galera,px1"):
            with self.subTest(limit=limit):
                proc, stopped, _ = self.run_case(limit=limit)
                self.assertNotEqual(proc.returncode, 0, tail(proc.stdout))
                self.assertIn("Wyłącz --limit", proc.stdout)
                self.assertIsNone(stopped)

    def test_stop_requires_run_local_proxy_proof(self):
        proc, stopped, _ = self.run_case(skip_proxy_play=True)
        self.assertNotEqual(proc.returncode, 0, tail(proc.stdout))
        self.assertIn("stop MariaDB zabroniony", proc.stdout)
        self.assertIsNone(stopped)


if __name__ == "__main__":
    unittest.main()
