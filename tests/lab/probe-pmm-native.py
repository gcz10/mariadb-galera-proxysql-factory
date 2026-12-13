#!/usr/bin/env python3
"""Verify the cluster's native PMM inventory, metrics and alerting."""

import math
import os
import re
import sys
import time
import yaml
from urllib.parse import quote
from alert_identity import alert_uid_prefixes
from _probe_common import pmm_get_json

PMM_USER = os.environ.get("PMM_ADMIN_USER", "admin")
PMM_PASSWORD = os.environ.get("PMM_ADMIN_PASSWORD")
CONFIG_PATH = os.environ.get(
    "CLUSTER_CONFIG", "clusters/example-cluster/cluster.yml"
)
with open(CONFIG_PATH, encoding="utf-8") as config_file:
    CLUSTER_CONFIG = yaml.safe_load(config_file)
INVENTORY_PATH = os.environ.get(
    "CLUSTER_INVENTORY",
    os.path.join(os.path.dirname(CONFIG_PATH), "inventory.yml"),
)
with open(INVENTORY_PATH, encoding="utf-8") as inventory_file:
    INVENTORY = yaml.safe_load(inventory_file)
PMM_CONFIG = CLUSTER_CONFIG["monitoring"]["pmm"]
PMM_DECLARED_URL = PMM_CONFIG["server_url"].rstrip("/")
PMM_URL = os.environ.get("PMM_SERVER_URL", PMM_DECLARED_URL).rstrip("/")
with open(CLUSTER_CONFIG["versions"]["lock_file"], encoding="utf-8") as lock_file:
    VERSION_LOCK = yaml.safe_load(lock_file)


CLUSTER = PMM_CONFIG["cluster_name"]
INVENTORY_GROUPS = INVENTORY["all"]["children"]
GALERA_HOSTS = INVENTORY_GROUPS["galera"]["hosts"]
PROXYSQL_HOSTS = INVENTORY_GROUPS["proxysql"]["hosts"]
# Wezly ProxySQL sa WSPOLNE dla floty i rejestruje je w PMM wylacznie warstwa
# wspolna (`make platform-monitoring`). Do 2026-08-21 robil to klaster
# z `proxysql.role: owner` i ta sonda miala galaz ownera z domyslna wartoscia
# `owner` — po usunieciu pola KAZDY najemca bylby uznany za ownera i sonda
# wymagalaby od niego wezlow `<cluster>-fcp1/2`, ktorych f11 slusznie nie
# tworzy. Najemca nie ma tam wlasnych eksporterow: pmm-agent ma jedna tozsamosc
# node per host, wiec rejestracja pod etykieta najemcy dublowalaby metryki
# tej samej maszyny (pilnuje tego `tests/lab/probe-platform.py`).
#
# Hosty z LOKALNYM pmm-agentem (monitoring.agent_groups) sa w PMM wezlami
# NATYWNYMI: node_exporter pochodzi z paczki pmm-client, nie z tarballa, i nie
# ma dla nich uslugi `external`. Kontrakt jest wiec dwutrybowy — mieszanie go
# dawaloby falszywe FAIL na kazdym zmigrowanym hoscie.
AGENT_GROUPS = set((CLUSTER_CONFIG.get("monitoring") or {}).get("agent_groups") or [])
_GROUPS = {"galera": GALERA_HOSTS}
AGENT_HOSTS = {
    host
    for group in AGENT_GROUPS
    for host in _GROUPS.get(group, {})
}
_ALL_MONITORED = dict(GALERA_HOSTS)
# Zbior WEZLOW jest wspolny dla obu trybow: pmm-agent rejestruje wezel generic
# tak samo jak sciezka agentless, wiec asercja zbioru wezlow i zapytania o metryki
# (filtrowane po node_name) MUSZA obejmowac wszystkie monitorowane hosty. Zawezenie
# go do agentless bylo bledem: dla klastra w calosci na pmm-client zbior byl PUSTY,
# przez co filtry metryk nie trafialy w nic i sonda raportowala brak backupu, ktory
# w rzeczywistosci dzialal.
MONITORED_HOSTS = dict(_ALL_MONITORED)
# Tylko te hosty maja usluge `external` node-exporter i binarke z tarballa —
# na hostach z pmm-agentem node_exporter pochodzi z paczki i nie ma tam uslugi
# external ani wersji z lockfile.
AGENTLESS_HOSTS = {h: v for h, v in _ALL_MONITORED.items() if h not in AGENT_HOSTS}
EXPECTED_NODES = {}
for host_name, host_vars in MONITORED_HOSTS.items():
    address = host_vars.get(
        "galera_node_address",
        host_vars.get("proxysql_node_address", host_vars["ansible_host"]),
    )
    EXPECTED_NODES[f"{CLUSTER}-{host_name}"] = address
# Nazwa uslugi MySQL zalezy od trybu: sciezka agentless rejestruje
# "<cluster>-<host>-mysql" (zdalny exporter pod agentem serwera), a host z lokalnym
# pmm-agentem "<cluster>-<host>-mysql-agent" (f11_pmm_agent.yml) — inaczej obie
# nazwy kolidowalyby na tym samym wezle.
EXPECTED_MYSQL = {
    (f"{CLUSTER}-{host_name}-mysql-agent" if host_name in AGENT_HOSTS
     else f"{CLUSTER}-{host_name}-mysql"): f"{CLUSTER}-{host_name}"
    for host_name in GALERA_HOSTS
}
# Typ agenta QAN wynika z monitoring.qan_source (slowlog wymaga lokalnego agenta).
QAN_AGENT_TYPE = (
    f"qan_mysql_{(CLUSTER_CONFIG.get('monitoring') or {}).get('qan_source', 'perfschema')}_agent"
)
# Usluga external node-exporter istnieje TYLKO dla hostow agentless.
EXPECTED_NODE_EXPORTERS = {
    f"{CLUSTER}-{host}-node-exporter" for host in AGENTLESS_HOSTS
}
# Podzial wezlow wg trybu. Asercje SZCZEGOLOWE musza sie rozejsc, bo na hoscie z
# lokalnym pmm-agentem node_exporter jest AGENTEM pod pmm_agent_id, a nie usluga
# `external` — zadanie uslugi dawaloby falszywy FAIL na zdrowej instalacji.
AGENT_NODES = {f"{CLUSTER}-{host}" for host in _ALL_MONITORED if host in AGENT_HOSTS}
AGENTLESS_NODES = {f"{CLUSTER}-{host}" for host in AGENTLESS_HOSTS}
# Pierwszy wezel Galera wg inventory — NIE zaszyte "gnode1".
FIRST_GALERA_NODE = f"{CLUSTER}-{next(iter(GALERA_HOSTS))}"
# Eksportery metryk ProxySQL naleza do warstwy wspolnej i sonda NAJEMCY nigdy
# ich nie oczekuje. Weryfikuje je `probe-platform.py` z `make platform-verify`.
EXPECTED_PROXYSQL: set[str] = set()
EXPECTED_CREDENTIALS_REVISION = str(PMM_CONFIG["credentials_revision"])
EXPECTED_NODE_EXPORTER_VERSION = str(VERSION_LOCK["node_exporter"]["version"])
EXPECTED_PMM_VERSION = str(VERSION_LOCK["pmm"]["version"])
# Lifecycle config gauges. WYPROWADZANE z cluster.yml, nie zaszyte: playbook
# liczy je z tej samej konfiguracji (f11_freshness.yml), wiec zaszyta wartosc
# opisywala tylko klaster, na ktorym sonde pisano. `isa_tls_monitoring_enabled`
# bylo na sztywno 0 i kazdy klaster z tls.mode=full oblewal sonde, mimo ze
# playbook publikowal poprawna 1.
TLS_MODE = CLUSTER_CONFIG.get("tls", {}).get("mode", "disabled")
# Klaster moze swiadomie nie miec kopii (magazyn bywa usluga zewnetrzna). Wtedy
# metryki backupu nie istnieja i NIE MOGA byc wymagane — inaczej monitoring
# zglasza brak czegos, czego nikt nie obiecal, a bramka nigdy nie jest zielona.
BACKUP_ENABLED = bool(CLUSTER_CONFIG.get("backup", {}).get("enabled", True))
# Rejestracja w PMM jest deklaracja klastra, tak samo jak backup.
MONITORING_ENABLED = bool(CLUSTER_CONFIG.get("monitoring", {}).get("enabled", True))
# Rodzaj srodowiska z deklaracji klastra. Produkcja korzysta z ZEWNETRZNEGO PMM
# zarzadzanego przez operatora (dowolna dystrybucja), laboratorium i staging
# z Dockera zbudowanego z lockfile.
ENVIRONMENT = (CLUSTER_CONFIG.get("cluster") or {}).get("environment", "")
# Harmonogram tygodniowy + 1 dzien zapasu.
RESTORE_DRILL_MAX_AGE_HOURS = 8 * 24
# Oba źródła używane przez alert restore-drill-stale.
RESTORE_DRILL_METRICS = (
    "isa_restore_test_last_success_unixtime",
    "galera_restore_last_success_unixtime",
)
RESTORE_DRILL_STATE = "restore_drill"

APP_SQL_SUCCESS = "isa_app_sql_probe_success"
APP_SQL_LAST_ATTEMPT = "isa_app_sql_probe_last_attempt_unixtime"
# Same freshness budget as the application SQL alert.
APP_SQL_MAX_AGE_SECONDS = 180


def restore_drill_enabled(cluster_config):
    """Czy swiezosc restore drill jest WYMAGANA — jeden predykat calej sondy.

    `backup.restore_test_schedule` jest polem wymaganym w schemacie, wiec brak
    cwiczen to wartosc `disabled` (albo pusty napis), a NIE brak pola. To jest
    niepusty napis: sonda traktowala go jak harmonogram i wymagala swiezego
    drillu od klastra, ktory go swiadomie nie wykonuje (produkcja — drille
    naleza do osobnego srodowiska nieprodukcyjnego). Te sama definicje maja
    f11_freshness.yml (bramka metryki) i f15_alerts.yml (regula
    `restore-drill-stale`).
    """
    backup = cluster_config.get("backup") or {}
    if not bool(backup.get("enabled", True)):
        return False
    schedule = str(backup.get("restore_test_schedule", "") or "").strip()
    return schedule not in ("", "disabled")


def lifecycle_expectations(cluster_config):
    """Metryki cyklu zycia wymagane od TEGO klastra.

    Zwraca (bramki config -> wartosc, czy wymagac swiezosci drillu,
    metryki runnera backupu). Bramka `isa_restore_test_monitoring_enabled` jest
    publikowana zawsze i sonda wymaga jej DOKLADNEJ wartosci (0 przy drillu
    wylaczonym); sama swiezosc drillu jest wymagana tylko przy 1.
    """
    backup_enabled = bool((cluster_config.get("backup") or {}).get("enabled", True))
    tls_mode = (cluster_config.get("tls") or {}).get("mode", "disabled")
    restore_enabled = restore_drill_enabled(cluster_config)
    config_metrics = {
        "isa_restore_test_monitoring_enabled": 1 if restore_enabled else 0,
        "isa_tls_monitoring_enabled": 1 if tls_mode == "full" else 0,
    }
    backup_metrics = (
        [
            "galera_backup_last_success_unixtime",
            "galera_backup_last_failure_unixtime",
            "galera_backup_last_run_success",
            "galera_backup_last_size_bytes",
            "galera_backup_last_duration_seconds",
        ]
        if backup_enabled
        else []
    )
    return config_metrics, restore_enabled, backup_metrics


# ISC-49 freshness unixtimes: non-zero + within an age window after F10 runs.
BACKUP_FRESHNESS_SLA_HOURS = int(CLUSTER_CONFIG["backup"]["freshness_sla_hours"])
(
    EXPECTED_CONFIG_METRICS,
    RESTORE_DRILL_REQUIRED,
    EXPECTED_GALERA_BACKUP_METRICS,
) = lifecycle_expectations(CLUSTER_CONFIG)


def state_metric_queries(cluster_config):
    """Zapytania instant dla metryk cyklu zycia TEGO klastra.

    Swiezosc drillu jest JEDNYM zapytaniem po obu zrodlach. Automatyczny drill
    publikuje `galera_restore_last_success_unixtime` (plik mostka, dowolny
    wezel), a sciezka Ansible — `isa_restore_test_last_success_unixtime` na
    `galera[0]`. Sprawdzanie tylko drugiego z nich ogloszalo przeterminowany
    drill mimo swiezego wyniku automatycznego (zmierzone na Orionie
    2026-12-06). `max` daje wspolny wynik takze wtedy, gdy jedno zrodlo nie
    istnieje — dokladnie jak regula `restore-drill-stale`.
    """
    config_metrics, restore_enabled, backup_metrics = lifecycle_expectations(
        cluster_config
    )
    cluster = cluster_config["monitoring"]["pmm"]["cluster_name"]
    selector = f'cluster="{cluster}"'
    queries = {
        name: quote(f"{name}{{{selector}}}")
        for name in (*config_metrics, *backup_metrics)
    }
    # Stara seria mierzyła tylko pierwszy liść, więc nie dowodzi pokrycia.
    scope = "galera-proxysql" if config_metrics["isa_tls_monitoring_enabled"] else ""
    queries["isa_tls_cert_expiry_unixtime"] = quote(
        f'isa_tls_cert_expiry_unixtime{{{selector},tls_scope="{scope}"}}'
    )
    if restore_enabled:
        sources = "|".join(RESTORE_DRILL_METRICS)
        queries[RESTORE_DRILL_STATE] = quote(
            f'max({{__name__=~"{sources}",{selector}}})'
        )
    return queries
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Zrodlo regul ISC-47: definicje w vars + bramki w playbooku.
ALERT_SOURCE_PATHS = (
    os.path.join(REPO_ROOT, "playbooks", "vars", "alert_rules.yml"),
    os.path.join(REPO_ROOT, "playbooks", "f15_alerts.yml"),
)


def get_json(path):
    """Polaczenie pod PMM_URL, weryfikacja certu pod adresem ZADEKLAROWANYM.

    Sonda honorowala `PMM_SERVER_URL` juz wczesniej, ale weryfikowala cert pod
    adresem POLACZENIA — przy tunelu na loopback konczylo sie to wyjatkiem TLS.
    Rozdzielenie zyje w `_probe_common`, wspolne z `probe-platform.py`.
    """
    return pmm_get_json(PMM_URL, PMM_DECLARED_URL, PMM_USER, PMM_PASSWORD, path, PMM_CONFIG)


def check(condition, message, failures):
    if not condition:
        failures.append(message)


def backup_metric_valid(metric_name, results, value, now, probe_started):
    """Czy seria metryki backupu jest wiarygodna dla CALEGO klastra.

    WEZEL-PRODUCENT NIE JEST CZESCIA KONTRAKTU. Donora wybiera runner przy
    starcie (backup hostgroup ProxySQL), wiec plik `.prom` powstaje na tym
    wezle, ktory faktycznie wykonal kopie — niekoniecznie na pierwszym z
    inwentarza. Przypiecie do FIRST_GALERA_NODE oblewalo zdrowy klaster za
    kazdym razem, gdy host harmonogramu byl writerem i elekcja slusznie
    przeniosla backup gdzie indziej (zmierzone 2026-09-12).

    Zostaje mocniejsza czesc: DOKLADNIE JEDNA seria (dwie znacza porzucony plik
    na bylym donorze), producent nalezy do wezlow TEGO klastra, etykiety zgadzaja
    sie z deklaracja, a probka jest swiezsza niz start sondy.
    """
    if len(results) != 1:
        return False
    labels = results[0]["metric"]
    if labels.get("node_name") not in EXPECTED_NODES:
        return False
    if labels.get("logical_cluster") != CLUSTER_CONFIG["cluster"]["name"]:
        return False
    if labels.get("backend") != CLUSTER_CONFIG["backup"]["destination"]:
        return False
    if float(results[0]["value"][0]) < probe_started:
        return False
    if metric_name == "galera_backup_last_success_unixtime":
        return bool(
            value and value > 0 and (now - value) <= BACKUP_FRESHNESS_SLA_HOURS * 3600
        )
    if metric_name == "galera_backup_last_run_success":
        return value == 1
    if metric_name == "galera_backup_last_size_bytes":
        return bool(value and value > 0)
    return value is not None and value >= 0


def wait_for_fresh_metrics(queries, started_at, timeout=90):
    """Poll instant queries until every expected series was scraped after this probe.

    Kazda runda odpytuje KOMPLET zapytan. Wczesniej petla przerywala sie na pierwszym
    niespelnionym warunku, wiec wszystkie dalsze zapytania nigdy nie trafialy do
    wyniku i raportowaly sie jako `[]` — jedna realna usterka produkowala kilkanascie
    widmowych "brak metryki" dla danych, ktore w rzeczywistosci plynely.
    """
    deadline = time.monotonic() + timeout
    latest = {}
    while True:
        pending = False
        for name, (query, expected_count) in queries.items():
            try:
                response = get_json(f"/prometheus/api/v1/query?query={query}")
                results = response.get("data", {}).get("result", [])
            except (OSError, TypeError, ValueError):
                results = []
            latest[name] = results
            if len(results) != expected_count or not all(
                float(result["value"][0]) >= started_at for result in results
            ):
                pending = True
        if not pending or time.monotonic() >= deadline:
            return latest
        time.sleep(2)


def app_sql_probe_failure(cluster, host, probe_started, *, timeout=90):
    """Require the latest app-attempt pair from one scrape, not alert state."""
    service = f"{cluster}-app-sql-probe"
    expected_labels = {
        "cluster": cluster, "service_name": service,
        "probe_cluster": cluster, "probe_host": host,
    }
    context = f"application SQL via VIP ({service} on {host})"
    # A range selector returns original scrape timestamps. Request both gauges
    # together and never combine a newer attempt time with an older success.
    query = quote(
        f'{{__name__=~"{APP_SQL_SUCCESS}|{APP_SQL_LAST_ATTEMPT}",'
        f'service_name="{service}"}}[{APP_SQL_MAX_AGE_SECONDS}s]'
    )
    deadline = time.monotonic() + timeout
    while True:
        try:
            response = get_json(f"/prometheus/api/v1/query?query={query}")
            data = response["data"]
            results = data["result"]
            if (response["status"] != "success" or data["resultType"] != "matrix"
                    or not isinstance(results, list)):
                return f"{context}: invalid PMM response"
            if response.get("isPartial"):
                return f"{context}: incomplete PMM response"

            samples = {}
            for series in results:
                labels = series["metric"]
                name = labels["__name__"]
                if name not in (APP_SQL_SUCCESS, APP_SQL_LAST_ATTEMPT) or name in samples:
                    return f"{context}: unexpected or ambiguous metric series ({name})"
                if any(labels.get(key) != value for key, value in expected_labels.items()):
                    return f"{context}: unexpected cluster or probe labels ({name})"
                timestamp, value = series["values"][-1]
                samples[name] = (labels, float(timestamp), float(value))
        except (OSError, RuntimeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
            return f"{context}: PMM query failed or returned invalid samples"

        if len(samples) == 2:
            success_labels, scrape_at, success = samples[APP_SQL_SUCCESS]
            attempt_labels, attempt_scrape_at, attempted_at = samples[APP_SQL_LAST_ATTEMPT]
            if (
                scrape_at != attempt_scrape_at
                or success_labels.keys() != attempt_labels.keys()
                or any(
                    attempt_labels[key] != value
                    for key, value in success_labels.items()
                    if key != "__name__"
                )
            ):
                return f"{context}: success and last attempt are not from the same scrape"

            now = time.time()
            if not 0 < scrape_at <= now:
                return f"{context}: invalid or future PMM scrape time ({scrape_at})"
            if scrape_at >= probe_started:
                if not 0 < attempted_at <= scrape_at:
                    return f"{context}: missing, invalid or future last attempt ({attempted_at})"
                age = now - attempted_at
                if age > APP_SQL_MAX_AGE_SECONDS:
                    return f"{context}: last SQL attempt is stale ({age:.1f}s old)"
                if success != 1:
                    return f"{context}: last SQL attempt did not succeed (success={success})"
                return None

        if time.monotonic() >= deadline:
            return f"{context}: no complete pair scraped since verification started"
        time.sleep(2)


def read_alerts_source():
    source = ""
    for path in ALERT_SOURCE_PATHS:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                source += handle.read() + "\n"
    return source


def expected_alert_rule_uids(cluster_config, alerts_source):
    """(uid-y regul ISC-47 tego klastra, uid-y regul warstwy wspolnej).

    Reguly czytamy BLOKAMI, nie pojedyncza regexpa po UID: kazdy wpis moze
    nosic marker (`shared`, `requires_tls`, `requires_backup`,
    `requires_s3_retention`, `requires_restore_drill`, `requires_app_sql_probe`), ktory decyduje, czy regula w ogole powstaje dla
    TEGO klastra. Sama lista UID-ow tego nie widzi i sonda zadalaby od klastra
    regul, ktorych f15 u niego swiadomie nie tworzy. Bramki sa TE SAME, co
    `f15_effective_rules` w f15_alerts.yml.
    """
    cluster_label = cluster_config["monitoring"]["pmm"]["cluster_name"]
    tenant_uid_prefix, _ = alert_uid_prefixes(cluster_label)
    rule_blocks = re.split(r'^\s*-\s*uid:\s*', alerts_source, flags=re.M)[1:]
    rule_suffixes, shared_suffixes = [], []
    tls_suffixes, backup_suffixes, restore_suffixes, retention_suffixes = [], [], [], []
    app_sql_suffixes = []
    for block in rule_blocks:
        m = re.match(
            r'"(?P<scope>isa-(?:\{\{\s*cluster_label\s*\}\}|shared)|'
            r'\{\{\s*f15_uid_prefix\s*\}\})-(?P<suffix>[a-z0-9-]+)"',
            block,
        )
        if not m:
            continue
        # Marker musi pochodzic z TEGO wpisu, a nie z nastepnego — tniemy blok
        # na pierwszym `- uid:`, wiec `body` konczy sie przed kolejna regula.
        body = block
        scope = m.group("scope")
        suffix = m.group("suffix")
        if scope == "isa-shared":
            shared_suffixes.append(suffix)
        elif re.search(r'^\s+requires_tls:\s*true', body, re.M):
            tls_suffixes.append(suffix)
        elif re.search(r'^\s+requires_restore_drill:\s*true', body, re.M):
            restore_suffixes.append(suffix)
        elif re.search(r'^\s+requires_app_sql_probe:\s*true', body, re.M):
            app_sql_suffixes.append(suffix)
        elif re.search(r'^\s+requires_backup:\s*true', body, re.M):
            backup_suffixes.append(suffix)
        elif re.search(r'^\s+requires_s3_retention:\s*true', body, re.M):
            retention_suffixes.append(suffix)
        else:
            rule_suffixes.append(suffix)
    if not rule_suffixes:
        raise SystemExit(
            "FAIL: nie odczytano zadnej reguly z "
            + ", ".join(ALERT_SOURCE_PATHS)
        )
    # Reguly `isa-shared-*` opisuja wspolna pare ProxySQL i naleza do warstwy
    # wspolnej (`make platform-alerts`). Do 2026-08-21 wdrazal je klaster
    # z `proxysql.role: owner`, a ta sonda domyslnie zakladala ownera. Po
    # wyniesieniu warstwy takie zalozenie kazaloby jej wymagac tych regul od
    # KAZDEGO najemcy — czyli swiecic na czerwono na poprawnej konfiguracji.
    expected = {f"{tenant_uid_prefix}-{suffix}" for suffix in rule_suffixes}
    if (cluster_config.get("tls") or {}).get("mode", "disabled") == "full":
        # Bez TLS metryka wygasania ma wartosc 0 i regula nie ma sensu.
        expected |= {f"{tenant_uid_prefix}-{suffix}" for suffix in tls_suffixes}
    backup_config = cluster_config.get("backup") or {}
    if bool(backup_config.get("enabled", True)):
        # Symetrycznie do TLS: bez backupu te reguly nie maja czego mierzyc i
        # paliłyby sie wiecznie, wiec f15 ich nie tworzy.
        expected |= {f"{tenant_uid_prefix}-{suffix}" for suffix in backup_suffixes}
        if backup_config.get("destination") == "s3":
            expected |= {f"{tenant_uid_prefix}-{suffix}" for suffix in retention_suffixes}
    if restore_drill_enabled(cluster_config):
        # Wiek drillu ma sens tylko tam, gdzie drille sa planowane; produkcja
        # (`restore_test_schedule: disabled`) ich nie ma, a regula pali by sie
        # wiecznie.
        expected |= {f"{tenant_uid_prefix}-{suffix}" for suffix in restore_suffixes}
    if cluster_config["monitoring"].get("app_sql_probe") is not None:
        expected |= {f"{tenant_uid_prefix}-{suffix}" for suffix in app_sql_suffixes}
    return expected, {f"isa-shared-{suffix}" for suffix in shared_suffixes}


def pmm_runtime_failure(version, expected_version, environment):
    """Komunikat bledu, gdy PMM lamie kontrakt wersji; inaczej None.

    Wersja MUSI byc rowna wersji z lockfile w kazdym srodowisku. Wymog
    dystrybucji Docker dotyczy tylko PMM zbudowanego przez to repo
    (laboratorium/staging); produkcyjny PMM jest zewnetrzny i jego
    dystrybucja (AMI, OVF, Docker...) nalezy do operatora.
    """
    actual_version = version.get("version")
    if actual_version != expected_version:
        return (
            f"PMM runtime version {actual_version!r} differs from the lock "
            f"{expected_version}: {version}"
        )
    if (
        environment != "production"
        and version.get("distribution_method") != "DISTRIBUTION_METHOD_DOCKER"
    ):
        return f"PMM runtime differs from Docker lock {expected_version}: {version}"
    return None


def lifecycle_metric_failures(cluster_config, state_value, now, probe_started):
    """Werdykt nad metrykami cyklu zycia: bramki, swiezosc drillu, backup, TLS.

    `state_value(nazwa)` zwraca `(serie, wartosc)` odczytane z PMM. Swiezosc
    drillu jest wymagana WYLACZNIE przy `restore_drill_enabled`; swiezosc
    backupu i metryka wygasania certyfikatu zostaja wymagane niezaleznie od
    harmonogramu drillu.
    """
    expected_config, restore_enabled, expected_backup = lifecycle_expectations(
        cluster_config
    )
    tls_mode = (cluster_config.get("tls") or {}).get("mode", "disabled")
    failures = []

    # Config gauges (enabled flags) — exact value match.
    for metric_name, expected_value in expected_config.items():
        results, value = state_value(metric_name)
        check(
            len(results) == 1
            and results[0]["metric"].get("node_name") == FIRST_GALERA_NODE
            and value == expected_value
            and float(results[0]["value"][0]) >= probe_started,
            f"invalid lifecycle config metric {metric_name}: {results}",
            failures,
        )

    # ISC-49 freshness restore — najswiezszy wynik z DOWOLNEGO zrodla.
    if restore_enabled:
        results, value = state_value(RESTORE_DRILL_STATE)
        fresh = value and value > 0 and (now - value) <= RESTORE_DRILL_MAX_AGE_HOURS * 3600
        check(
            len(results) == 1
            and fresh
            and float(results[0]["value"][0]) >= probe_started,
            f"stale or zero restore freshness metric {RESTORE_DRILL_STATE} "
            f"(value={value}, max_age_hours={RESTORE_DRILL_MAX_AGE_HOURS}): {results}",
            failures,
        )

    # Backup runner metrics — one fresh series from whichever node was elected
    # donor, with the logical-cluster and backend labels used by the alert rules.
    for metric_name in expected_backup:
        results, value = state_value(metric_name)
        check(
            backup_metric_valid(metric_name, results, value, now, probe_started),
            f"invalid Galera backup metric {metric_name}: {results}",
            failures,
        )

    # galera[0] publishes one aggregate, never a service on the shared proxies.
    results, value = state_value("isa_tls_cert_expiry_unixtime")
    current = (
        len(results) == 1
        and results[0]["metric"].get("node_name") == FIRST_GALERA_NODE
        and float(results[0]["value"][0]) >= probe_started
    )
    if tls_mode != "full":
        check(
            current and value == 0 and not results[0]["metric"].get("tls_scope"),
            f"unexpected TLS expiry in disabled mode: {results}",
            failures,
        )
    else:
        check(
            current
            and results[0]["metric"].get("tls_scope") == "galera-proxysql"
            and value is not None and math.isfinite(value)
            and value - now >= 30 * 86400,
            f"TLS cert expiry missing, incomplete or less than 30 days away: {results}",
            failures,
        )
    return failures


def main():
    app_probe = CLUSTER_CONFIG["monitoring"].get("app_sql_probe")
    if ENVIRONMENT == "production" and (not MONITORING_ENABLED or not app_probe):
        print(
            "FAIL: production requires enabled monitoring and monitoring.app_sql_probe",
            file=sys.stderr,
        )
        return 1
    # Klaster moze nie byc rejestrowany w PMM: bywa deweloperski albo obserwowany
    # innym systemem. Bez tego sonda oblewala go za brak rejestracji, ktorej nikt
    # nie obiecal, i klaster nigdy nie przechodzil bramki po budowie.
    if not MONITORING_ENABLED:
        print(
            "SKIP: monitoring wylaczony w cluster.yml (monitoring.enabled=false) — "
            "klaster nie jest rejestrowany w PMM"
        )
        return 0
    if not PMM_PASSWORD:
        print("PMM_ADMIN_PASSWORD is required", file=sys.stderr)
        return 2
    probe_started = time.time()

    version = get_json("/v1/version")
    nodes = get_json("/v1/inventory/nodes")
    services = get_json("/v1/inventory/services")
    agents = get_json("/v1/inventory/agents")
    alert_rules = get_json("/graph/api/v1/provisioning/alert-rules")
    alert_contact_points = get_json(
        "/graph/api/v1/provisioning/contact-points"
    )
    alert_policy = get_json("/graph/api/v1/provisioning/policies")
    failures = []
    runtime_failure = pmm_runtime_failure(version, EXPECTED_PMM_VERSION, ENVIRONMENT)
    check(runtime_failure is None, runtime_failure, failures)
    # ISC-47: managed alert rules plus SMTP delivery route.
    # UID-y sa namespace'owane etykieta klastra (f15_alerts.yml), inaczej drugi klaster
    # nadpisalby reguly pierwszego we wspolnym PMM.
    _cl = CLUSTER_CONFIG["monitoring"]["pmm"]["cluster_name"]
    # Zbior oczekiwanych regul wyprowadzamy z JEDYNEGO zrodla — playbooks/f15_alerts.yml —
    # zamiast go tu przepisywac. Wczesniej byla tu lista 6 UID-ow; prace nad backupem
    # dolozyly `backup-metrics-frozen` i `restore-drill-stale`, sonda nie nadgonila
    # i zaczela oblewac poprawnie zaprowizjonowany klaster. Parsowanie zrodla sprawia,
    # ze kazda kolejna regula jest uwzgledniona automatycznie.
    #
    # ZALOZENIE: liczymy wylacznie reguly SCOPE'OWANE klastrem, czyli takie, ktorych
    # uid zawiera `{{ cluster_label }}` albo `{{ f15_uid_prefix }}`. Regula floty
    # (uid bez tych zmiennych) zostanie tu celowo pominieta — tak samo jak legacy
    # UID-y z listy sprzatajacej f15.
    expected_alert_rules, shared_rule_uids = expected_alert_rule_uids(
        CLUSTER_CONFIG, read_alerts_source()
    )
    tenant_uid_prefix, _ = alert_uid_prefixes(_cl)
    managed_alert_rules = [
        rule
        for rule in alert_rules
        if rule.get("labels", {}).get("managed_by") == "ansible"
        and rule.get("labels", {}).get("cluster") == CLUSTER
    ]
    managed_uids = {rule.get("uid") for rule in managed_alert_rules}
    check(
        managed_uids == expected_alert_rules,
        f"ISC-47 managed alert rules differ: got {sorted(managed_uids)}, "
        f"expected {sorted(expected_alert_rules)}",
        failures,
    )
    # Falsyfikowalny straznik odwrotnego kierunku: gdyby najemca nazwal sie
    # `shared` albo ktos przywrocil galaz ownera, jego reguly wchlonelyby
    # przestrzen warstwy wspolnej — i teardown tego najemcy zabralby alerty
    # calej flocie. Ta sama klasa bledu, ktora repo naprawialo przy koncie MinIO.
    leaked = managed_uids & shared_rule_uids
    check(
        not leaked,
        f"najemca {CLUSTER} zarzadza regulami warstwy wspolnej {sorted(leaked)} — "
        f"naleza do `make platform-alerts`",
        failures,
    )

    # Sonda sprawdzala DOTAD tylko, czy reguly ISTNIEJA — nie czy sa spelnione.
    # Przez te luke przeszedl falszywie dodatni `no-writer` na klastrze-konsumencie:
    # regula filtrowala metryki ProxySQL po etykiecie `cluster`, a te nosi wylacznie
    # owner wspolnej pary, wiec zapytanie nie trafialo w nic i `or vector(0)` palilo
    # alert na stale przy w pelni sprawnym writerze. Po udanym buildzie ZADNA
    # zarzadzana regula nie ma prawa sie palic — inaczej albo klaster jest chory,
    # albo regula jest zla. Oba przypadki musza oblewac.
    rule_states = get_json("/graph/api/prometheus/grafana/api/v1/rules")
    state_groups = (rule_states or {}).get("data", {}).get("groups", [])
    evaluated = [
        rule
        for group in state_groups
        for rule in group.get("rules", [])
        if rule.get("labels", {}).get("managed_by") == "ansible"
        and rule.get("labels", {}).get("cluster") == CLUSTER
    ]
    # FAIL-CLOSED: pusta odpowiedz (zly endpoint, 404, HTML zamiast JSON) dalaby
    # `firing == []` i cichy PASS przy ZEROWYM pokryciu. Reguly musza sie znalezc.
    check(
        len(evaluated) == len(expected_alert_rules),
        f"ISC-47 stan regul nieodczytany: API zwrocilo {len(evaluated)} "
        f"zarzadzanych regul dla {CLUSTER}, oczekiwano {len(expected_alert_rules)}",
        failures,
    )
    firing = sorted(
        rule.get("name", rule.get("uid", "?"))
        for rule in evaluated
        if rule.get("state") == "firing"
    )
    check(
        not firing,
        f"ISC-47 zarzadzane reguly alertowe sie pala: {firing}",
        failures,
    )
    # Regula o nieudanym backupie powstaje tylko na klastrze z backupem — na
    # klastrze bez kopii jej brak jest poprawny, a nie luka w alertowaniu.
    if BACKUP_ENABLED:
        backup_failure_rule = next(
            (
                rule
                for rule in managed_alert_rules
                if rule.get("uid") == f"{tenant_uid_prefix}-backup-failed"
            ),
            {},
        )
        check(
            backup_failure_rule.get("for") == "0s",
            "Backup failure alert must evaluate immediately (for=0s)",
            failures,
        )
    # Reguly zwracaja 0 przy zdrowym klastrze (nie pusty wektor), wiec NoData oznacza
    # realna utrate zbierania metryk. Reguly KRYTYCZNE musza wtedy alarmowac (fail-closed).
    # Jedyny wyjatek to warning-level "not Synced": jego fallback (`or vector(4)`) celowo
    # zwraca wartosc zdrowa, bo utrata metryk jest juz pokryta przez dwie reguly krytyczne
    # i trzeci alarm o tej samej przyczynie bylby szumem.
    critical_rules = [
        rule
        for rule in managed_alert_rules
        if rule.get("labels", {}).get("severity") == "critical"
    ]
    bad_nodata = sorted(
        rule.get("uid")
        for rule in critical_rules
        if rule.get("noDataState") != "Alerting"
    )
    check(
        critical_rules and not bad_nodata,
        "ISC-47 critical alert rules must fail closed on NoData "
        f"(noDataState=Alerting); naruszaja: {bad_nodata}",
        failures,
    )
    expected_alert_email = CLUSTER_CONFIG["monitoring"]["alerts"]["email"]
    # UID i nazwa contact pointu sa namespace'owane etykieta klastra (tak samo jak
    # w f15_alerts.yml), zeby drugi klaster nie nadpisal punktu pierwszego.
    cluster_label = CLUSTER_CONFIG["monitoring"]["pmm"]["cluster_name"]
    expected_contact_uid = f"email-isa-{cluster_label}"
    expected_contact_name = f"ISA Email Alerts ({cluster_label})"
    email_contact = next(
        (
            point
            for point in alert_contact_points
            if point.get("uid") == expected_contact_uid
        ),
        None,
    )
    check(
        email_contact is not None
        and email_contact.get("type") == "email"
        and email_contact.get("settings", {}).get("addresses")
        == expected_alert_email,
        f"ISC-47 email contact point '{expected_contact_uid}' missing or wrong address",
        failures,
    )
    check(
        any(
            route.get("receiver") == expected_contact_name
            and ["managed_by", "=", "ansible"]
            in route.get("object_matchers", [])
            and ["cluster", "=", cluster_label]
            in route.get("object_matchers", [])
            for route in alert_policy.get("routes", [])
        ),
        "ISC-47 notification policy does not route managed alerts to email",
        failures,
    )

    managed_nodes = [
        node
        for node in nodes.get("generic", [])
        if node.get("custom_labels", {}).get("cluster") == CLUSTER
    ]
    managed_node_names = [node["node_name"] for node in managed_nodes]
    check(
        sorted(managed_node_names) == sorted(EXPECTED_NODES),
        f"managed node set differs: {sorted(managed_node_names)}",
        failures,
    )
    generic_nodes = {node["node_name"]: node for node in managed_nodes}
    remote_names = {node["node_name"] for node in nodes.get("remote", [])}
    legacy_names = {f"gnode{index}" for index in range(1, 4)} | {
        f"pnode{index}" for index in range(1, 3)
    }

    for name, address in EXPECTED_NODES.items():
        node = generic_nodes.get(name)
        check(node is not None, f"missing generic node: {name}", failures)
        if node:
            check(node.get("address") == address, f"wrong address for {name}", failures)
        check(name not in remote_names, f"obsolete remote node remains: {name}", failures)
    check(
        remote_names.isdisjoint(legacy_names),
        f"obsolete unnamespaced remote nodes remain: {sorted(remote_names & legacy_names)}",
        failures,
    )

    managed_external_services = [
        service
        for service in services.get("external", [])
        if service.get("cluster") == CLUSTER and service.get("group") == "node-exporter"
    ]
    check(
        sorted(service["service_name"] for service in managed_external_services)
        == sorted(EXPECTED_NODE_EXPORTERS),
        "managed node-exporter service set differs",
        failures,
    )
    external_services = {
        service["service_name"]: service for service in managed_external_services
    }
    external_agents = {}
    for agent in agents.get("external_exporter", []):
        external_agents.setdefault(agent.get("service_id"), []).append(agent)

    for node_name in sorted(AGENTLESS_NODES):
        service_name = f"{node_name}-node-exporter"
        service = external_services.get(service_name)
        check(
            service is not None,
            f"missing native node-exporter service: {service_name}",
            failures,
        )
        if not service:
            continue
        node = generic_nodes.get(node_name)
        if node:
            check(
                service.get("node_id") == node.get("node_id"),
                f"{service_name} attached to wrong node",
                failures,
            )
        matches = external_agents.get(service.get("service_id"), [])
        check(
            len(matches) == 1,
            f"expected one external-exporter agent for {service_name}, got {len(matches)}",
            failures,
        )
        if len(matches) == 1:
            check(
                matches[0].get("status") == "AGENT_STATUS_RUNNING",
                f"external-exporter not running: {service_name}",
                failures,
            )
            agent = matches[0]
            if node:
                check(
                    agent.get("runs_on_node_id") == node.get("node_id"),
                    f"external-exporter runs on wrong node: {service_name}",
                    failures,
                )
            check(
                agent.get("scheme") == "http"
                and agent.get("metrics_path") == "/metrics"
                and agent.get("listen_port") == 9100,
                f"external-exporter target differs: {service_name}",
                failures,
            )

    # Tryb agentowy: node_exporter to agent uruchomiony przez lokalnego pmm-agenta.
    # Pominiecie tych hostow daloby falszywy PASS przy martwym eksporterze, wiec
    # sprawdzamy ten sam fakt w ksztalcie, w ktorym on tu wystepuje.
    local_agent_by_node = {
        agent.get("runs_on_node_id"): agent for agent in agents.get("pmm_agent", [])
    }
    for node_name in sorted(AGENT_NODES):
        node = generic_nodes.get(node_name)
        if not node:
            continue
        local = local_agent_by_node.get(node.get("node_id"))
        check(
            local is not None,
            f"missing local pmm-agent on node: {node_name}",
            failures,
        )
        if not local:
            continue
        matches = [
            agent
            for agent in agents.get("node_exporter", [])
            if agent.get("pmm_agent_id") == local.get("agent_id")
        ]
        check(
            len(matches) == 1,
            f"expected one node_exporter agent under local pmm-agent for "
            f"{node_name}, got {len(matches)}",
            failures,
        )
        if len(matches) == 1:
            check(
                matches[0].get("status") == "AGENT_STATUS_RUNNING",
                f"node_exporter agent not running: {node_name}",
                failures,
            )

    # ISC-46: ProxySQL metrics — external services (group=proxysql) + agents (port 6070).
    # Tryb per host: wezel z lokalnym agentem ma usluge NATYWNA typu `proxysql`,
    # agentless — usluge `external` (grupa proxysql, restapi na 6070).
    managed_proxysql_services = [
        service
        for service in services.get("external", [])
        if service.get("cluster") == CLUSTER and service.get("group") == "proxysql"
    ] + [
        service
        for service in services.get("proxysql", [])
        if service.get("cluster") == CLUSTER
    ]
    check(
        sorted(service["service_name"] for service in managed_proxysql_services)
        == sorted(EXPECTED_PROXYSQL),
        "managed proxysql service set differs",
        failures,
    )
    proxysql_services = {
        service["service_name"]: service for service in managed_proxysql_services
    }
    for node_name in EXPECTED_PROXYSQL:
        service = proxysql_services.get(node_name)
        check(
            service is not None,
            f"missing proxysql metrics service: {node_name}",
            failures,
        )
        if not service:
            continue
        node = generic_nodes.get(node_name[: -len("-proxysql")])
        if node:
            check(
                service.get("node_id") == node.get("node_id"),
                f"{node_name} attached to wrong node",
                failures,
            )
        # Ksztalt zalezy od trybu hosta: agentless ma agenta `external_exporter`
        # odpytujacego restapi ProxySQL na 6070, host z lokalnym agentem —
        # natywnego `proxysql_exporter` pod tym agentem. Sprawdzamy ten, ktory
        # dla danego hosta jest poprawny, zeby martwy eksporter nadal oblewal.
        host_node = node_name[: -len("-proxysql")]
        if host_node in AGENT_NODES:
            agent_matches = [
                agent
                for agent in agents.get("proxysql_exporter", [])
                if agent.get("service_id") == service.get("service_id")
            ]
            kind = "native proxysql_exporter"
        else:
            agent_matches = [
                agent
                for agent in external_agents.get(service.get("service_id"), [])
                if agent.get("listen_port") == 6070
            ]
            kind = "external-exporter agent (port 6070)"
        check(
            len(agent_matches) == 1,
            f"expected one {kind} for {node_name}, got {len(agent_matches)}",
            failures,
        )
        if len(agent_matches) == 1:
            check(
                agent_matches[0].get("status") == "AGENT_STATUS_RUNNING",
                f"proxysql exporter not running: {node_name}",
                failures,
            )
            if host_node in AGENT_NODES:
                # Bez push metryki cicho nie doplywaja: PMM wybralby tryb pull,
                # a minimalna polityka firewalld nie przepuszcza portow 42000+.
                # API PRZYJMUJE `push_metrics`, a ZWRACA `push_metrics_enabled` —
                # pytanie o nazwe zapisu zawsze dawalo brak pola i falszywy FAIL.
                check(
                    bool(agent_matches[0].get("push_metrics_enabled")),
                    f"proxysql exporter not in push mode: {node_name}",
                    failures,
                )
            else:
                check(
                    agent_matches[0].get("scheme") == "http"
                    and agent_matches[0].get("metrics_path") == "/metrics",
                    f"proxysql external-exporter target differs: {node_name}",
                    failures,
                )

    managed_mysql_services = [
        service
        for service in services.get("mysql", [])
        if service.get("cluster") == CLUSTER
    ]
    check(
        sorted(service["service_name"] for service in managed_mysql_services)
        == sorted(EXPECTED_MYSQL),
        "managed MySQL service set differs",
        failures,
    )
    mysql_services = {
        service["service_name"]: service for service in managed_mysql_services
    }
    mysql_agents = {}
    for agent in agents.get("mysqld_exporter", []):
        mysql_agents.setdefault(agent.get("service_id"), []).append(agent)
    qan_agents = {}
    for agent in agents.get(QAN_AGENT_TYPE, []):
        qan_agents.setdefault(agent.get("service_id"), []).append(agent)

    for service_name, node_name in EXPECTED_MYSQL.items():
        service = mysql_services.get(service_name)
        check(service is not None, f"missing MySQL service: {service_name}", failures)
        if not service:
            continue
        node = generic_nodes.get(node_name)
        if node:
            check(
                service.get("node_id") == node.get("node_id"),
                f"{service_name} attached to wrong node",
                failures,
            )
        # Lokalny agent laczy sie z baza przez petle zwrotna wezla, na ktorym stoi;
        # adres wezla widzialby tylko exporter zdalny. Oczekiwanie jednego adresu
        # dla obu trybow oblewalo poprawna instalacje pmm-client.
        expected_address = (
            "127.0.0.1" if node_name in AGENT_NODES else EXPECTED_NODES[node_name]
        )
        check(
            service.get("address") == expected_address
            and service.get("port") == 3306,
            f"{service_name} targets wrong address or port "
            f"(oczekiwano {expected_address}:3306, jest "
            f"{service.get('address')}:{service.get('port')})",
            failures,
        )

        exporters = mysql_agents.get(service.get("service_id"), [])
        check(
            len(exporters) == 1,
            f"expected one mysqld_exporter for {service_name}, got {len(exporters)}",
            failures,
        )
        if len(exporters) == 1:
            exporter = exporters[0]
            check(
                exporter.get("status") == "AGENT_STATUS_RUNNING",
                f"mysqld_exporter not running: {service_name}",
                failures,
            )
            check(
                exporter.get("username") == "pmm_monitor",
                f"wrong mysqld_exporter user: {service_name}",
                failures,
            )
            check(
                exporter.get("custom_labels", {}).get("credentials_revision")
                == EXPECTED_CREDENTIALS_REVISION,
                f"wrong mysqld_exporter credential revision: {service_name}",
                failures,
            )

        qan_matches = qan_agents.get(service.get("service_id"), [])
        check(
            len(qan_matches) == 1,
            f"expected one QAN perfschema agent for {service_name}, got {len(qan_matches)}",
            failures,
        )
        if len(qan_matches) == 1:
            qan = qan_matches[0]
            allowed_qan_statuses = {
                "AGENT_STATUS_RUNNING",
                "AGENT_STATUS_WAITING",
            }
            check(
                qan.get("status") in allowed_qan_statuses,
                f"QAN agent has invalid status for {service_name}: {qan.get('status')}",
                failures,
            )
            check(
                qan.get("username") == "pmm_monitor",
                f"wrong QAN user: {service_name}",
                failures,
            )
            check(
                qan.get("custom_labels", {}).get("credentials_revision")
                == EXPECTED_CREDENTIALS_REVISION,
                f"wrong QAN credential revision: {service_name}",
                failures,
            )

    # Nazwy wezlow biora sie z inventory, NIE z zaszytego wzorca. Wczesniej bylo tu
    # sztywne "gnode[1-3]" — klaster z wezlami gnode4-6 przechodzil poprawnie caly
    # deploy, a sonda i tak raportowala brak metryk, bo regex do nich nie pasowal.
    # RE2 (PromQL) odrzuca "\-" jako nieznana sekwencje ucieczki, a re.escape() w
    # starszych Pythonach wlasnie tak escapuje myslnik. Escapujemy tylko kropke,
    # jedyny metaznak wystepujacy w nazwach wezlow/serwisow.
    def _alt(names):
        return "|".join(name.replace(".", r"\.") for name in sorted(names))

    node_alt = _alt(EXPECTED_NODES)
    mysql_alt = _alt(EXPECTED_MYSQL)
    galera_service = sorted(EXPECTED_MYSQL)[0]
    # Agregacja po node_name, NIE filtr po rozdzielczosci: lokalny agent publikuje
    # kazda metryke w hr/mr/lr, eksporter zewnetrzny tylko w jednej, a ktora — zalezy
    # od metryki (node_load1 trafia gdzie indziej niz build_info). Kazdy filtr `job`
    # gubil wiec jeden z trybow; `max by` daje dokladnie jedna serie na wezel w obu.
    node_query = quote(
        f'max by (node_name) (node_load1{{node_name=~"{node_alt}"}})'
    )
    node_build_query = quote(
        f'max by (node_name, version) '
        f'(node_exporter_build_info{{node_name=~"{node_alt}"}})'
    )
    mysql_query = quote(f'mysql_up{{service_name=~"{mysql_alt}",job=~".*_hr"}}')
    galera_query = quote(
        f'mysql_global_status_wsrep_cluster_size{{service_name="{galera_service}"}}'
    )
    state_queries = state_metric_queries(CLUSTER_CONFIG)
    # Nazwa metryki zalezy od zrodla: eksporter zewnetrzny odpytuje restapi ProxySQL
    # i emituje `proxysql_servers_table_version_total` z etykieta `external_group`,
    # natywny proxysql_exporter Percony — `proxysql_up` bez tej etykiety.
    if PROXYSQL_HOSTS and all(host in AGENT_HOSTS for host in PROXYSQL_HOSTS):
        proxysql_query = quote(
            f'max by (service_name, node_name) '
            f'(proxysql_up{{cluster="{CLUSTER}"}})'
        )
    else:
        proxysql_query = quote(
            f'proxysql_servers_table_version_total{{cluster="{CLUSTER}",external_group="proxysql"}}'
        )
    metric_queries = {
        "nodes": (node_query, len(EXPECTED_NODES)),
        "node_build": (node_build_query, len(EXPECTED_NODES)),
        "mysql": (mysql_query, len(EXPECTED_MYSQL)),
        "galera": (galera_query, 1),
        "proxysql": (proxysql_query, len(EXPECTED_PROXYSQL)),
    }
    metric_queries.update(
        {f"state:{name}": (query, 1) for name, query in state_queries.items()}
    )
    metric_results = wait_for_fresh_metrics(metric_queries, probe_started)

    node_results = metric_results.get("nodes", [])
    measured_nodes = [result["metric"].get("node_name") for result in node_results]
    check(
        sorted(measured_nodes) == sorted(EXPECTED_NODES),
        f"native node metric set differs: {sorted(measured_nodes)}",
        failures,
    )
    check(
        len(node_results) == len(EXPECTED_NODES)
        and all(float(result["value"][0]) >= probe_started for result in node_results),
        "no complete post-probe node scrape within 90 seconds",
        failures,
    )
    node_build_results = metric_results.get("node_build", [])
    measured_node_versions = {
        result["metric"].get("node_name"): result["metric"].get("version")
        for result in node_build_results
    }
    # Wersje niosa DWA rozne kontrakty. Agentless pobiera tarball wskazany w
    # lockfile, wiec musi zgadzac sie co do znaku. Host z pmm-clientem dostaje
    # eksporter z paczki — jego wersja wynika z PRZYPIETEJ wersji pmm-client i
    # jest sprawdzana osobno; tutaj wymagamy, by w ogole sie raportowala, bo
    # brak wpisu oznacza martwy eksporter, a nie inny model wersjonowania.
    expected_node_versions = {
        name: EXPECTED_NODE_EXPORTER_VERSION for name in AGENTLESS_NODES
    }
    check(
        {k: v for k, v in measured_node_versions.items() if k in AGENTLESS_NODES}
        == expected_node_versions,
        f"node_exporter version set differs (agentless): "
        f"{ {k: v for k, v in measured_node_versions.items() if k in AGENTLESS_NODES} }",
        failures,
    )
    missing_agent_versions = sorted(
        name for name in AGENT_NODES if not measured_node_versions.get(name)
    )
    check(
        not missing_agent_versions,
        f"node_exporter build info missing on agent hosts: {missing_agent_versions}",
        failures,
    )
    check(
        len(node_build_results) == len(EXPECTED_NODES)
        and all(
            float(result["value"][0]) >= probe_started
            for result in node_build_results
        ),
        "no complete post-probe node_exporter build scrape within 90 seconds",
        failures,
    )
    def state_value(metric_name):
        results = metric_results.get(f"state:{metric_name}", [])
        return results, (
            float(results[0]["value"][1]) if len(results) == 1 else None
        )

    # Config gauges, swiezosc drillu (tylko gdy wymagana), metryki runnera backupu
    # i wygasanie certyfikatu — werdykt w `lifecycle_metric_failures`.
    failures.extend(
        lifecycle_metric_failures(
            CLUSTER_CONFIG, state_value, time.time(), probe_started
        )
    )




    mysql_results = metric_results.get("mysql", [])
    measured_mysql_names = [
        result["metric"].get("service_name") for result in mysql_results
    ]
    measured_mysql = {
        result["metric"].get("service_name"): result["value"][1]
        for result in mysql_results
    }
    check(
        sorted(measured_mysql_names) == sorted(EXPECTED_MYSQL),
        f"native MySQL metric set differs: {sorted(measured_mysql_names)}",
        failures,
    )
    check(
        len(mysql_results) == len(EXPECTED_MYSQL)
        and all(float(result["value"][0]) >= probe_started for result in mysql_results),
        "no complete post-probe MySQL scrape within 90 seconds",
        failures,
    )
    # Nazwa uslugi pierwszego wezla zalezy od trybu (-mysql vs -mysql-agent), wiec
    # bierzemy ja z EXPECTED_MYSQL zamiast doklejac staly sufiks.
    first_mysql_service = next(
        name for name, node in EXPECTED_MYSQL.items() if node == FIRST_GALERA_NODE
    )
    check(
        measured_mysql.get(first_mysql_service) == "1",
        f"{first_mysql_service} is not reachable by PMM",
        failures,
    )

    galera_results = metric_results.get("galera", [])
    try:
        galera_cluster_size = float(galera_results[0]["value"][1])
    except (IndexError, KeyError, TypeError, ValueError):
        galera_cluster_size = 0
    check(
        len(galera_results) == 1 and galera_cluster_size > 0,
        f"{FIRST_GALERA_NODE} Galera cluster-size metric is missing or invalid",
        failures,
    )
    check(
        len(galera_results) == 1
        and all(float(result["value"][0]) >= probe_started for result in galera_results),
        "no post-probe Galera scrape within 90 seconds",
        failures,
    )

    # ISC-46: ProxySQL metrics scraped by PMM (real proxysql_* series).
    proxysql_results = metric_results.get("proxysql", [])
    measured_proxysql_nodes = [
        result["metric"].get("node_name") for result in proxysql_results
    ]
    check(
        len(proxysql_results) == len(EXPECTED_PROXYSQL)
        and sorted(measured_proxysql_nodes) == sorted(
            name[: -len("-proxysql")] for name in EXPECTED_PROXYSQL
        ),
        f"proxysql metric set differs: {measured_proxysql_nodes}",
        failures,
    )
    check(
        len(proxysql_results) == len(EXPECTED_PROXYSQL)
        and all(
            float(result["value"][0]) >= probe_started for result in proxysql_results
        ),
        "no complete post-probe ProxySQL scrape within 90 seconds",
        failures,
    )



    if ENVIRONMENT == "production":
        app_sql_failure = app_sql_probe_failure(CLUSTER, app_probe["host"], probe_started)
        check(app_sql_failure is None, app_sql_failure, failures)

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1

    print(
        f"PASS: PMM {EXPECTED_PMM_VERSION}, {len(EXPECTED_NODES)} namespaced nodes, "
        f"{len(EXPECTED_NODE_EXPORTERS)} node exporters {EXPECTED_NODE_EXPORTER_VERSION}, "
        f"{len(EXPECTED_MYSQL)} MySQL services, "
        f"{len(EXPECTED_PROXYSQL)} ProxySQL metric exporters, QAN, live "
        "Galera/freshness/lifecycle metrics + ISC-47 rules and email route verified"
    )


if __name__ == "__main__":
    sys.exit(main())
