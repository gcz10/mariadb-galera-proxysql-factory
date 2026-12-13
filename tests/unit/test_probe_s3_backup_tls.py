"""Offline negative controls for the synthetic S3/TLS backup probe."""

import argparse
import importlib.util
import os
from pathlib import Path
import ssl
import sys
import unittest
from unittest.mock import patch

from urllib3.exceptions import MaxRetryError, SSLError
from urllib3.response import HTTPResponse


SCRIPT = Path(__file__).resolve().parents[1] / "live" / "probe-s3-backup-tls.py"
spec = importlib.util.spec_from_file_location("probe_s3_backup_tls", SCRIPT)
probe = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", sys.path.copy()):
    spec.loader.exec_module(probe)


class ProbeS3BackupTLSTests(unittest.TestCase):
    def test_only_final_retry_reason_can_prove_certificate_rejection(self):
        cert_error = ssl.SSLCertVerificationError("issuer not trusted")
        for reason, expected in ((SSLError(cert_error), True), (TimeoutError(), False)):
            with self.subTest(reason=reason):
                retry = MaxRetryError(None, "/bucket", reason)
                retry.__context__ = cert_error  # An earlier attempt, not the terminal error.
                failure = probe.BackupError("E_STORAGE_AUTH", "bucket preflight failed")
                failure.__context__ = retry
                self.assertEqual(probe.is_certificate_rejection(failure), expected)

    def test_location_denial_cannot_hide_a_readable_control_marker(self):
        def request(method, url, **kwargs):
            if "/backup?" in url:
                return HTTPResponse(status=200, body=b"<LocationConstraint/>")
            if "/control?" in url:
                return HTTPResponse(status=403, headers={"content-type": "application/xml"},
                                    body=b"<Error><Code>AccessDenied</Code></Error>")
            return HTTPResponse(status=200, body=b"{}")

        args = argparse.Namespace(endpoint="store:9000", bucket="backup", denied_bucket="control")
        with patch("urllib3.PoolManager.urlopen", side_effect=request):
            with self.assertRaisesRegex(RuntimeError, "can read the control bucket"):
                probe._check_control_bucket(args, "access", "secret")

    def test_unrelated_s3_errors_are_not_proof_of_control_bucket_isolation(self):
        args = argparse.Namespace(endpoint="store:9000", bucket="backup", denied_bucket="control")
        for status, code in ((403, "SignatureDoesNotMatch"), (404, "NoSuchKey"), (500, "AccessDenied")):
            with self.subTest(status=status, code=code):
                denied = HTTPResponse(status=status, headers={"content-type": "application/xml"},
                                      body=f"<Error><Code>{code}</Code></Error>".encode())
                with patch("urllib3.PoolManager.urlopen", side_effect=[HTTPResponse(status=200), denied]):
                    with self.assertRaises(probe.S3Error) as failure:
                        probe._check_control_bucket(args, "access", "secret")
                self.assertEqual(failure.exception.code, code)

    def test_failed_preflight_restores_callers_trust_store(self):
        args = argparse.Namespace(cluster="probe", bucket="backup", endpoint="store:9000",
                                  untrusted_ca=SCRIPT, ca=Path(__file__))
        for original in (None, "/caller/ca.pem"):
            with self.subTest(original=original), patch.dict(os.environ), patch("minio.Minio") as sdk:
                if original is None:
                    os.environ.pop("SSL_CERT_FILE", None)
                else:
                    os.environ["SSL_CERT_FILE"] = original
                sdk.return_value.bucket_exists.side_effect = TimeoutError("not a TLS rejection")
                with self.assertRaisesRegex(probe.BackupError, "not a TLS rejection"):
                    probe.probe(args, "access", "secret")
                self.assertEqual(os.environ.get("SSL_CERT_FILE"), original)
