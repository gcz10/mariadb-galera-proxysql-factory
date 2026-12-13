#!/usr/bin/env python3
"""Publish and recover a synthetic encrypted backup in a disposable S3 bucket."""

import argparse
from contextlib import closing, contextmanager
import io
import json
import os
from pathlib import Path
import secrets
import ssl
import sys
import tarfile
import tempfile
from datetime import datetime, timezone

import minio
from minio.error import S3Error
from urllib3.exceptions import MaxRetryError, SSLError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "roles/galera_backup/files"))

from galera_backup.crypto import FORMAT_VERSION, decrypt_payload, encrypt_payload  # noqa: E402
from galera_backup.errors import BackupError  # noqa: E402
from galera_backup.fsutil import file_sha256_and_size  # noqa: E402
from galera_backup.runner import CommandRunner, SecretRedactor  # noqa: E402
from galera_backup.storage.artifacts import (  # noqa: E402
    ArtifactSet,
    validate_backup_name,
    verify_checksum_sidecar,
)
from galera_backup.storage.s3 import S3Backend  # noqa: E402

OWNER_MARKER = "galera-backup-owner.json"


def is_certificate_rejection(error: BackupError) -> bool:
    # Inspect the final retry reason, not the context of earlier attempts.
    if error.code != "E_STORAGE_AUTH":
        return False
    cause = error.__cause__
    if cause is None and not error.__suppress_context__:
        cause = error.__context__
    if isinstance(cause, MaxRetryError):
        cause = cause.reason
    if isinstance(cause, SSLError) and len(cause.args) == 1:
        cause = cause.args[0]
    return isinstance(cause, ssl.SSLCertVerificationError)


@contextmanager
def _trust_store(ca: Path):
    previous = os.environ.get("SSL_CERT_FILE")
    os.environ["SSL_CERT_FILE"] = str(ca.resolve(strict=True))
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = previous


def _check_control_bucket(args: argparse.Namespace, access_key: str, secret_key: str) -> None:
    # Pin the fixture's region so denial of GetBucketLocation cannot stand in
    # for denial of GetObject. Use GET, not a bodyless HEAD, for the S3 code.
    client = minio.Minio(args.endpoint, access_key, secret_key, secure=True, region="us-east-1")

    def get_marker(bucket: str) -> None:
        response = client.get_object(bucket, OWNER_MARKER)
        try:
            response.close()
        finally:
            response.release_conn()

    get_marker(args.bucket)
    try:
        get_marker(args.denied_bucket)
    except S3Error as exc:
        if exc.code != "AccessDenied" or exc.response.status != 403:
            raise
    else:
        raise RuntimeError("The writer can read the control bucket")


def probe(args: argparse.Namespace, access_key: str, secret_key: str) -> dict:
    now = datetime.now(timezone.utc)
    name = f"galera-{args.cluster}-{now:%Y%m%d-%H%M%S}"
    validate_backup_name(name, args.cluster)

    def backend() -> S3Backend:
        return S3Backend(args.endpoint, args.bucket, True, access_key, secret_key, args.cluster)

    with _trust_store(args.untrusted_ca), closing(backend()) as untrusted:
        try:
            untrusted.preflight()
        except BackupError as exc:
            if not is_certificate_rejection(exc):
                raise
        else:
            raise RuntimeError("The backend accepted a server certificate outside its configured trust store")

    with _trust_store(args.ca), closing(backend()) as writer, tempfile.TemporaryDirectory(
        prefix="isa-s3-backup-tls-"
    ) as tmp:
        writer.preflight()
        _check_control_bucket(args, access_key, secret_key)
        if any(obj.object_name != OWNER_MARKER for obj in writer.client.list_objects(args.bucket, recursive=True)):
            raise RuntimeError("The disposable test bucket must contain only its owner marker")

        work = Path(tmp)
        source = work / "source.tar"
        data = b"ISA S3 integration fixture; no database contents\n"
        with tarfile.open(source, "w") as archive:
            member = tarfile.TarInfo("test-data.txt")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        artifact = ArtifactSet(name, work / "backup.tar.enc", work / "backup.sha256", work / "metadata.json")
        key = secrets.token_hex(32)
        encrypt_payload(source, artifact.payload_path, key)
        sha, size = file_sha256_and_size(artifact.payload_path)
        plain_sha, plain_size = file_sha256_and_size(source)
        metadata = {
            "backup_name": name,
            "cluster_name": args.cluster,
            "format_version": FORMAT_VERSION,
            "created_unixtime": int(now.timestamp()),
            "encrypted_sha256": sha,
            "encrypted_size_bytes": size,
            "plaintext_sha256": plain_sha,
        }
        artifact.checksum_path.write_text(f"{sha}  backup.tar.enc\n", encoding="utf-8")
        artifact.metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        writer.publish(artifact)
        with closing(backend()) as reader:
            reader.preflight()
            fetched = reader.fetch_latest(work / "fetched")
        if fetched.backup_name != name or json.loads(fetched.metadata_path.read_bytes()) != metadata:
            raise RuntimeError("S3 returned different backup metadata")
        verify_checksum_sidecar(fetched.checksum_path.read_bytes(), sha, fetched.checksum_path.name)
        if file_sha256_and_size(fetched.payload_path) != (sha, size):
            raise RuntimeError("Downloaded encrypted payload SHA-256 or size differs from source")
        recovered = work / "recovered.tar"
        decrypt_payload(fetched.payload_path, recovered, key, CommandRunner({key}))
        if file_sha256_and_size(recovered) != (plain_sha, plain_size):
            raise RuntimeError("Decrypted archive SHA-256 or size differs from source")

    return {
        "backup_name": name,
        "encrypted_sha256": sha,
        "encrypted_size_bytes": size,
        "plaintext_sha256": plain_sha,
        "untrusted_ca": "rejected",
        "control_bucket": "access_denied",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="S3 host[:port], without scheme; always uses TLS")
    parser.add_argument("--cluster", required=True, help="Test cluster name declared in the bucket owner marker")
    parser.add_argument("--bucket", required=True, help="Disposable test bucket containing only its owner marker")
    parser.add_argument("--denied-bucket", required=True, help="Separate existing bucket with an inaccessible owner marker")
    parser.add_argument("--ca", required=True, type=Path, help="PEM CA bundle that trusts the S3 endpoint")
    parser.add_argument("--untrusted-ca", required=True, type=Path, help="Valid PEM CA bundle that excludes the S3 issuer")
    args = parser.parse_args()
    if args.bucket == args.denied_bucket:
        parser.error("the writable bucket and denied control bucket must differ")
    access_key = os.environ.get("GALERA_BACKUP_S3_ACCESS_KEY")
    secret_key = os.environ.get("GALERA_BACKUP_S3_SECRET_KEY")
    if not access_key or not secret_key:
        parser.error("set GALERA_BACKUP_S3_ACCESS_KEY and GALERA_BACKUP_S3_SECRET_KEY to the scoped writer key")
    try:
        result = probe(args, access_key, secret_key)
    except Exception as exc:
        redactor = SecretRedactor({access_key, secret_key})
        print(f"FAIL S3 TLS backup: {redactor.redact(str(exc))}", file=sys.stderr)
        return 1
    print(f"PASS S3 TLS backup: {json.dumps(result, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
