"""Regresje generatora mapy floty: wlasnosc platformy, brak sekretow, stabilne linki.

Diagram jest statycznym odczytem deklaracji; te testy pilnuja, ze nie scala
klastrow po samym VIP-ie i nie wypuszcza wartosci z sekretow do artefaktu.
"""

from hashlib import sha256
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

WORKSPACE = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("infra_diagram", WORKSPACE / "tools" / "infra-diagram.py")
infra_diagram = importlib.util.module_from_spec(_spec)
sys.modules["infra_diagram"] = infra_diagram
_spec.loader.exec_module(infra_diagram)


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


PLATFORM_INVENTORY = """\
all:
  children:
    proxysql:
      hosts:
        p1: { ansible_host: "172.24.10.21" }
        p2: { ansible_host: "172.24.10.22" }
    app:
      hosts:
        app1: { ansible_host: "172.24.10.23", app_platform: "platform-a" }
    infra:
      hosts:
        infra1: { ansible_host: "172.24.10.24" }
"""

PLATFORM_YML = """\
platform:
  name: platform-a
  infra:
    services: ["pmm"]
proxysql:
  frontend_tls:
    ca_reference: "pki/platform-a/ca.pem"
    private_key_reference: "secrets/platform-a-key.pem"
  endpoint:
    type: keepalived_vip
    address: "172.24.10.20"
    port: 6033
"""

TENANT_INVENTORY = """\
all:
  children:
    galera:
      hosts:
        g1: { ansible_host: "172.24.10.31", galera_node_address: "172.24.10.31" }
    proxysql:
      hosts:
        p1: { ansible_host: "172.24.10.21" }
        p2: { ansible_host: "172.24.10.22" }
    app:
      hosts:
        app1: { ansible_host: "172.24.10.23", app_platform: "platform-a" }
    infra:
      hosts:
        infra1: { ansible_host: "172.24.10.24" }
"""

TENANT_YML = """\
cluster:
  name: tenant-a
  environment: laboratory
proxysql:
  frontend_tls:
    ca_reference: "pki/platform-a/ca.pem"
  endpoint:
    type: keepalived_vip
    address: "172.24.10.20"
    port: 6033
monitoring:
  pmm:
    server_url: "https://user:hunter2@172.24.10.24/path?token=leak"
backup:
  enabled: false
"""


class InfraDiagramTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        write(self.root, "platform/platform-a/inventory.yml", PLATFORM_INVENTORY)
        write(self.root, "platform/platform-a/platform.yml", PLATFORM_YML)
        write(self.root, "clusters/tenant-a/inventory.yml", TENANT_INVENTORY)
        write(self.root, "clusters/tenant-a/cluster.yml", TENANT_YML)

    def load(self):
        clusters = list(infra_diagram.definitions(self.root, "clusters", "cluster"))
        platforms = list(infra_diagram.definitions(self.root, "platform", "platform"))
        return clusters, platforms

    def test_example_and_schema_inventories_are_not_deployed_definitions(self):
        write(self.root, "clusters/example-cluster/inventory.yml", "all: {}\n")
        write(self.root, "clusters/example-cluster/cluster.yml", "cluster: {name: example-cluster}\n")
        clusters, _ = self.load()
        self.assertEqual([cluster.name for cluster in clusters], ["tenant-a"])

    def test_shared_platform_requires_matching_shared_hosts_not_only_vip(self):
        clusters, platforms = self.load()
        self.assertIs(infra_diagram.owner(clusters[0], platforms), platforms[0])
        write(self.root, "clusters/tenant-a/inventory.yml", TENANT_INVENTORY.replace(
            'p1: { ansible_host: "172.24.10.21" }', 'p1: { ansible_host: "172.24.10.99" }'))
        clusters, platforms = self.load()
        self.assertIsNone(infra_diagram.owner(clusters[0], platforms))

    def test_unknown_app_platform_or_duplicate_platform_stays_unresolved(self):
        write(self.root, "clusters/tenant-a/inventory.yml", TENANT_INVENTORY.replace(
            'app_platform: "platform-a"', 'app_platform: "other"'))
        clusters, platforms = self.load()
        self.assertIsNone(infra_diagram.owner(clusters[0], platforms))
        write(self.root, "platform/platform-b/inventory.yml", PLATFORM_INVENTORY)
        write(self.root, "platform/platform-b/platform.yml", PLATFORM_YML.replace(
            "name: platform-a", "name: platform-b"))
        # Bez `app_platform` obie definicje pasuja do endpointu i kopii inwentarza.
        write(self.root, "clusters/tenant-a/inventory.yml", TENANT_INVENTORY.replace(
            ', app_platform: "platform-a"', ""))
        clusters, platforms = self.load()
        self.assertIsNone(infra_diagram.owner(clusters[0], platforms))

    def test_external_pmm_address_never_leaks_credentials_or_query(self):
        clusters, platforms = self.load()
        nodes, _, _ = infra_diagram.cluster_diagram(clusters[0], platforms[0])
        pmm = next(node for node in nodes if node["id"] == "pmm")
        self.assertEqual(pmm["sublabel"], "172.24.10.24")
        self.assertNotIn("hunter2", json.dumps(nodes))
        self.assertNotIn("token", json.dumps(nodes))

    def test_disabled_monitoring_omits_pmm_and_its_connection_even_with_url(self):
        write(self.root, "clusters/tenant-a/cluster.yml",
              TENANT_YML.replace("monitoring:", "monitoring:\n  enabled: false"))
        clusters, platforms = self.load()
        nodes, edges, _ = infra_diagram.cluster_diagram(clusters[0], platforms[0])
        self.assertNotIn("pmm", {node["id"] for node in nodes})
        self.assertNotIn("pmm", {edge[key] for edge in edges for key in ("from", "to")})
        self.assertIn("galera", {node["id"] for node in nodes})

    def test_backup_endpoints_omit_userinfo_paths_and_queries(self):
        for kind, field, address in [
            ("s3", "endpoint", "https://user:private@storage.example:9000/private?key=private"),
            ("smb", "source", "//user:private@storage.example/private"),
        ]:
            with self.subTest(kind=kind):
                config = TENANT_YML.replace("  enabled: false",
                    f"  enabled: true\n  destination: {kind}\n  {kind}:\n    {field}: '{address}'")
                write(self.root, "clusters/tenant-a/cluster.yml", config)
                clusters, platforms = self.load()
                diagram = infra_diagram.cluster_diagram(clusters[0], platforms[0])
                storage = next(node for node in diagram[0] if node["id"] == "backup")
                self.assertEqual(storage["sublabel"], "storage.example:9000" if kind == "s3" else "storage.example")
                self.assertNotIn("private", json.dumps(diagram))

    def test_retirement_only_removes_unchanged_generated_cluster_files(self):
        output = self.root / "out"
        for name in ("tenant-a", "retired", "modified"):
            spec = write(output, f"clusters/{name}.json", json.dumps({"meta": {"output": f"clusters/{name}.html"}}))
            page = write(output, f"clusters/{name}.html", f"<h1>{name}</h1>")
            write(output, f"clusters/{name}.delivery.json", json.dumps({
                "status": "current", "type": "architecture",
                "specification": {"sha256": sha256(spec.read_bytes()).hexdigest()},
                "artifact": {"sha256": sha256(page.read_bytes()).hexdigest()},
            }))
        write(output, "clusters/modified.html", "operator edit")
        note = write(output, "clusters/notes.html", "operator notes")
        clusters, _ = self.load()
        infra_diagram.prune_retired(output, clusters)
        self.assertEqual(note.read_text(), "operator notes")
        for suffix in (".html", ".json", ".delivery.json"):
            self.assertFalse((output / f"clusters/retired{suffix}").exists())
            for name in ("tenant-a", "modified"):
                self.assertTrue((output / f"clusters/{name}{suffix}").is_file())
        self.assertEqual((output / "clusters/modified.html").read_text(), "operator edit")

    def test_declared_hosts_ignore_secret_references(self):
        clusters, platforms = self.load()
        rendered = json.dumps(infra_diagram.cluster_diagram(clusters[0], platforms[0]))
        self.assertIn("g1", rendered)
        self.assertNotIn("secrets/platform-a-key.pem", rendered)

    def test_index_escapes_names_and_links_only_generated_clusters(self):
        clusters, _ = self.load()
        clusters[0].name = "tenant-<script>"
        output = self.root / "out"
        infra_diagram.write_index(output, clusters, "2026-01-01T00:00:00+00:00", "a" * 40, "")
        index = (output / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="clusters/tenant-&lt;script&gt;.html"', index)
        self.assertNotIn("tenant-<script>", index)
        self.assertIn("a" * 40, index)

    def test_two_definitions_on_one_endpoint_render_as_one_unresolved_node(self):
        write(self.root, "platform/platform-b/inventory.yml", PLATFORM_INVENTORY)
        write(self.root, "platform/platform-b/platform.yml", PLATFORM_YML.replace(
            "name: platform-a", "name: platform-b"))
        clusters, platforms = self.load()
        owners = {cluster.name: infra_diagram.owner(cluster, platforms) for cluster in clusters}
        nodes, edges, cards = infra_diagram.fleet_diagram(clusters, platforms, owners)
        endpoint_nodes = [node for node in nodes if node["id"].startswith("endpoint-")]
        self.assertEqual(len(endpoint_nodes), 1, nodes)
        self.assertIn("unresolved", endpoint_nodes[0]["sublabel"].lower())
        self.assertIn("platform-a, platform-b", json.dumps(cards))
        self.assertIn("Tenants declaring it: tenant-a", json.dumps(cards))
        self.assertIn("no shared failure domain is implied", json.dumps(cards))
        # Unresolved ownership: no endpoint→tenant edge; the tenant is drawn unattributed.
        self.assertFalse(any(edge["to"].startswith("tenant-") for edge in edges), edges)
        self.assertTrue(any(node["id"].startswith("unresolved-") and node["label"] == "tenant-a"
                            for node in nodes), nodes)


    def test_production_keeps_restore_host_but_draws_no_drill_edge(self):
        write(self.root, "clusters/tenant-a/inventory.yml", TENANT_INVENTORY + """\
    restore:
      hosts:
        r1: { ansible_host: "172.24.10.32", restore_node_address: "172.24.10.32" }
""")
        backed_up = TENANT_YML.replace("  enabled: false", "  enabled: true\n  destination: filesystem")
        write(self.root, "clusters/tenant-a/cluster.yml", backed_up)
        clusters, platforms = self.load()
        _, laboratory_edges, _ = infra_diagram.cluster_diagram(clusters[0], platforms[0])
        self.assertTrue(any(edge.get("label") == "Drill" for edge in laboratory_edges), laboratory_edges)
        write(self.root, "clusters/tenant-a/cluster.yml",
              backed_up.replace("environment: laboratory", "environment: production"))
        clusters, platforms = self.load()
        nodes, edges, _ = infra_diagram.cluster_diagram(clusters[0], platforms[0])
        restore = next(node for node in nodes if node["id"] == "restore")
        self.assertIn("production drills refused", restore["sublabel"])
        self.assertFalse(any(edge.get("label") == "Drill" for edge in edges), edges)
        self.assertFalse(any(edge["to"] == "restore" or edge["from"] == "restore" for edge in edges), edges)

    def test_ssh_origin_keeps_git_user_for_archify_identity(self):
        repo = self.root / "ssh-repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "GIT_CONFIG_GLOBAL"}
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        run = lambda *args: subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                                           check=True, env=env).stdout
        run("init", "-q")
        run("remote", "add", "origin", "git@gitlab.internal:group/proj.git")
        revision = "a" * 40
        previous = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        self.addCleanup(lambda: os.environ.__setitem__("GIT_CONFIG_GLOBAL", previous)
                        if previous is not None else os.environ.pop("GIT_CONFIG_GLOBAL", None))
        self.assertEqual(infra_diagram.repository(repo, revision), {
            "url": "git@gitlab.internal:group/proj.git", "revision": revision, "link_mode": "local-only"})


if __name__ == "__main__":
    unittest.main()
