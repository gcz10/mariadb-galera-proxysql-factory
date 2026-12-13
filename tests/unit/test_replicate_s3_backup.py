"""Exercise the replica CLI with real S3Backend instances and in-memory storage."""

import hashlib
import importlib.util
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.unit.test_galera_backup_s3 import FakeMinioClient

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("replica", REPO / "tools/replicate-s3-backup.py")
replica = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replica)

NAME = "galera-demo-20260729-120000"
PAYLOAD = replica.MAGIC_V3 + b"encrypted" * 10
CREDENTIALS = {
    "GALERA_REPLICA_SOURCE_ACCESS_KEY": "source-access",
    "GALERA_REPLICA_SOURCE_SECRET_KEY": "source-secret",
    "GALERA_REPLICA_DESTINATION_ACCESS_KEY": "destination-access",
    "GALERA_REPLICA_DESTINATION_SECRET_KEY": "destination-secret",
}


class ReplicaTests(unittest.TestCase):
    def setUp(self):
        self.source = FakeMinioClient()
        self.destination = FakeMinioClient()
        for client in (self.source, self.destination):
            client.objects["galera-backup-owner.json"] = b'{"cluster_name":"demo","format_version":1}'

    def generation(self, name=NAME, created=1000, payload=PAYLOAD):
        digest = hashlib.sha256(payload).hexdigest()
        metadata = {
            "format_version": replica.FORMAT_VERSION,
            "cluster_name": "demo",
            "backup_name": name,
            "created_unixtime": created,
            "encrypted_sha256": digest,
            "encrypted_size_bytes": len(payload),
        }
        self.source.objects.update({
            f"{name}/metadata.json": json.dumps(metadata, indent=2).encode(),
            f"{name}/backup.sha256": f"{digest}  backup.tar.enc\n".encode(),
            f"{name}/backup.tar.enc": payload,
        })
        fields = ("backup_name", "created_unixtime", "encrypted_sha256", "encrypted_size_bytes")
        return {key: metadata[key] for key in fields}

    def cli(self, *extra, source="https://source.example", destination="https://[::1]:9000"):
        argv = [
            "replicate-s3-backup.py", "--cluster", "demo",
            "--source-endpoint", source, "--source-bucket", "original",
            "--destination-endpoint", destination, "--destination-bucket", "replica",
            *extra,
        ]
        clients = {
            ("source.example:443", True, "source-access", "source-secret"): self.source,
            ("[::1]:9000", True, "destination-access", "destination-secret"): self.destination,
        }

        def connect(endpoint, secure, access_key, secret_key):
            return clients[endpoint, secure, access_key, secret_key]

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, CREDENTIALS),
            patch.dict(sys.modules, {"minio": SimpleNamespace(Minio=connect)}),
            patch.object(sys, "argv", argv),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = replica.main()
        return code, out.getvalue(), err.getvalue()

    def test_only_https_authorities_are_accepted_at_either_end(self):
        for side in ("source", "destination"):
            for endpoint in (
                "http://localhost:9000", "example.net:443", "https://", "https://@example.net",
                "https://leaked:password@example.net", "https://example.net/path", "https://example.net?x",
                "https://example.net#x", "https://example.net:0", "https://example.net:",
                "https://example.net:65536", "https://example.net:leaked", "https://[leaked]",
                "https://bad host", "https://ex\nample.net", "https://[::1]suffix",
            ):
                with self.subTest(side=side, endpoint=endpoint):
                    code, out, err = self.cli(**{side: endpoint})
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("HTTPS", err)
                    self.assertNotIn("leaked", err)
                    self.assertNotIn("password", err)

    def test_refuses_insecure_backends_before_any_storage_access(self):
        for source_tls, destination_tls in ((False, True), (True, False)):
            with self.subTest(source_tls=source_tls, destination_tls=destination_tls):
                source = replica.S3Backend("source:9000", "original", source_tls, "a", "s", "demo", self.source)
                destination = replica.S3Backend(
                    "target:9000", "replica", destination_tls, "a", "s", "demo", self.destination
                )
                with self.assertRaisesRegex(replica.BackupError, "HTTPS"):
                    replica.replicate(source, destination, None)
                self.assertFalse(self.source.responses or self.destination.responses)

    def test_same_bucket_is_refused_after_normalizing_the_endpoint(self):
        code, out, err = self.cli("--destination-bucket", "original", destination="https://SOURCE.example:443/")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("different buckets", err)

    def test_credential_values_never_reach_cli_errors(self):
        failure = OSError("permission denied: " + " ".join(CREDENTIALS.values()))
        with patch.object(self.source, "bucket_exists", side_effect=failure):
            code, out, err = self.cli()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("permission denied", err)
        for value in CREDENTIALS.values():
            self.assertNotIn(value, err)

    def test_copies_exact_bytes_and_verifies_rerun_without_writing(self):
        expected = self.generation()
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"status": "copied", **expected})
        self.assertEqual(self.destination.objects, self.source.objects)
        with patch.object(self.destination, "fput_object", side_effect=AssertionError("unexpected write")):
            code, out, err = self.cli("--backup-name", NAME)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"status": "already_verified", **expected})
        for response in self.source.responses + self.destination.responses:
            self.assertTrue(response.closed)
            self.assertEqual(response.released_count, 1)

    def test_refuses_partial_or_conflicting_destination_without_modifications(self):
        self.generation()
        for filename, replacement in (
            ("metadata.json", None),
            ("backup.tar.enc", b"x" * len(PAYLOAD)),
            ("backup.sha256", b"invalid"),
            ("backup.sha256", self.source.objects[f"{NAME}/backup.sha256"].rstrip()),
            ("metadata.json", self.source.objects[f"{NAME}/metadata.json"] + b"\n"),
            ("unexpected", b"foreign"),
        ):
            with self.subTest(filename=filename, replacement=replacement):
                objects = self.source.objects.copy()
                if replacement is None:
                    del objects[f"{NAME}/{filename}"]
                else:
                    objects[f"{NAME}/{filename}"] = replacement
                self.destination.objects = objects.copy()
                code, out, err = self.cli()
                self.assertEqual((code, out), (1, ""))
                self.assertIn("FAIL", err)
                self.assertEqual(self.destination.objects, objects)

    def test_invalid_named_source_is_never_replaced_by_a_valid_fallback(self):
        self.generation("galera-demo-20260729-130000", created=2000)
        original = self.destination.objects.copy()
        for filename, replacement in (
            ("metadata.json", None),
            ("backup.sha256", b"wrong"),
            ("backup.tar.enc", PAYLOAD[:-1]),
            ("backup.tar.enc", PAYLOAD[:-1] + b"!"),
        ):
            with self.subTest(filename=filename, replacement=replacement):
                self.generation()
                if replacement is None:
                    del self.source.objects[f"{NAME}/{filename}"]
                else:
                    self.source.objects[f"{NAME}/{filename}"] = replacement
                code, out, err = self.cli("--backup-name", NAME)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("FAIL", err)
                self.assertEqual(self.destination.objects, original)

    def test_matching_hash_of_unencrypted_source_is_not_sufficient(self):
        self.generation(payload=b"plaintext")
        original = self.destination.objects.copy()
        code, out, err = self.cli()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("encrypted format", err)
        self.assertEqual(self.destination.objects, original)

    def test_corruption_during_publication_never_reports_success(self):
        self.generation()
        upload = self.destination.fput_object
        for filename in ("backup.tar.enc", "backup.sha256", "metadata.json"):
            with self.subTest(filename=filename), patch.dict(self.destination.objects):
                def corrupt(bucket, key, path):
                    upload(bucket, key, path)
                    if key == f"{NAME}/{filename}":
                        self.destination.objects[key] += b"!"

                with patch.object(self.destination, "fput_object", side_effect=corrupt):
                    code, out, err = self.cli()
                self.assertEqual((code, out), (1, ""))
                self.assertIn("E_INTEGRITY", err)
