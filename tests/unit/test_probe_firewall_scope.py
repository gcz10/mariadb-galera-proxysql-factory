#!/usr/bin/env python3
"""Sonda firewalla musi mierzyc RÓWNIEZ warstwe wspolna, nie tylko najemce.

`owned_groups()` deklaruje obsluge obu zakresow (najemca: galera/restore,
platforma: proxysql/infra/app), ale sekcja osiagalnosci indeksowala
`GROUPS['galera']` na sztywno. Na definicji platformy sonda wywalala sie
`KeyError: 'galera'` ZANIM cokolwiek zmierzyla — polityka firewalla warstwy
wspolnej nie miala jak przejsc ani nie miala jak polec.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tests" / "lab" / "probe-firewall.py"

TENANT_INVENTORY = {
    "all": {"children": {
        "galera": {"hosts": {"g1": {"ansible_host": "192.0.2.11"}}},
        "restore": {"hosts": {"r1": {"ansible_host": "192.0.2.12"}}},
        "proxysql": {"hosts": {"p1": {"ansible_host": "192.0.2.21"}}},
        "infra": {"hosts": {"i1": {"ansible_host": "192.0.2.31"}}},
    }},
}
PLATFORM_INVENTORY = {
    "all": {"children": {
        "proxysql": {"hosts": {"p1": {"ansible_host": "192.0.2.21"}}},
        "infra": {"hosts": {"i1": {"ansible_host": "192.0.2.31"}}},
        "app": {"hosts": {"a1": {"ansible_host": "192.0.2.41"}}},
    }},
}
CONFIG = {
    "network": {
        "administration_cidrs": ["192.0.2.0/24"],
        "database_cluster_cidrs": ["192.0.2.0/24"],
        "monitoring_cidrs": ["192.0.2.70/32"],
        "application_cidrs": ["192.0.2.0/24"],
    },
}


def load_probe(inventory, config):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "inventory.yml").write_text(yaml.safe_dump(inventory), encoding="utf-8")
        (root / "cluster.yml").write_text(yaml.safe_dump(config), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("probe_firewall_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {
            "CLUSTER_CONFIG": str(root / "cluster.yml"),
            "CLUSTER_INVENTORY": str(root / "inventory.yml"),
        }):
            spec.loader.exec_module(module)
    return module


class ProbeFirewallScopeTests(unittest.TestCase):
    def test_tenant_scope_measures_its_own_nodes(self):
        module = load_probe(TENANT_INVENTORY, CONFIG)
        galera, proxy, infra = module.reach_targets(module.GROUPS, module.OWNED_GROUPS)
        self.assertEqual(galera, "192.0.2.11")
        # ZMIANA ZACHOWANIA wzgledem poprzedniej wersji sondy, swiadoma: para
        # ProxySQL i host infra naleza do warstwy wspolnej. Najemca ich polityki
        # nie wlada, wiec cudzy czerwony nie moze ladowac w jego wyniku; mierzy
        # je przebieg `PLATFORM=...` (test nizej), ktory wczesniej sie wywalal.
        self.assertIsNone(proxy)
        self.assertIsNone(infra)

    def test_platform_scope_measures_shared_nodes_instead_of_crashing(self):
        config = dict(CONFIG, platform={"name": "probe-platform"})
        module = load_probe(PLATFORM_INVENTORY, config)
        galera, proxy, infra = module.reach_targets(module.GROUPS, module.OWNED_GROUPS)
        self.assertIsNone(galera)
        self.assertEqual(proxy, "192.0.2.21")
        self.assertEqual(infra, "192.0.2.31")

    def test_metrics_ports_are_expected_only_on_the_owner_app_host(self):
        config = {
            "platform": {"name": "probe-platform"},
            "network": {**CONFIG["network"], "app_sql_probe_ports": {"a1": [9198, 9199]}},
        }
        module = load_probe(PLATFORM_INVENTORY, config)
        expected = {
            'rule family="ipv4" source address="192.0.2.70/32" port port="9198" protocol="tcp" accept',
            'rule family="ipv4" source address="192.0.2.70/32" port port="9199" protocol="tcp" accept',
        }
        for host in ("a1", "p1", "i1"):
            with self.subTest(host=host):
                actual = {rule for rule in module.expected_rules(host) if any(
                    f'port="{port}"' in rule for port in (9198, 9199)
                )}
                self.assertEqual(actual, expected if host == "a1" else set())

    def test_owner_group_without_hosts_yields_nothing_to_measure(self):
        config = dict(CONFIG, platform={"name": "probe-platform"})
        module = load_probe({"all": {"children": {"galera": {"hosts": {}}}}}, config)
        self.assertEqual(
            module.reach_targets(module.GROUPS, module.OWNED_GROUPS),
            (None, None, None),
        )

    def run_main(self, module, broken_docker=False, reachable=None, controller="192.0.2.70"):
        queried = []

        def command(pattern, command, timeout=120):
            queried.append(pattern)
            owned = set().union(*(module.hosts(group) for group in module.OWNED_GROUPS))
            if command == "firewall-cmd --list-all":
                return {
                    host: "public (active)\n  target: default\n  ports:\n  sources:\n"
                    "  services: dhcpv6-client\n"
                    + "\n".join("  " + rule for rule in module.expected_rules(host))
                    for host in owned
                }
            if command == "systemctl is-enabled firewalld":
                return dict.fromkeys(owned, "enabled")
            if command == "firewall-cmd --get-active-zones":
                return dict.fromkeys(owned, "public\n  interfaces: eth0")
            if pattern != "infra":
                raise AssertionError(f"unexpected target {pattern}: {command}")
            if command.startswith("find /lib/modules"):
                return {"i1": "/lib/modules/test/xt_conntrack.ko"}
            if command == "iptables -S ISA-INFRA":
                rules = [f"-A ISA-INFRA --ctorigdstport {p} -j DROP"
                         for p in (80, 443, 9000, 9001, 8025)]
                if not broken_docker:
                    rules.append("-A ISA-INFRA -j DROP")
                return {"i1": "\n".join(rules)}
            if command == "iptables -S DOCKER-USER":
                return {"i1": "-A DOCKER-USER --ctorigdst 192.0.2.31 -j ISA-INFRA"}
            if command == "iptables -S":
                return {"i1": "-N ISA-INFRA"}
            if command == "systemctl is-enabled isa-docker-firewall.service":
                return {"i1": "enabled"}
            if command.startswith("systemctl show docker.service"):
                return {"i1": "Requires=isa-docker-firewall.service\nAfter=isa-docker-firewall.service"}
            if command == "ss -ltnH":
                return {"i1": "\n".join(f"LISTEN 0 128 192.0.2.31:{p}"
                                       for p in (80, 443, 9000, 9001, 8025))}
            raise AssertionError(command)

        with (
            mock.patch.object(module, "run_command", side_effect=command),
            mock.patch.object(module, "source_address", return_value=controller),
            mock.patch.object(
                module, "reachable",
                side_effect=reachable or (lambda host, port: port in (22, 3306, 6033, 443)),
            ),
            mock.patch("builtins.print") as printed,
        ):
            code = module.main()
        return code, "\n".join(str(call) for call in printed.call_args_list), queried

    def test_tenant_main_does_not_query_or_certify_shared_docker_policy(self):
        module = load_probe(TENANT_INVENTORY, CONFIG)
        code, output, queried = self.run_main(module, broken_docker=True)
        self.assertEqual(code, 0, output)
        self.assertNotIn("infra", queried)
        self.assertNotIn("Docker ingress filter and address binding verified", output)

    def test_platform_main_measures_docker_and_rejects_missing_drop(self):
        module = load_probe(PLATFORM_INVENTORY, dict(CONFIG, platform={"name": "probe-platform"}))
        for broken, expected in ((False, 0), (True, 1)):
            with self.subTest(broken_docker=broken):
                code, output, queried = self.run_main(module, broken_docker=broken)
                self.assertEqual(code, expected, output)
                self.assertIn("infra", queried)
                self.assertIn("Docker chain has no final fail-closed rule" if broken
                              else "Docker ingress filter and address binding verified", output)

    def test_platform_without_infra_hosts_does_not_certify_docker_policy(self):
        """Produkcja z zewnetrznym PMM/S3 nie ma hosta infra i nie ma filtra Dockera.

        Sonda nie moze wtedy ani odpytywac wzorca `infra`, ani zapewniac, ze
        filtr Dockera i wiazanie adresow zostaly zweryfikowane.
        """
        inventory = {"all": {"children": {
            "proxysql": PLATFORM_INVENTORY["all"]["children"]["proxysql"],
            "app": PLATFORM_INVENTORY["all"]["children"]["app"],
        }}}
        module = load_probe(inventory, dict(CONFIG, platform={"name": "probe-platform"}))
        code, output, queried = self.run_main(module)
        self.assertEqual(code, 0, output)
        self.assertNotIn("infra", queried)
        self.assertNotIn("Docker ingress filter and address binding verified", output)


class ProbeMeasurementPathTests(unittest.TestCase):
    """„Nie zmierzono" i „zmierzono, jest zle" musza dawac rozne kody.

    Sonda uruchomiona interpreterem bez uprawnienia do sieci lokalnej (macOS
    przyznaje je KONKRETNEJ binarce — systemowy python3 ma, ten z venv nie)
    raportowala FAIL „controller cannot reach SSH after policy": oskarzenie
    floty o defekt lezacy w wyborze interpretera, i to w sekundzie, w ktorej
    Ansible wykonywal na tym samym hoscie polecenia po SSH.
    """

    def test_dead_measurement_path_is_undetermined_not_failure(self):
        module = load_probe(TENANT_INVENTORY, CONFIG)
        code, output, _ = ProbeFirewallScopeTests().run_main(
            module, reachable=lambda host, port: False
        )
        self.assertEqual(code, 2, output)
        self.assertIn("UNDETERMINED", output)
        self.assertIn("POZOSTAJE NIEZMIERZONA", output)


class DeclaredReachabilityTests(unittest.TestCase):
    """Osiagalnosc z kontrolera wynika z deklaracji, nie z zalozenia o jego sieci.

    Sonda zakladala, ze kontroler siedzi w sieci aplikacyjnej i bazodanowej, i
    zawsze wymagala 3306/6033/443. Stanowisko operatora tylko w sieci
    administracyjnej (zmierzone 2026-10-18: 192.168.10.140, poza
    database_cluster_cidrs/application_cidrs) dawalo wtedy FAIL na poprawnej
    polityce, a zarazem sonda nie sprawdzala, czy te porty sa przed nim ZAMKNIETE.
    """

    ADMIN_ONLY = {
        "network": {
            "administration_cidrs": ["192.0.2.0/24", "198.51.100.0/24"],
            "database_cluster_cidrs": ["192.0.2.0/24"],
            "monitoring_cidrs": ["192.0.2.70/32"],
            "application_cidrs": ["192.0.2.0/24"],
        },
    }

    def measure(self, inventory, config, open_ports):
        module = load_probe(inventory, config)
        return ProbeFirewallScopeTests().run_main(
            module,
            reachable=lambda host, port: (host, port) in open_ports,
            controller="198.51.100.140",
        )[:2]

    def test_admin_only_controller_passes_when_database_ports_are_closed_to_it(self):
        code, output = self.measure(TENANT_INVENTORY, self.ADMIN_ONLY, {("192.0.2.11", 22)})
        self.assertEqual(code, 0, output)

    def test_database_port_open_to_an_undeclared_network_fails(self):
        code, output = self.measure(
            TENANT_INVENTORY, self.ADMIN_ONLY, {("192.0.2.11", 22), ("192.0.2.11", 3306)}
        )
        self.assertEqual(code, 1, output)
        self.assertIn("192.0.2.11:3306", output)
        self.assertIn("NIE powinien", output)

    def test_platform_admin_seat_reaches_infra_admin_ports_but_not_the_client_port(self):
        config = dict(self.ADMIN_ONLY, platform={"name": "probe-platform"})
        allowed = {("192.0.2.21", 22), ("192.0.2.31", 443)}
        code, output = self.measure(PLATFORM_INVENTORY, config, allowed)
        self.assertEqual(code, 0, output)
        code, output = self.measure(PLATFORM_INVENTORY, config, allowed | {("192.0.2.21", 6033)})
        self.assertEqual(code, 1, output)
        self.assertIn("192.0.2.21:6033", output)
        code, output = self.measure(PLATFORM_INVENTORY, config, {("192.0.2.21", 22)})
        self.assertEqual(code, 1, output)
        self.assertIn("192.0.2.31:443", output)



class ProbePartialFailureTests(unittest.TestCase):
    """Jeden potykajacy sie host nie moze skasowac pomiaru calej floty.

    `run_command` rzucalo `RuntimeError` na kazdym niezerowym rc `ansible`.
    Dwa najczestsze niezerowe rc to nie awaria narzedzia, tylko WYNIK pomiaru
    albo czesciowa niedostepnosc: `systemctl is-enabled firewalld` zwraca rc=1
    dokladnie wtedy, gdy firewalld jest wylaczony (czyli w sytuacji, ktora ta
    sonda ma raportowac), a jeden nieosiagalny wezel zabieral wyniki wszystkich
    pozostalych.
    """

    SAMPLE = (
        "g1 | SUCCESS | rc=0 >>\n"
        "enabled\n"
        "g2 | UNREACHABLE! => {\"changed\": false, \"msg\": \"timed out\"}\n"
        "g3 | FAILED | rc=1 >>\n"
        "disabled"
    )

    def run_probe_command(self, stdout, returncode):
        module = load_probe(TENANT_INVENTORY, CONFIG)
        module.COMMAND_FAILURES.clear()
        fake = mock.Mock(returncode=returncode, stdout=stdout, stderr="")
        with mock.patch.object(module.subprocess, "run", return_value=fake):
            return module, module.run_command("galera", "systemctl is-enabled firewalld")

    def test_nonzero_rc_still_yields_the_measurement(self):
        module, output = self.run_probe_command(self.SAMPLE, 2)
        self.assertEqual(output.get("g1"), "enabled")
        # rc=1 z `is-enabled` NIESIE wynik: firewalld jest wylaczony. Sonda ma
        # go zmierzyc i zglosic, a nie wywrocic sie na kodzie wyjscia.
        self.assertEqual(output.get("g3"), "disabled")

    def test_unreachable_host_is_recorded_as_failure_not_silence(self):
        module, output = self.run_probe_command(self.SAMPLE, 2)
        self.assertNotIn("g2", output)
        self.assertTrue(
            any("g2" in failure for failure in module.COMMAND_FAILURES),
            "nieosiagalny host zniknal bez sladu — sonda skonczylaby sie zielono",
        )

    def test_call_returning_nothing_at_all_is_reported(self):
        module, output = self.run_probe_command("", 4)
        self.assertEqual(output, {})
        self.assertEqual(len(module.COMMAND_FAILURES), 1)

    def test_module_failure_does_not_contaminate_previous_host_output(self):
        module, output = self.run_probe_command(
            'g1 | SUCCESS | rc=0 >>\nenabled\n'
            'g2 | FAILED! => {"msg": "module failed"}\n', 2
        )
        self.assertEqual(output, {"g1": "enabled"})
        self.assertTrue(any("g2" in failure for failure in module.COMMAND_FAILURES))

    def test_dead_ansible_path_reports_connectivity_not_invented_findings(self):
        """Gdy zaden host nie odpowiada, wynikiem jest brak lacznosci — nic wiecej.

        Wczesniej sonda dopisywala tu „brak modulu xt_conntrack": wniosek z
        CISZY, nie z pomiaru. Kod pozostaje 1, bo porazki lacznosci sa realne,
        ale zmyslone findingi o polityce Dockera znikaja z raportu.
        """
        module = load_probe(PLATFORM_INVENTORY, dict(CONFIG, platform={"name": "probe-platform"}))
        fake = mock.Mock(returncode=4, stdout="g1 | UNREACHABLE! => {}\n", stderr="")
        with (
            mock.patch.object(module.subprocess, "run", return_value=fake),
            mock.patch.object(module, "source_address", return_value="192.0.2.70"),
            mock.patch.object(module, "reachable", return_value=False),
            mock.patch("builtins.print") as printed,
        ):
            code = module.main()
        self.assertEqual(code, 1)
        messages = "\n".join(str(call) for call in printed.call_args_list)
        self.assertIn("g1: nieosiagalny", messages)
        self.assertNotIn("xtables", messages)

    def test_clean_run_passes_with_summary(self):
        module = load_probe(TENANT_INVENTORY, CONFIG)
        module.COMMAND_FAILURES.clear()
        with mock.patch("builtins.print") as printed:
            code = module.report([], "PASS: wszystko zmierzone")
        self.assertEqual(code, 0)
        printed.assert_called_once_with("PASS: wszystko zmierzone")


if __name__ == "__main__":
    unittest.main()
