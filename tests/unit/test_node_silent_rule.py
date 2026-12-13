#!/usr/bin/env python3
"""Kontrakt reguly alertowej `node-silent` (wezel zarejestrowany, ale niemy).

POWSTALA PO ZMIERZONEJ AWARII (2026-08-21). Po twardej utracie maszyny wezel
`n16g3` wrocil, `systemctl is-active pmm-agent` mowil `active`, `is-enabled`
mowil `enabled` — a `pmm-admin status` pokazywal `Connected: false` i ZERO
eksporterow. Wezel milczal ~16 minut i **zaden istniejacy alert tego nie lapal**.

Dlaczego nie lapal: `node-loss` liczy `mysql_global_status_wsrep_cluster_size`,
czyli WLASNY widok Galery. Gdy jeden wezel oslepnie monitoringowo, pozostale
nadal raportuja pelny rozmiar klastra, wiec `min(...)` sie nie zmienia. Baza
jest zdrowa, monitoring slepy, alert cichy.

Regula `node-silent` liczy natomiast wezly, ktore REALNIE oddaly probke
(`node_boot_time_seconds` per `node_name`). Ten test broni tego rozroznienia:
gdyby ktos przepisal wyrazenie na metryke stanu Galery, luka wrocilaby po cichu,
a testy dalej bylyby zielone.

Zmierzona latencja wykrycia na zywym PMM: 302 s dla najemcy i 319 s dla warstwy
wspolnej — to staleness magazynu metryk, nie opoznienie reguly.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

RULES_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "playbooks", "vars", "alert_rules.yml",
)
PLAYBOOK = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "playbooks", "f15_alerts.yml",
)


def rule_sets() -> dict:
    """Zwraca `f15_cluster_rules` i `f15_shared_rules` z pliku reguł lub playbooka."""
    if os.path.isfile(RULES_FILE):
        with open(RULES_FILE, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if "f15_cluster_rules" in data:
            return {
                "cluster": data["f15_cluster_rules"],
                "shared": data.get("f15_shared_rules", []),
            }
    with open(PLAYBOOK, encoding="utf-8") as handle:
        doc = yaml.safe_load(handle)
    for play in doc:
        variables = play.get("vars") or {}
        if "f15_cluster_rules" in variables:
            return {
                "cluster": variables["f15_cluster_rules"],
                "shared": variables.get("f15_shared_rules", []),
            }
    raise AssertionError(f"nie znaleziono f15_cluster_rules w {RULES_FILE} ani {PLAYBOOK}")


class NodeSilentRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = rule_sets()

    def _silent_rule(self, scope: str) -> dict:
        matches = [r for r in self.rules[scope] if str(r.get("uid", "")).endswith("-node-silent")]
        self.assertEqual(
            len(matches), 1,
            f"zakres '{scope}' musi miec DOKLADNIE jedna regule node-silent, ma {len(matches)}",
        )
        return matches[0]

    def test_both_scopes_have_the_rule(self):
        """Luka dotyczy tak samo najemcy jak warstwy wspolnej — obie ja potrzebuja."""
        for scope in ("cluster", "shared"):
            with self.subTest(scope=scope):
                self._silent_rule(scope)

    def test_counts_reporting_nodes_not_galera_self_view(self):
        """Sedno reguly: liczy oddane probki, NIE stan raportowany przez Galere.

        Gdyby wyrazenie siegnelo po `wsrep_*`, wrocilaby dokladnie ta luka,
        ktora regula zamyka — i nikt by tego nie zauwazyl.
        """
        for scope in ("cluster", "shared"):
            with self.subTest(scope=scope):
                expr = self._silent_rule(scope)["expr"]
                self.assertIn("node_boot_time_seconds", expr)
                self.assertIn("count by (node_name)", expr)
                self.assertNotIn("wsrep_", expr)
                self.assertNotIn("mysql_global_status", expr)

    def test_scoped_by_cluster_label(self):
        """Bez zawezenia po `cluster` regula najemcy liczylaby cudze wezly."""
        for scope in ("cluster", "shared"):
            with self.subTest(scope=scope):
                self.assertIn('cluster="{{ cluster_label }}"', self._silent_rule(scope)["expr"])

    def test_fail_closed_on_missing_data(self):
        """Brak danych to wlasnie objaw awarii — nie moze oznaczac 'OK'."""
        for scope in ("cluster", "shared"):
            with self.subTest(scope=scope):
                rule = self._silent_rule(scope)
                self.assertEqual(rule["noDataState"], "Alerting")
                self.assertIn("or vector(0)", rule["expr"])
                self.assertEqual(rule["severity"], "critical")

    def test_tenant_still_expects_all_galera_nodes(self):
        self.assertIn("{{ galera.nodes_expected }}", self._silent_rule("cluster")["expr"])

    def test_node_loss_rule_still_reads_galera_state(self):
        """Obie reguly sa potrzebne i mierza CO INNEGO — to nie duplikat."""
        loss = [r for r in self.rules["cluster"] if str(r.get("uid", "")).endswith("-node-loss")]
        self.assertEqual(len(loss), 1)
        self.assertIn("wsrep_cluster_size", loss[0]["expr"])


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook niedostępny w PATH")
class SharedNodeSilentTests(unittest.TestCase):
    """Render F15 na kontrolerze, bez połączenia z PMM ani hostami inventory."""

    @classmethod
    def setUpClass(cls):
        f15 = Path(PLAYBOOK)
        play = yaml.safe_load(f15.read_text(encoding="utf-8"))[0]
        defaults = f15.parents[1] / "roles" / "pmm" / "defaults" / "main.yml"
        node_name = jinja2.Template(yaml.safe_load(defaults.read_text(encoding="utf-8"))["pmm_node_name"])
        # Sensowne warianty: wartość domyślna (bez klucza), pusta grupa
        # opcjonalna oraz grupa opcjonalna, której nie ma w inventory.
        monitoring = {"pmm": {"cluster_name": "pm-m"}, "agent_groups": "{{ item }}"}
        cls.nodes = [
            node_name.render(monitoring=monitoring, inventory_hostname=host)
            for host in ("p1", "p2", "mon.lab")
        ]
        # p2 należy do dwóch grup, app nie ma w inventory.
        inventory = {
            "proxysql": {"hosts": {"p1": {}, "p2": {}}},
            "infra": {"hosts": {"mon.lab": {}, "p2": {}}},
            "empty": {"hosts": {}},
        }
        render = {
            "hosts": play["hosts"],
            "connection": play["connection"],
            "gather_facts": False,
            "vars_files": [str(f15.parent / name) for name in play["vars_files"]],
            "vars": {
                **play["vars"],
                "monitoring": monitoring,
                "proxysql": {"nodes_expected": 2},
                "ansible_python_interpreter": sys.executable,
            },
            "tasks": [{
                "ansible.builtin.copy": {
                    "dest": "{{ playbook_dir }}/{{ item | join('-') }}.json",
                    "content": "{{ f15_effective_rules | selectattr('uid', 'equalto', 'isa-shared-node-silent') | first | to_json }}",
                },
                "loop": [
                    ["proxysql", "infra"],
                    ["proxysql"],
                    [],
                    ["proxysql", "empty"],
                    ["proxysql", "app"],
                ],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ansible.cfg").write_text("[defaults]\nretry_files_enabled = False\n", encoding="utf-8")
            (root / "inventory.yml").write_text(yaml.safe_dump(inventory), encoding="utf-8")
            (root / "render.yml").write_text(yaml.safe_dump([render]), encoding="utf-8")
            proc = subprocess.run(
                ["ansible-playbook", "-i", "inventory.yml", "render.yml"],
                cwd=root, capture_output=True, text=True, timeout=30,
                env=dict(os.environ, ANSIBLE_CONFIG=str(root / "ansible.cfg"), HOME=tmp,
                         ANSIBLE_LOCAL_TEMP=str(root / "ansible-tmp"), ANSIBLE_NOCOLOR="1"),
            )
            if proc.returncode:
                raise AssertionError(proc.stdout + proc.stderr)
            cls.rules = {
                ("" if path.name == ".json" else path.stem): json.loads(path.read_text(encoding="utf-8"))
                for path in root.glob("*.json")
            }

    def assert_coverage(self, groups, expected, samples, alerting):
        # Zastosuj wyrenderowany selektor i próg do serii z tej samej platformy.
        rule = self.rules[groups]
        expr = rule["expr"]
        self.assertIn('cluster="pm-m"', expr)
        # Pełny selektor: dokładnie jeden `}` po zamykającym stringu labela,
        # przed zamknięciem `count by`. Dodatkowy nawias zmieniałby semantykę.
        selector = re.search(
            r'node_boot_time_seconds\{cluster="pm-m",node_name=~("(?:[^"\\]|\\.)*")\}',
            expr,
        )
        self.assertIsNotNone(selector, expr)
        self.assertEqual(
            expr,
            "(count(count by (node_name) (" + selector[0]
            + ")) or vector(0)) < bool " + str(expected),
        )
        pattern = re.compile(json.loads(selector[1]))
        threshold = int(expr.rsplit("< bool ", 1)[1])
        self.assertEqual(threshold, expected)
        self.assertIn(str(expected), rule["summary"])
        # Maksymalnie jedna seria na node_name: duplikat nie może zastąpić
        # innego wymaganego hosta, a obce serie nie należą do dopasowania.
        reporting = {name for name in samples if pattern.fullmatch(name)}
        self.assertEqual(len(reporting) < threshold, alerting, expr)

    def test_every_agent_must_report_even_with_duplicate_or_foreign_series(self):
        self.assert_coverage("proxysql-infra", 3, self.nodes, False)
        extras = ["pm-m-old", "pm-m-monXlab", "tenant-p1", "pm-m-p2-old"]
        self.assert_coverage("proxysql-infra", 3, self.nodes + extras, False)
        # p2 występuje w dwóch grupach; duplikat serii także nie liczy się za infra.
        self.assert_coverage("proxysql-infra", 3, [self.nodes[0], self.nodes[1]] * 2 + extras, True)
        for missing in self.nodes:
            with self.subTest(missing=missing):
                present = [name for name in self.nodes if name != missing]
                self.assert_coverage("proxysql-infra", 3, present * 2 + extras, True)
        self.assert_coverage("proxysql-infra", 3, [], True)

    def test_proxy_only_rendering_stays_unchanged(self):
        self.assert_coverage("proxysql", 2, self.nodes[:2], False)
        self.assert_coverage("proxysql", 2, [self.nodes[0]], True)
        self.assert_coverage("proxysql", 2, [self.nodes[0], "pm-m-old"], True)
        self.assert_coverage("proxysql", 2, ["pm-m-infra-old", "pm-m-mon.lab"], True)

    def test_disabled_or_empty_optional_groups_do_not_raise_the_threshold(self):
        for groups in ("proxysql-empty", "proxysql-app"):
            with self.subTest(groups=groups):
                self.assert_coverage(groups, 2, self.nodes[:2], False)
                self.assert_coverage(groups, 2, self.nodes[1:], True)
                self.assert_coverage(groups, 2, [], True)

    def test_empty_agent_groups_cannot_silence_the_alert(self):
        # Platform schema forbids [] but a bad/hand-made definition must not
        # turn a monitoring alarm into a permanent 0 < 0 no-op.
        self.assert_coverage("", 1, [], True)
        # Pusty selektor nie dopuszcza żadnej serii — nawet obecny node nie
        # może go „naprawić", bo taka deklaracja jest niepoprawna.
        self.assert_coverage("", 1, self.nodes, True)


if __name__ == "__main__":
    unittest.main()
