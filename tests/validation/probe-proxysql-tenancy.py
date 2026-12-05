#!/usr/bin/env python3
"""Klastry dzielace jedna pare ProxySQL musza byc rozlaczne w jej tabelach.

Jedna para ProxySQL w HA obsluguje CALA flote. ProxySQL trzyma jednak
`mysql_servers`, `mysql_galera_hostgroups` i `mysql_users` w tabelach
GLOBALNYCH, wiec rozdzielenie klastrow jest wylacznie kwestia rozlacznych
identyfikatorow:

  * `proxysql.hostgroup_base`  -> writer/backup/reader/offline = base, +10, +20, +30
    f7_proxysql.yml wykonuje `DELETE FROM mysql_servers WHERE hostgroup_id IN (...)`
    dla WLASNYCH czterech ID. Przy wspolnej bazie drugi klaster kasuje backendy
    pierwszego i wypycha go z ProxySQL.

  * `proxysql.app_user`        -> wpis w `mysql_users`
    `default_hostgroup` tego wpisu decyduje, do KTOREGO klastra trafia polaczenie.
    Wspolna nazwa = drugi klaster przejmuje ruch aplikacji pierwszego.

Kolizja nie objawia sie bledem: `f7` konczy sie sukcesem, a pierwszy klaster po
prostu znika z ProxySQL. Dlatego pilnuje tego statyczna sonda, a nie recenzja.

Od 2026-08-21 warstwa wspolna (platform/<name>/platform.yml) jest jednostka
niezalezna od klastrow — KAZDY klaster jest najemca. Druga pola sondy pilnuje,
zeby sprzezenie wlasnosciowe nie wrocilo:

  * ZADEN cluster.yml nie zawiera `proxysql.role` — pole przestalo istniec razem
    z pojeciem wlasciciela pary; jego powrot oznacza, ze ktos znow uwaza warstwe
    wspolna za wlasnosc klastra, i instaluje pakiety cudzym lockfilem.
  * Zaden klaster nie deklaruje certificate_reference/private_key_reference
    we `proxysql.frontend_tls` — najemca deklaruje TYLKO komu ufa (ca_reference).
    Cert bedacy wlasnoscia najemcy wiazalby zywotnosc endpointu calej floty
    z zyciem jednego klastra.
  * Dla adresu endpointu, ktoremu klaster ufa (deklaruje frontend_tls), istnieje
    DOKLADNIE JEDNA definicja platformy — i to ona dostarcza pelny material
    frontendu. Zero dostawcow = cert, ktoremu nikt nie ufa, nigdy nie wstanie;
    dwie = dwa przebiegi waluja o ten sam VIP i cert.

Klastry o ROZLYNYCH endpointach nie moga na siebie wplynac i nie sa porownywane.

PASS: najemcy wspolnego endpointu sa rozlaczni, a material frontendu ma dokladnie
      jednego dostawce (platforme); pole proxysql.role nie istnieje.
FAIL: kazde naruszenie powyzszych.

`--self-test` falsyfikuje wlasne reguly na kopii definicji w katalogu
tymczasowym (wstrzykniecie `role: owner` MUSI zapalic FAIL) — nigdy na plikach
repozytorium.
"""

import re
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import yaml

DEFAULT_BASE = 10
DEFAULT_APP_USER = "app_user"

# Odwzorowanie z playbooks/vars/proxysql_hostgroups.yml: jedna baza rezerwuje
# cztery kolejne hostgroupy co 10, nie jeden identyfikator.
HOSTGROUP_ROLES = (("writer", 0), ("backup_writer", 10), ("reader", 20), ("offline", 30))
# Material, ktory najemca wolno sobie deklarowac — reszta nalezy do platformy.
TENANT_TLS_REFS = ("ca_reference",)
PLATFORM_TLS_REFS = ("ca_reference", "certificate_reference", "private_key_reference")


def load_definitions(root):
    """Zwraca (clusters, platforms, errors) — definicje pod danym rootem repo."""
    clusters = []
    errors = []
    clusters_dir = root / "clusters"
    for path in sorted(clusters_dir.glob("*/cluster.yml")) if clusters_dir.is_dir() else []:
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            errors.append(f"{path.relative_to(root).as_posix()}: nie da sie wczytac ({exc})")
            continue
        proxysql = cfg.get("proxysql") or {}
        clusters.append(
            {
                "name": (cfg.get("cluster") or {}).get("name") or path.parent.name,
                "path": path.relative_to(root).as_posix(),
                "endpoint": (proxysql.get("endpoint") or {}).get("address"),
                "frontend_tls": proxysql.get("frontend_tls") or {},
                "role": proxysql.get("role"),
                "base": int(proxysql.get("hostgroup_base", DEFAULT_BASE)),
                "app_user": proxysql.get("app_user", DEFAULT_APP_USER),
                "tls_mode": (cfg.get("tls") or {}).get("mode", "disabled"),
                "app_sql_probe": (cfg.get("monitoring") or {}).get("app_sql_probe") or {},
            }
        )

    platforms = []
    platform_dir = root / "platform"
    if platform_dir.is_dir():
        for path in sorted(platform_dir.glob("*/platform.yml")):
            try:
                cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                errors.append(f"{path.relative_to(root).as_posix()}: nie da sie wczytac ({exc})")
                continue
            proxysql = cfg.get("proxysql") or {}
            platforms.append(
                {
                    "name": (cfg.get("platform") or {}).get("name") or path.parent.name,
                    "path": path.relative_to(root).as_posix(),
                    "endpoint": (proxysql.get("endpoint") or {}).get("address"),
                    "frontend_tls": proxysql.get("frontend_tls") or {},
                    "infra_services": ((cfg.get("platform") or {}).get("infra") or {}).get("services") or [],
                }
            )
    return clusters, platforms, errors


def check_platform_ownership(clusters, platforms, violations):
    """Sprzezenie wlasnosciowe: proxysql.role, material frontendu, dostawca per endpoint."""
    for cluster in clusters:
        if cluster["role"] is not None:
            violations.append(
                f"{cluster['path']}: zawiera proxysql.role={cluster['role']!r} — pole "
                f"przestalo istniec, bo warstwa wspolna nie jest wlasnoscia zadnego "
                f"klastra. Instalacja pary ProxySQL/VIP/materialu frontendu nalezy do "
                f"platform/*/platform.yml (make platform-*)."
            )
        owned = [
            ref
            for ref in PLATFORM_TLS_REFS
            if ref not in TENANT_TLS_REFS and cluster["frontend_tls"].get(ref)
        ]
        if owned:
            violations.append(
                f"{cluster['path']}: proxysql.frontend_tls deklaruje {', '.join(owned)} — "
                f"najemca moze deklarowac wylacznie {', '.join(TENANT_TLS_REFS)} (komu ufa). "
                f"Material frontendu wdraza definicja platformy; cert we wlasnosci najemcy "
                f"wiaze zywotnosc endpointu calej floty z jednym klastrem."
            )

    platforms_by_endpoint = defaultdict(list)
    for platform in platforms:
        if platform["endpoint"]:
            platforms_by_endpoint[platform["endpoint"]].append(platform)
    for endpoint, defs in sorted(platforms_by_endpoint.items()):
        if len(defs) > 1:
            violations.append(
                f"{endpoint}: {len(defs)} definicje platformy obsluguja ten sam endpoint "
                f"({', '.join(d['path'] for d in defs)}) — material frontendu musi miec "
                f"dokladnie jednego dostawce, inaczej przebiegi platform nadpisuja sobie "
                f"cert i VIP."
            )

    for cluster in clusters:
        if not cluster["frontend_tls"]:
            continue  # klaster nie deklaruje zaufania wspolnemu endpointowi
        defs = platforms_by_endpoint.get(cluster["endpoint"] or "", [])
        if len(defs) != 1:
            violations.append(
                f"{cluster['path']}: deklaruje zaufanie endpointowi {cluster['endpoint']!r}, "
                f"a istnieje dokladnie {len(defs)} definicji platformy o tym adresie — "
                f"bez DOKLADNIE jednej nie ma kto wdrazac certu, ktoremu ten klaster ufa."
            )
            continue
        platform = defs[0]
        missing = [ref for ref in PLATFORM_TLS_REFS if not platform["frontend_tls"].get(ref)]
        if missing:
            violations.append(
                f"{platform['path']}: jest jedynym dostawca materialu frontendu dla "
                f"{cluster['path']}, a nie deklaruje {', '.join(missing)} — endpoint "
                f"pozostanie bez tozsamosci albo bez CA do weryfikacji."
            )


# Para szablonowa (example-cluster / platform/example) jest wyjety: inwentarz
# platformy szablonu jest celowo niepelny (brak grupy `app` — W2 z audytu), a
# swiezy deployment i tak przepisuje oba pliki. Regula pilnuje zywych najemcow.
TEMPLATE_TENANTS = {"example-cluster"}



def _group_hosts(inventory_path, groups):
    """hostname -> ansible_host dla grup warstwy wspoldzielonej w tym inwentarzu."""
    data = yaml.safe_load(inventory_path.read_text(encoding="utf-8")) or {}
    children = (data.get("all") or {}).get("children") or {}
    hosts = {}
    for group in groups:
        for name, fields in ((children.get(group) or {}).get("hosts") or {}).items():
            hosts[name] = str((fields or {}).get("ansible_host", ""))
    return hosts


def check_shared_inventory_copies(clusters, platforms, root, violations):
    """Kopia grup warstwy wspoldzielonej w inwentarzu najemcy MUSI byc tozsama
    z oryginalem platformy dla hostow zarzadzanych przez te platforme.

    `proxysql` i `app` zawsze naleza do platformy. `infra` moze byc swiadomie
    poza platforma, gdy `platform.infra.services: []` oznacza zewnetrzny,
    zachowany host MinIO/PMM; tenant nadal potrzebuje wtedy grupy `infra`, aby
    galera_backup mogl delegowac provisioning do tego hosta.

    Kazdy inwentarz najemcy nosi recznie kopiowane grupy platformowe (jeden
    inventory na przebieg klastrowy — decyzja architektoniczna). Zmiana adresu
    wezla w platformie bez aktualizacji najemcow = f7 konfiguruje inna
    instancje ProxySQL niz ta pod VIP-em, po cichu.
    """
    platforms_by_endpoint = defaultdict(list)
    for platform in platforms:
        if platform["endpoint"]:
            platforms_by_endpoint[platform["endpoint"]].append(platform)

    for cluster in clusters:
        if cluster["name"] in TEMPLATE_TENANTS:
            continue
        inventory = root / "clusters" / cluster["name"] / "inventory.yml"
        if not inventory.is_file():
            continue
        defs = platforms_by_endpoint.get(cluster["endpoint"] or "", [])
        if len(defs) != 1:
            continue  # sprzecznosc dostawcy pilnuje check_platform_ownership
        platform = defs[0]
        platform_inventory = root / "platform" / platform["name"] / "inventory.yml"
        if not platform_inventory.is_file():
            continue
        # infra jest zarzadzana przez platforme WTEDY I TYLKO WTEDY, gdy deklaruje
        # uslugi w platform.infra.services. Zachowany zewnetrzny host (services: [])
        # celowo nie ma grupy w inwentarzu platformy; porownywanie go walidatorem
        # zamienialoby legalna zaleznosc najemcy na falszywy dryf.
        managed_groups = ("proxysql", "app")
        if platform["infra_services"]:
            managed_groups += ("infra",)
        original = _group_hosts(platform_inventory, managed_groups)
        copy = _group_hosts(inventory, managed_groups)
        for host in sorted(set(original) | set(copy)):
            if original.get(host) != copy.get(host):
                violations.append(
                    f"{inventory.relative_to(root).as_posix()}: kopia grupy "
                    f"platformowej — {host} ma {copy.get(host, 'BRAK')}, "
                    f"platforma ({platform_inventory.relative_to(root).as_posix()}) "
                    f"mowi {original.get(host, 'BRAK')} — najemca konfigurowalby "
                    f"w ProxySQL hosta, ktorego warstwa nie wystawia"
                )
        tenant_ca = cluster["frontend_tls"].get("ca_reference")
        platform_ca = platform["frontend_tls"].get("ca_reference")
        if tenant_ca and platform_ca and tenant_ca != platform_ca:
            violations.append(
                f"{cluster['path']}: proxysql.frontend_tls.ca_reference "
                f"{tenant_ca!r} rozni sie od CA wdrazanej przez te platforme "
                f"({platform_ca!r}) — klient weryfikuje cert, ktorego nikt tu "
                f"nie podpisal"
            )


def check_tenant_disjointness(clusters, root, violations):
    """Rozlacznosc najemcow na wspolnym endpoincie (kontrola sprzed wyodrebnienia platformy)."""
    by_endpoint = defaultdict(list)
    for cluster in clusters:
        if cluster["endpoint"]:
            by_endpoint[cluster["endpoint"]].append(cluster)
    for endpoint, tenants in sorted(by_endpoint.items()):
        if len(tenants) < 2:
            continue
        # Baza NIE jest pojedynczym identyfikatorem: zajmuje cztery hostgroupy
        # (base, +10, +20, +30). Porownywanie samych baz przepuszcza sasiadow —
        # 890 i 900 sa "rozne", a jednak 900 to backup_writer najemcy z baza 890,
        # wiec jego failover pisalby do cudzych wezlow. Porownujemy caly zakres.
        claimed = {}
        seen_user = {}
        for entry in tenants:
            collision = False
            for role, offset in HOSTGROUP_ROLES:
                hg = entry["base"] + offset
                owner = claimed.get(hg)
                if owner:
                    violations.append(
                        f"{endpoint}: {entry['name']} ({role} hostgroup {hg}) zajmuje "
                        f"hostgroupe najemcy {owner[0]} ({owner[1]}) — bazy "
                        f"{entry['base']} i {owner[2]} zachodza na siebie, wiec ruch "
                        f"jednego klastra trafi do wezlow drugiego ({entry['path']})"
                    )
                    collision = True
            if not collision:
                for role, offset in HOSTGROUP_ROLES:
                    claimed[entry["base"] + offset] = (entry["name"], role, entry["base"])

            other_user = seen_user.get(entry["app_user"])
            if other_user:
                violations.append(
                    f"{endpoint}: {entry['name']} i {other_user} maja ten sam "
                    f"proxysql.app_user={entry['app_user']!r} — wpis w mysql_users "
                    f"jest globalny, wiec ruch trafi do jednego klastra ({entry['path']})"
                )
            else:
                seen_user[entry["app_user"]] = entry["name"]

        # CA backendu tez jest zasobem wspoldzielonym. Do 2026-08-15 f7 zapisywalo
        # je do GLOBALNEJ zmiennej `mysql-ssl_p2s_ca` pod stala sciezka
        # /etc/mysql/tls/ca.pem, wiec drugi klaster z tls.mode=full nadpisywal CA
        # pierwszego — bez zadnego bledu, po prostu przestawal przechodzic
        # weryfikacje. Naprawione przez `mysql_servers_ssl_params` (ssl_ca per
        # hostname, ProxySQL >= 2.6) i sciezke per klaster.
        #
        # Ta sonda NIE zabrania juz dwoch klastrow TLS. Sprawdza, czy mechanizm,
        # ktory to umozliwil, nadal jest w kodzie — cofniecie naprawy ma znowu
        # zapalic czerwone, zamiast po cichu wrocic do nadpisywania CA.
        tls_clusters = [e["name"] for e in tenants if e["tls_mode"] == "full"]
        if len(tls_clusters) > 1:
            f7_path = root / "playbooks" / "f7_proxysql.yml"
            if not f7_path.exists():
                violations.append(
                    f"{endpoint}: nie moge odczytac playbooks/f7_proxysql.yml, zeby "
                    f"sprawdzic izolacje CA przy {len(tls_clusters)} klastach TLS"
                )
                continue
            f7_src = f7_path.read_text(encoding="utf-8")
            trust_task_path = root / "playbooks" / "tasks" / "proxysql_ca_trust.yml"
            ca_sources = [f7_src]
            if trust_task_path.exists():
                ca_sources.append(trust_task_path.read_text(encoding="utf-8"))
            combined_src = "\n".join(ca_sources)

            if "mysql_servers_ssl_params" not in combined_src:
                violations.append(
                    f"{endpoint}: {len(tls_clusters)} klastry maja tls.mode=full "
                    f"({', '.join(sorted(tls_clusters))}), a f7_proxysql.yml / tasks/proxysql_ca_trust.yml nie uzywa "
                    f"mysql_servers_ssl_params — CA idzie do globalnej zmiennej i drugi "
                    f"klaster nadpisze CA pierwszego."
                )
            if re.search(r"UPDATE\s+global_variables[^;]*mysql-ssl_p2s_ca", combined_src, re.S | re.I):
                violations.append(
                    f"{endpoint}: f7_proxysql.yml nadal zapisuje globalne "
                    f"`mysql-ssl_p2s_ca`. Przy {len(tls_clusters)} klastrach TLS ta zmienna "
                    f"jest pulapka: nadpisuje ja ostatni przebieg."
                )
            if "proxysql_cluster_tls_dir" not in combined_src or "cluster.name" not in combined_src:
                violations.append(
                    f"{endpoint}: CA backendu nie ma sciezki per klaster. Wiersze "
                    f"mysql_servers_ssl_params wskazujace na TEN SAM plik kolidowaly by "
                    f"tak samo jak zmienna globalna."
                )
    return by_endpoint


def check_app_sql_probe_ports(clusters, violations):
    """Port metryk sondy SQL na danym hoscie nalezy do jednego najemcy.

    PMM nadaje etykiety najemcy temu, co zeskrobie pod zarejestrowanym portem.
    Dwa klastry z tym samym host:port to jeden eksporter i jeden wynik dla obu.
    """
    owners = {}
    for cluster in clusters:
        probe = cluster["app_sql_probe"]
        if cluster["name"] in TEMPLATE_TENANTS or not probe:
            continue
        key = (probe.get("host"), probe.get("metrics_port"))
        owner = owners.setdefault(key, cluster["name"])
        if owner != cluster["name"]:
            violations.append(
                f"{cluster['path']}: monitoring.app_sql_probe {key[0]}:{key[1]} "
                f"zajmuje juz sonda klastra {owner} — PMM obu najemcow czytalby "
                f"ten sam eksporter"
            )


def check(root):
    """Pelny przebieg sondy; zwraca (violations, najemcy per endpoint)."""
    clusters, platforms, errors = load_definitions(root)
    violations = list(errors)
    check_platform_ownership(clusters, platforms, violations)
    check_shared_inventory_copies(clusters, platforms, root, violations)
    by_endpoint = check_tenant_disjointness(clusters, root, violations)
    check_app_sql_probe_ports(clusters, violations)
    return violations, by_endpoint


def self_test(root):
    """Falsyfikacja wlasnych regul na kopii definicji — nigdy na plikach repo."""

    def fresh_clusters(work):
        shutil.rmtree(work / "clusters")
        shutil.copytree(root / "clusters", work / "clusters")

    def inject_role(work):
        target = work / "clusters" / "finalclaude-r10" / "cluster.yml"
        if not target.exists():
            target = next((work / "clusters").glob("*/cluster.yml"), None)
        if target is None:
            return False
        text = target.read_text(encoding="utf-8")
        anchor = "\nproxysql:\n"
        if anchor not in text:
            return False
        target.write_text(
            text.replace(anchor, '\nproxysql:\n  role: "owner"\n', 1), encoding="utf-8"
        )
        return True

    def inject_material(work):
        candidates = [
            path
            for path in sorted((work / "clusters").glob("*/cluster.yml"))
            if "  frontend_tls:\n" in path.read_text(encoding="utf-8")
        ]
        target = candidates[0] if candidates else None
        if target is None:
            return False
        text = target.read_text(encoding="utf-8")
        marker = "  frontend_tls:\n"
        if marker not in text:
            return False
        target.write_text(
            text.replace(marker, marker + '    certificate_reference: "injected.pem"\n', 1),
            encoding="utf-8",
        )
        return True

    def inject_infra_drift(work):
        """Podmienia adres kopii grupy infra najemcy platformy zarzadzajacej
        infra (niepuste platform.infra.services). Zwraca False, gdy repo nie
        ma pary platforma-zarzadzajaca/najemca — falsyfikacja wtedy nie rusza."""
        for pfile in sorted((work / "platform").glob("*/platform.yml")):
            pdef = yaml.safe_load(pfile.read_text(encoding="utf-8")) or {}
            services = ((pdef.get("platform") or {}).get("infra") or {}).get("services") or []
            if not services:
                continue
            pinv = pfile.parent / "inventory.yml"
            if not pinv.is_file():
                continue
            hosts = _group_hosts(pinv, ("infra",))
            if not hosts:
                continue
            addr = str(next(iter(hosts.values())))
            for inv in sorted((work / "clusters").glob("*/inventory.yml")):
                if inv.parent.name in TEMPLATE_TENANTS:
                    continue
                text = inv.read_text(encoding="utf-8")
                if "infra:" not in text or addr not in text:
                    continue
                inv.write_text(text.replace(addr, "203.0.113.9", 1), encoding="utf-8")
                return True
        return False

    def inject_shared_probe_port(work):
        """Daje drugiemu najemcy host:port sondy SQL pierwszego (tylko kopia w tmp)."""
        definitions = [
            (path, yaml.safe_load(path.read_text(encoding="utf-8")) or {})
            for path in sorted((work / "clusters").glob("*/cluster.yml"))
            if path.parent.name not in TEMPLATE_TENANTS
        ]
        source = next(
            (cfg["monitoring"]["app_sql_probe"] for _, cfg in definitions
             if (cfg.get("monitoring") or {}).get("app_sql_probe")),
            None,
        )
        target = next(
            ((path, cfg) for path, cfg in definitions
             if (cfg.get("monitoring") or {}).get("app_sql_probe") != source),
            None,
        )
        if source is None or target is None:
            return False
        path, cfg = target
        (cfg.get("monitoring") or cfg.setdefault("monitoring", {}))["app_sql_probe"] = dict(source)
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        return True

    results = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copytree(root / "clusters", work / "clusters")
        if (root / "platform").is_dir():
            shutil.copytree(root / "platform", work / "platform")
        # check() czyta playbooks/f7_proxysql.yml przy endpoincie z >1 najemca
        # full-TLS — bez tej kopii czysta kopia dalaby dwa falszywe naruszenia.
        shutil.copytree(root / "playbooks", work / "playbooks")

        violations, _ = check(work)
        results.append(("czysta kopia definicji przechodzi", not violations))

        injected = inject_role(work)
        violations, _ = check(work)
        results.append(
            (
                "wstrzykniecie proxysql.role=owner do cluster.yml zapala FAIL",
                injected and any("proxysql.role" in v for v in violations),
            )
        )

        fresh_clusters(work)
        injected = inject_material(work)
        violations, _ = check(work)
        results.append(
            (
                "certificate_reference w frontend_tls najemcy zapala FAIL",
                injected and any("certificate_reference" in v for v in violations),
            )
        )

        fresh_clusters(work)
        # Adres bierzemy Z DRZEWA, nie z literalu: fixture przywiazany do
        # `192.168.1.119` cicho przestawal wstrzykiwac dryf, gdy definicja z tym
        # adresem znikala — samo-test raportowal wtedy ZONK zamiast chronic regule.
        injected = False
        for inventory in sorted((work / "clusters").glob("*/inventory.yml")):
            children = (yaml.safe_load(inventory.read_text(encoding="utf-8")) or {}).get(
                "all", {}
            ).get("children", {})
            hosts = (children.get("proxysql") or {}).get("hosts") or {}
            address = next(
                (h.get("ansible_host") for h in hosts.values() if isinstance(h, dict) and h.get("ansible_host")),
                None,
            )
            if not address:
                continue
            before = inventory.read_text(encoding="utf-8")
            after = before.replace(address, "192.168.1.199", 1)
            if after != before:
                inventory.write_text(after, encoding="utf-8")
                injected = True
                break
        violations, _ = check(work)
        results.append(
            (
                "dryf adresu kopii grupy platformowej zapala FAIL",
                injected and any("kopia grupy" in v for v in violations),
            )
        )
        fresh_clusters(work)

        fresh_clusters(work)
        injected = inject_infra_drift(work)
        violations, _ = check(work)
        results.append(
            (
                "dryf kopii infra u zarzadzajacej platformy zapala FAIL",
                injected and any("kopia grupy" in v for v in violations),
            )
        )
        fresh_clusters(work)

        injected = inject_shared_probe_port(work)
        violations, _ = check(work)
        results.append(
            (
                "wspolny host:port sondy SQL dwoch najemcow zapala FAIL",
                injected and any("app_sql_probe" in v for v in violations),
            )
        )
        fresh_clusters(work)

        fresh_clusters(work)
        if (work / "platform").is_dir():
            shutil.rmtree(work / "platform")
        violations, _ = check(work)
        results.append(
            (
                "brak definicji platformy dla zaufanego endpointu zapala FAIL",
                any("definicji platformy" in v for v in violations),
            )
        )

    passed = all(ok for _, ok in results)
    for description, ok in results:
        print(f"  {'OK ' if ok else 'ZONK'} {description}")
    print(f"{'PASS' if passed else 'FAIL'}: samo-test sondy najemstwa ProxySQL")
    return 0 if passed else 1


def main():
    argv = sys.argv[1:]
    if argv and argv[0] == "--self-test":
        return self_test(Path.cwd())
    if argv:
        print("usage: probe-proxysql-tenancy.py [--self-test]", file=sys.stderr)
        return 2

    violations, by_endpoint = check(Path.cwd())
    if violations:
        print("FAIL: najemcy wspolnego ProxySQL nie sa rozlaczni albo warstwa wspolna nie ma jednoznacznego wlasciciela:")
        for violation in violations:
            print(f"  - {violation}")
        return 1

    shared = {e: len(c) for e, c in by_endpoint.items() if len(c) > 1}
    if shared:
        detail = ", ".join(f"{e} ({n} najemcow)" for e, n in sorted(shared.items()))
        print(f"PASS: wspolne endpointy rozlaczne — {detail}")
    else:
        print("PASS: zaden endpoint ProxySQL nie jest wspoldzielony")
    return 0


if __name__ == "__main__":
    sys.exit(main())
