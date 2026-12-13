"""Exercise the Galera rotation play with real file tasks and a simulated server."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")

SERVER_CLI = r'''#!/usr/bin/env python3
import hashlib
import os
import sys
from pathlib import Path

root = Path(os.environ["TLS_FIXTURE"])
args = sys.argv[1:]
if Path(sys.argv[0]).name == "mariadb":
    sql = args[args.index("-e") + 1]
    if sql == "FLUSH SSL":
        with (root / "flush.log").open("a") as log:
            log.write("flush\n")
        if os.environ.get("TLS_FAIL_FLUSH"):
            sys.exit("interrupted FLUSH SSL")
        (root / "loaded-ca").write_bytes((root / "etc/tls/ca.pem").read_bytes())
    elif sql.startswith("SHOW STATUS"):
        print("wsrep_local_state\t4\nwsrep_cluster_status\tPrimary\n"
              "wsrep_ready\tON\nwsrep_cluster_size\t1")
    else:
        sys.exit(f"unexpected MariaDB query: {sql}")
elif args[0] == "s_client":
    if "-verify_return_error" in args:
        ca = Path(args[args.index("-verifyCAfile") + 1])
        if ca.read_bytes() != (root / "source/ca.pem").read_bytes() or os.environ.get("TLS_REJECT_PEER"):
            sys.exit("backend TLS peer failed CA verification")
    sys.stdout.buffer.write((root / "loaded-leaf").read_bytes())
elif args[0] == "x509":
    leaf = Path(args[args.index("-in") + 1]).read_bytes() if "-in" in args else sys.stdin.buffer.read()
    if not leaf:
        sys.exit("no peer certificate")
    print("SHA256 Fingerprint=" + hashlib.sha256(leaf).hexdigest())
else:
    sys.exit(f"unexpected OpenSSL command: {args}")
'''


@unittest.skipIf(ANSIBLE_PLAYBOOK is None, "ansible-playbook niedostepny w PATH")
class TlsRotationReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tls_dir = self.root / "etc" / "tls"
        self.tls_dir.mkdir(parents=True)
        (self.root / "source").mkdir()
        for name, old, desired in (
            ("ca.pem", b"old trust\n", b"old and new trust\n"),
            ("server-cert.pem", b"unchanged leaf\n", b"unchanged leaf\n"),
            ("server-key.pem", b"unchanged key\n", b"unchanged key\n"),
        ):
            (self.tls_dir / name).write_bytes(old)
            (self.root / "source" / name).write_bytes(desired)
        shutil.copyfile(self.tls_dir / "ca.pem", self.root / "loaded-ca")
        shutil.copyfile(self.tls_dir / "server-cert.pem", self.root / "loaded-leaf")

        self.bin = self.root / "bin"
        self.bin.mkdir()
        for executable in ("mariadb", "openssl"):
            path = self.bin / executable
            path.write_text(SERVER_CLI, encoding="utf-8")
            path.chmod(0o755)

        # Keep all Galera tasks and includes; adapt only host ownership for non-root CI.
        original = REPO / "playbooks"
        fixture = self.root / "playbooks"
        (fixture / "tasks").mkdir(parents=True)
        shutil.copyfile(original / "tasks/assert_galera_healthy.yml", fixture / "tasks/assert_galera_healthy.yml")
        galera = next(play for play in yaml.safe_load((original / "tls_rotate.yml").read_text())
                      if play["hosts"] == "galera")
        self._write_tasks(fixture / "tls_rotate.yml", [galera])
        self._write_tasks(fixture / "tls_certs.yml", yaml.safe_load((original / "tls_certs.yml").read_text()))
        self.playbook = fixture / "tls_rotate.yml"
        (self.root / "ansible.cfg").write_text("[defaults]\nnocolor = True\n", encoding="utf-8")
        self.inventory = self.root / "inventory.yml"
        self.inventory.write_text(yaml.safe_dump({
            "galera": {"hosts": {"node1": {
                "ansible_connection": "local",
                "ansible_become": False,
                "ansible_python_interpreter": sys.executable,
                "galera": {"nodes_expected": 1},
                "tls_dir": str(self.tls_dir),
                "tls": {
                    "mode": "full",
                    "ca_reference": "source/ca.pem",
                    "certificate_reference": "source/server-cert.pem",
                    "private_key_reference": "source/server-key.pem",
                },
            }}},
        }), encoding="utf-8")

    @staticmethod
    def _write_tasks(path, play):
        def fixture_ownership(node):
            if isinstance(node, dict):
                for name, value in node.items():
                    if name in {"ansible.builtin.copy", "ansible.builtin.file"}:
                        value.pop("owner", None)
                        value.pop("group", None)
                    else:
                        fixture_ownership(value)
            elif isinstance(node, list):
                for value in node:
                    fixture_ownership(value)

        fixture_ownership(play)
        path.write_text(yaml.safe_dump(play, sort_keys=False), encoding="utf-8")

    def _rotate(self, **flags):
        return subprocess.run(
            [ANSIBLE_PLAYBOOK, "-i", str(self.inventory), str(self.playbook)],
            cwd=self.root,
            env={**os.environ, "ANSIBLE_CONFIG": str(self.root / "ansible.cfg"),
                 "PATH": f"{self.bin}:{os.environ['PATH']}", "TLS_FIXTURE": str(self.root), **flags},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30,
        )

    def test_interrupted_ca_only_rotation_reloads_until_verified_then_is_idempotent(self):
        desired = (self.root / "source/ca.pem").read_bytes()
        loaded = self.root / "loaded-ca"
        log = self.root / "flush.log"

        first = self._rotate(TLS_FAIL_FLUSH="1")
        self.assertNotEqual(first.returncode, 0, first.stdout)
        self.assertIn("interrupted FLUSH SSL", first.stdout, first.stdout)
        self.assertEqual((self.tls_dir / "ca.pem").read_bytes(), desired)
        self.assertEqual(loaded.read_bytes(), b"old trust\n")

        failed_verification = self._rotate(TLS_REJECT_PEER="1")
        self.assertNotEqual(failed_verification.returncode, 0, failed_verification.stdout)
        self.assertIn("backend TLS peer failed CA verification", failed_verification.stdout)
        # Equal disk bytes and an unchanged leaf must not hide a pending CA reload.
        self.assertEqual(loaded.read_bytes(), desired, failed_verification.stdout)

        replay = self._rotate()
        self.assertEqual(replay.returncode, 0, replay.stdout)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["flush"] * 3)

        unchanged = self._rotate()
        self.assertEqual(unchanged.returncode, 0, unchanged.stdout)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["flush"] * 3)
        self.assertRegex(unchanged.stdout, r"node1\s+: ok=\d+\s+changed=0\b")

    def test_metadata_repair_does_not_reload_identical_pem_bytes(self):
        shutil.copyfile(self.tls_dir / "ca.pem", self.root / "source/ca.pem")
        key = self.tls_dir / "server-key.pem"
        key.chmod(0o644)

        repair = self._rotate()
        self.assertEqual(repair.returncode, 0, repair.stdout)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / "flush.log").exists())
