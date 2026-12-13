"""Production readiness must see a paired, fresh SQL result from PMM."""

import importlib.util
import io
import itertools
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

REPO = Path(__file__).resolve().parents[2]
PROBE = REPO / "tests" / "lab" / "probe-pmm-native.py"
EXAMPLE = REPO / "clusters" / "example-cluster"
CLUSTER = "prod_metrics"
HOST = "app-source"
NOW = 1_800_000_000.0
GATE_STARTED = NOW - 10
SCRAPE = NOW - 2
ATTEMPT = NOW - 5
SUCCESS = "isa_app_sql_probe_success"
LAST_ATTEMPT = "isa_app_sql_probe_last_attempt_unixtime"


def sample(name, value, timestamp=SCRAPE, **labels):
    return {
        "metric": {
            "__name__": name,
            "cluster": CLUSTER,
            "service_name": f"{CLUSTER}-app-sql-probe",
            "probe_cluster": CLUSTER,
            "probe_host": HOST,
            "instance": "exporter",
            **labels,
        },
        "values": [[timestamp, str(value)]],
    }


def matrix(*samples):
    return {"status": "success", "data": {"resultType": "matrix", "result": list(samples)}}


class ProductionProbePrerequisiteTests(unittest.TestCase):
    def test_build_and_verify_refuse_missing_declaration_before_running_other_steps(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = Path(workdir)
            cluster = root / "clusters" / "prod"
            cluster.mkdir(parents=True)
            (cluster / "cluster.yml").write_text(
                "cluster: {environment: production}\nmonitoring: {}\n", encoding="utf-8"
            )
            env = {**os.environ, "PMM_ADMIN_PASSWORD": "unused"}
            env.pop("MAKEFLAGS", None)
            env.pop("MFLAGS", None)
            for target in ("cluster-build", "cluster-production-verify"):
                with self.subTest(target=target):
                    result = subprocess.run(
                        ["make", "-f", str(REPO / "Makefile"), target, "CLUSTER=prod",
                         "CONFIRM=yes", "app_sql_probe_declared=true"],
                        cwd=root, env=env, capture_output=True, text=True, timeout=5,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("production wymaga monitoring.app_sql_probe", result.stderr)


class AppSqlEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("probe_pmm_app_under_test", PROBE)
        cls.probe = importlib.util.module_from_spec(spec)
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as workdir:
            config_path = Path(workdir) / "cluster.yml"
            config = yaml.safe_load((EXAMPLE / "cluster.yml").read_text(encoding="utf-8"))
            config["cluster"]["environment"] = "production"
            config["monitoring"]["pmm"]["cluster_name"] = CLUSTER
            config["monitoring"]["app_sql_probe"] = {"host": HOST, "metrics_port": 19198}
            config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
            try:
                os.chdir(REPO)
                with (
                    patch.object(sys, "path", [str(PROBE.parent), *sys.path]),
                    patch.dict(os.environ, {
                        "CLUSTER_CONFIG": str(config_path),
                        "CLUSTER_INVENTORY": str(EXAMPLE / "inventory.yml"),
                        "PMM_ADMIN_PASSWORD": "unused",
                    }),
                ):
                    spec.loader.exec_module(cls.probe)
            finally:
                os.chdir(cwd)

    def verify(self, response):
        with (
            patch.object(self.probe, "pmm_get_json", return_value=response),
            patch.object(self.probe.time, "time", return_value=NOW),
        ):
            return self.probe.app_sql_probe_failure(CLUSTER, HOST, GATE_STARTED, timeout=0)

    def test_accepts_a_successful_recent_attempt_from_one_post_start_scrape(self):
        def pmm_query(*args):
            request = urlsplit(args[4])
            self.assertEqual(request.path, "/prometheus/api/v1/query")
            query, = parse_qs(request.query)["query"]
            self.assertIn(f'service_name="{CLUSTER}-app-sql-probe"', query)
            self.assertIn(SUCCESS, query)
            self.assertIn(LAST_ATTEMPT, query)
            return matrix(sample(LAST_ATTEMPT, ATTEMPT), sample(SUCCESS, 1))

        with (
            patch.object(self.probe, "pmm_get_json", side_effect=pmm_query),
            patch.object(self.probe.time, "time", return_value=NOW),
        ):
            self.assertIsNone(self.probe.app_sql_probe_failure(CLUSTER, HOST, GATE_STARTED, timeout=0))

    def test_refuses_missing_or_ambiguous_evidence(self):
        success = sample(SUCCESS, 1)
        attempt = sample(LAST_ATTEMPT, ATTEMPT)
        for series, reason in (
            ([], "no complete pair"),
            ([success], "no complete pair"),
            ([attempt], "no complete pair"),
            ([success, attempt, sample(SUCCESS, 1, instance="old")], "ambiguous"),
        ):
            with self.subTest(series=series):
                self.assertIn(reason, self.verify(matrix(*series)))

    def test_refuses_success_from_a_different_identity_or_scrape(self):
        success = sample(SUCCESS, 1)
        for attempt, reason in (
            (sample(LAST_ATTEMPT, ATTEMPT, cluster="other"), "unexpected cluster or probe"),
            (sample(LAST_ATTEMPT, ATTEMPT, service_name="other"), "unexpected cluster or probe"),
            (sample(LAST_ATTEMPT, ATTEMPT, probe_cluster="other"), "unexpected cluster or probe"),
            (sample(LAST_ATTEMPT, ATTEMPT, probe_host="other"), "unexpected cluster or probe"),
            (sample(LAST_ATTEMPT, ATTEMPT, instance="other"), "not from the same scrape"),
            (sample(LAST_ATTEMPT, ATTEMPT, timestamp=SCRAPE + 1), "not from the same scrape"),
        ):
            with self.subTest(attempt=attempt):
                self.assertIn(reason, self.verify(matrix(success, attempt)))

    def test_refuses_failing_or_implausible_latest_result(self):
        for status, attempted_at, scraped_at, reason in (
            ("0", ATTEMPT, SCRAPE, "did not succeed"),
            ("NaN", ATTEMPT, SCRAPE, "did not succeed"),
            ("1", 0, SCRAPE, "invalid or future last attempt"),
            ("1", NOW - 181, SCRAPE, "stale"),
            ("1", NOW + 1, SCRAPE, "invalid or future last attempt"),
            ("1", ATTEMPT, NOW + 1, "future PMM scrape time"),
            ("1", GATE_STARTED - 2, GATE_STARTED - 1, "no complete pair"),
        ):
            with self.subTest(status=status, attempted_at=attempted_at, scraped_at=scraped_at):
                success = sample(SUCCESS, status, timestamp=scraped_at)
                # A historically good value never substitutes for the latest result.
                success["values"].insert(0, [scraped_at - 15, "1"])
                attempt = sample(LAST_ATTEMPT, attempted_at, timestamp=scraped_at)
                self.assertIn(reason, self.verify(matrix(success, attempt)))

    def test_waits_for_the_first_complete_scrape(self):
        with (
            patch.object(self.probe, "pmm_get_json", side_effect=[
                matrix(sample(SUCCESS, 1)),
                matrix(sample(SUCCESS, 1), sample(LAST_ATTEMPT, ATTEMPT)),
            ]),
            patch.object(self.probe.time, "sleep"),
            patch.object(self.probe.time, "time", return_value=NOW),
        ):
            self.assertIsNone(self.probe.app_sql_probe_failure(CLUSTER, HOST, GATE_STARTED))

    def test_refuses_partial_or_invalid_pmm_data_even_with_correct_values(self):
        response = matrix(sample(SUCCESS, 1), sample(LAST_ATTEMPT, ATTEMPT))
        self.assertIn("incomplete", self.verify({**response, "isPartial": True}))
        response["data"]["resultType"] = "vector"
        self.assertIn("invalid PMM response", self.verify(response))

    def test_production_probe_reports_missing_sql_even_when_alerts_report_normal(self):
        rules = [
            {"uid": uid, "labels": {"managed_by": "ansible", "cluster": CLUSTER},
             "state": "normal"}
            for uid in self.probe.expected_alert_rule_uids(
                self.probe.CLUSTER_CONFIG, self.probe.read_alerts_source()
            )[0]
        ]

        def pmm_query(*args):
            request = urlsplit(args[4])
            if request.path.endswith("/provisioning/alert-rules"):
                return rules
            if request.path.endswith("/api/v1/rules"):
                return {"data": {"groups": [{"rules": rules}]}}
            if request.path.endswith("/provisioning/contact-points"):
                return []
            if request.path == "/prometheus/api/v1/query":
                query, = parse_qs(request.query)["query"]
                if SUCCESS in query or LAST_ATTEMPT in query:
                    return matrix()
                return {"data": {"result": []}}
            return {}

        with (
            patch.object(self.probe, "pmm_get_json", side_effect=pmm_query),
            patch.object(self.probe.time, "monotonic", side_effect=itertools.count(0, 100)),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(self.probe.main(), 1)
        self.assertIn("application SQL via VIP", output.getvalue())
        self.assertIn("no complete pair scraped", output.getvalue())
