#!/usr/bin/env python3
"""Copy one verified encrypted Galera backup between independently configured S3 buckets."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from ipaddress import AddressValueError, IPv4Address, IPv6Address
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "roles/galera_backup/files"))

from galera_backup.crypto import FORMAT_VERSION, GCM_ONESHOT_FORMAT_VERSION, LEGACY_FORMAT_VERSION, MAGIC_V2, MAGIC_V3  # noqa: E402
from galera_backup.errors import BackupError  # noqa: E402
from galera_backup.runner import SecretRedactor  # noqa: E402
from galera_backup.storage.artifacts import (  # noqa: E402
    BACKUP_FILES,
    CHECKSUM_READ_LIMIT,
    ArtifactSet,
    backup_metadata_unixtime,
    payload_expectations,
    verify_checksum_sidecar,
)
from galera_backup.storage.s3 import S3Backend  # noqa: E402

ENCRYPTED_HEADERS = {
    FORMAT_VERSION: MAGIC_V3,
    GCM_ONESHOT_FORMAT_VERSION: MAGIC_V2,
    LEGACY_FORMAT_VERSION: b"Salted__",
}


def endpoint(value: str) -> str:
    # Parse only authorities; never echo a malformed URL (it may contain credentials).
    invalid = "Expected an HTTPS endpoint URL with just a host and optional port"
    match = re.fullmatch(
        r"https://(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]{1,5}))?/?", value, re.ASCII | re.IGNORECASE
    )
    if not match:
        raise ValueError(invalid)
    host = match[1].lower()
    port = int(match[2] or 443)
    if not 1 <= port <= 65535:
        raise ValueError(invalid)
    try:
        if host.startswith("["):
            host = f"[{IPv6Address(host[1:-1])}]"
        elif re.fullmatch(r"[0-9.]+", host):
            host = str(IPv4Address(host))
        else:
            host = host.removesuffix(".")
            if len(host) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
            ):
                raise ValueError(invalid)
    except AddressValueError:
        raise ValueError(invalid) from None
    return f"{host}:{port}"


class Generation(NamedTuple):
    metadata: bytes
    checksum: bytes
    sha: str
    size: int
    stamp: int


def verify_payload(stream, expected: Generation, location: str, *, header: bytes = b"") -> None:
    digest = hashlib.sha256()
    count = 0
    while chunk := stream.read(1024 * 1024):
        if not count and not chunk.startswith(header):
            raise BackupError("E_INTEGRITY", "Source payload does not have its declared encrypted format")
        count += len(chunk)
        if count > expected.size:
            break
        digest.update(chunk)
    if count != expected.size or digest.hexdigest() != expected.sha:
        raise BackupError("E_INTEGRITY", f"{location} encrypted payload size or SHA-256 differs from metadata")


def verify_source(artifact: ArtifactSet, cluster: str) -> Generation:
    metadata = artifact.metadata_path.read_bytes()
    parsed = json.loads(metadata)
    stamp = backup_metadata_unixtime(parsed, artifact.backup_name, cluster, "source metadata")
    sha, size = payload_expectations(parsed, "source metadata")
    with artifact.checksum_path.open("rb") as stream:
        checksum = stream.read(CHECKSUM_READ_LIMIT)
    verify_checksum_sidecar(checksum, sha, "source checksum")
    generation = Generation(metadata, checksum, sha, size, stamp)
    with artifact.payload_path.open("rb") as stream:
        verify_payload(stream, generation, "Source", header=ENCRYPTED_HEADERS[parsed["format_version"]])
    return generation


def verify_destination(backend: S3Backend, prefix: str, generation: Generation, *, existing: bool) -> None:
    for filename, expected in (("metadata.json", generation.metadata), ("backup.sha256", generation.checksum)):
        with backend._open_object(prefix + filename) as stream:
            if stream.read(len(expected) + 1) != expected:
                raise BackupError("E_INTEGRITY", f"Destination {prefix}{filename} differs from source")
    # publish() already reads the uploaded payload back before committing metadata.
    if existing:
        with backend._open_object(prefix + "backup.tar.enc") as stream:
            verify_payload(stream, generation, "Destination")


def replicate(source: S3Backend, destination: S3Backend, backup_name: str | None) -> dict:
    if not source.secure or not destination.secure:
        raise BackupError("E_STORAGE", "Source and destination both require HTTPS")
    if (source.endpoint, source.bucket) == (destination.endpoint, destination.bucket):
        raise BackupError("E_STORAGE", "Source and destination must be different buckets")
    source.preflight()
    destination.preflight()
    with TemporaryDirectory(prefix="isa-replicate-s3-") as scratch:
        artifact = source.fetch_latest(Path(scratch), backup_name=backup_name)
        generation = verify_source(artifact, source.cluster_name)
        prefix = f"{artifact.backup_name}/"
        missing = {prefix + filename for filename in BACKUP_FILES}
        existing = False
        for obj in destination.client.list_objects(destination.bucket, prefix=prefix, recursive=True):
            if obj.object_name not in missing:
                raise BackupError("E_STORAGE", f"Unexpected object in destination generation {prefix!r}")
            missing.remove(obj.object_name)
            existing = True
        if not existing:
            destination.publish(artifact)
        elif missing:
            raise BackupError("E_STORAGE", f"Incomplete destination generation {prefix!r}; refusing to overwrite")
        verify_destination(destination, prefix, generation, existing=existing)
    return {
        "status": "already_verified" if existing else "copied",
        "backup_name": artifact.backup_name,
        "created_unixtime": generation.stamp,
        "encrypted_sha256": generation.sha,
        "encrypted_size_bytes": generation.size,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--source-endpoint", required=True, help="Source S3 URL (HTTPS required)")
    parser.add_argument("--source-bucket", required=True)
    parser.add_argument("--destination-endpoint", required=True, help="Destination S3 URL (HTTPS required)")
    parser.add_argument("--destination-bucket", required=True)
    parser.add_argument("--backup-name", help="Exact generation to copy (default: latest complete generation)")
    args = parser.parse_args()
    credentials = []
    for prefix in ("GALERA_REPLICA_SOURCE", "GALERA_REPLICA_DESTINATION"):
        access, secret = (os.environ.get(f"{prefix}_{suffix}") for suffix in ("ACCESS_KEY", "SECRET_KEY"))
        if not access or not secret:
            parser.error(f"Set {prefix}_ACCESS_KEY and {prefix}_SECRET_KEY")
        credentials.extend((access, secret))
    redactor = SecretRedactor(credentials)
    try:
        source_host = endpoint(args.source_endpoint)
        dest_host = endpoint(args.destination_endpoint)
        with (
            closing(S3Backend(source_host, args.source_bucket, True, *credentials[:2], args.cluster)) as source,
            closing(S3Backend(dest_host, args.destination_bucket, True, *credentials[2:], args.cluster)) as destination,
        ):
            result = replicate(source, destination, args.backup_name)
    except Exception as exc:
        print(f"FAIL S3 backup replication: {redactor.redact(str(exc))}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
