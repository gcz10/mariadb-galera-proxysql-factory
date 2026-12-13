"""Backend S3 / MinIO."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from ..config import validate_retention_days
from ..errors import BackupError, combine_failures
from ..fsutil import file_sha256_and_size, filesystem_space
from .artifacts import (
    ArtifactSet,
    BACKUP_FILES,
    CHECKSUM_READ_LIMIT,
    OWNER_MARKER_FORMAT_VERSION,
    DRILL_MARKER_S3_PREFIX,
    PublishedArtifact,
    backup_metadata_unixtime,
    expired_generations_with_survivor,
    is_backup_name,
    payload_expectations,
    raise_retention_failures,
    validate_backup_name,
    verify_checksum_sidecar,
)


class S3Backend:
    def __init__(
        self,
        endpoint: str,
        bucket: str,
        secure: bool,
        access_key: str,
        secret_key: str,
        cluster_name: str,
        client: Optional[Any] = None,
    ):
        self.endpoint = endpoint
        self.bucket = bucket
        self.secure = secure
        self.access_key = access_key
        self.secret_key = secret_key
        self.cluster_name = cluster_name
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                import minio
            except ImportError:
                raise BackupError("E_STORAGE", "MinIO Python SDK ('minio') is not installed")
            try:
                self._client = minio.Minio(
                    endpoint=self.endpoint,
                    access_key=self.access_key,
                    secret_key=self.secret_key,
                    secure=self.secure,
                )
            except Exception as exc:
                raise BackupError("E_STORAGE_AUTH", f"Failed to initialize MinIO client: {exc}")
        return self._client

    @contextmanager
    def _open_object(self, key: str) -> Iterator[Any]:
        """Return the HTTP stream and always release its pooled connection."""
        resp = self.client.get_object(self.bucket, key)
        try:
            yield resp
        finally:
            try:
                resp.close()
            finally:
                resp.release_conn()

    def _get_json(self, key: str) -> dict:
        with self._open_object(key) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def preflight(self) -> None:
        try:
            if not self.client.bucket_exists(self.bucket):
                raise BackupError("E_STORAGE", f"S3 bucket '{self.bucket}' does not exist")
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("E_STORAGE_AUTH", f"S3 bucket preflight error on '{self.bucket}': {exc}")

        owner_key = "galera-backup-owner.json"

        try:
            objs = list(self.client.list_objects(self.bucket, prefix=owner_key, recursive=False))
            owner_objs = [o for o in objs if getattr(o, "object_name", "") == owner_key]
        except Exception as exc:
            raise BackupError("E_STORAGE_AUTH", f"Failed to list S3 objects in bucket '{self.bucket}': {exc}")

        if owner_objs:
            try:
                data = self._get_json(owner_key)
                if data.get("cluster_name") != self.cluster_name or data.get("format_version") != OWNER_MARKER_FORMAT_VERSION:
                    raise BackupError(
                        "E_OWNER_CONFLICT",
                        f"S3 bucket '{self.bucket}' is owned by another cluster '{data.get('cluster_name')}'"
                    )
            except BackupError:
                raise
            except Exception as exc:
                raise BackupError("E_OWNER_CONFLICT", f"Failed to read owner marker from bucket '{self.bucket}': {exc}")
        else:
            raise BackupError(
                "E_OWNER_CONFLICT",
                f"S3 bucket '{self.bucket}' has no owner marker '{owner_key}'; "
                "a storage administrator must provision it before scoped credentials are used",
            )

    def publish(self, artifact: ArtifactSet) -> PublishedArtifact:
        prefix = f"{artifact.backup_name}/"
        payload_key = f"{prefix}backup.tar.enc"
        checksum_key = f"{prefix}backup.sha256"
        metadata_key = f"{prefix}metadata.json"

        try:
            existing = list(
                self.client.list_objects(
                    self.bucket,
                    prefix=prefix,
                    recursive=True,
                )
            )
        except Exception as exc:
            raise BackupError(
                "E_STORAGE",
                f"Failed to check S3 destination prefix '{prefix}': {exc}",
            ) from exc
        if existing:
            raise BackupError(
                "E_STORAGE",
                f"S3 destination prefix '{prefix}' already exists; refusing to overwrite it",
            )

        try:
            with open(artifact.metadata_path, "r", encoding="utf-8") as metadata_file:
                meta = json.load(metadata_file)
            expected_size = int(meta["encrypted_size_bytes"])
            expected_sha = str(meta["encrypted_sha256"])
            unixtime = int(meta.get("created_unixtime", int(time.time())))
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise BackupError(
                "E_INTEGRITY",
                f"Invalid local metadata for S3 publication '{prefix}': {exc}",
            ) from exc

        staging = filesystem_space(artifact.payload_path.parent)
        staging.require("S3 backup read-back", staging.allocation(expected_size))

        uploaded_keys: list[str] = []
        readback_path: Optional[Path] = None
        try:
            try:
                self.client.fput_object(
                    self.bucket,
                    payload_key,
                    str(artifact.payload_path),
                )
                uploaded_keys.append(payload_key)
                self.client.fput_object(
                    self.bucket,
                    checksum_key,
                    str(artifact.checksum_path),
                )
                uploaded_keys.append(checksum_key)
            except Exception as exc:
                raise BackupError(
                    "E_STORAGE",
                    f"Failed to upload S3 backup objects under '{prefix}': {exc}",
                ) from exc

            try:
                # Keep the full-payload readback on the staging filesystem.
                with tempfile.NamedTemporaryFile(
                    "wb",
                    dir=artifact.payload_path.parent,
                    prefix=f".{artifact.backup_name}.readback.",
                    delete=False,
                ) as readback_file:
                    readback_path = Path(readback_file.name)
                self.client.fget_object(
                    self.bucket,
                    payload_key,
                    str(readback_path),
                )
                readback_sha, readback_size = file_sha256_and_size(readback_path)
            except Exception as exc:
                raise BackupError(
                    "E_INTEGRITY",
                    f"Failed read-back verification of '{payload_key}': {exc}",
                ) from exc

            if readback_size != expected_size:
                raise BackupError(
                    "E_INTEGRITY",
                    f"Read-back size mismatch for '{payload_key}': "
                    f"expected {expected_size}, got {readback_size}",
                )
            if readback_sha != expected_sha:
                raise BackupError(
                    "E_INTEGRITY",
                    f"Read-back SHA-256 mismatch for '{payload_key}': "
                    f"expected {expected_sha}, got {readback_sha}",
                )

            try:
                readback_path.unlink()
                readback_path = None
            except OSError as exc:
                raise BackupError(
                    "E_STORAGE",
                    f"Failed to remove S3 read-back file '{readback_path}': {exc}",
                ) from exc

            try:
                self.client.fput_object(
                    self.bucket,
                    metadata_key,
                    str(artifact.metadata_path),
                )
                uploaded_keys.append(metadata_key)
            except Exception as exc:
                raise BackupError(
                    "E_STORAGE",
                    f"Failed to publish S3 completion metadata '{metadata_key}': {exc}",
                ) from exc
        except Exception as exc:
            failure = (
                exc
                if isinstance(exc, BackupError)
                else BackupError(
                    "E_STORAGE",
                    f"S3 publication failed under '{prefix}': {exc}",
                )
            )
            cleanup_failures: list[str] = []

            if readback_path is not None and readback_path.exists():
                try:
                    readback_path.unlink()
                except OSError as cleanup_exc:
                    cleanup_failures.append(
                        f"read-back file cleanup failed: {cleanup_exc}"
                    )

            object_cleanup_errors: list[str] = []
            for object_key in reversed(uploaded_keys):
                try:
                    self.client.remove_object(self.bucket, object_key)
                except Exception as cleanup_exc:
                    object_cleanup_errors.append(
                        f"object cleanup failed for '{object_key}': {cleanup_exc}"
                    )

            # An S3 upload can commit an object and still raise before the SDK
            # returns. Discover and remove every residual key owned by this
            # failed, previously-empty prefix rather than trusting the local
            # uploaded_keys journal alone.
            try:
                remaining = list(
                    self.client.list_objects(
                        self.bucket,
                        prefix=prefix,
                        recursive=True,
                    )
                )
                for item in remaining:
                    object_key = getattr(item, "object_name", "")
                    if not object_key.startswith(prefix):
                        object_cleanup_errors.append(
                            f"refused to delete unexpected key '{object_key}'"
                        )
                        continue
                    try:
                        self.client.remove_object(self.bucket, object_key)
                    except Exception as cleanup_exc:
                        object_cleanup_errors.append(
                            f"object cleanup failed for '{object_key}': {cleanup_exc}"
                        )

                residual = list(
                    self.client.list_objects(
                        self.bucket,
                        prefix=prefix,
                        recursive=True,
                    )
                )
                if residual:
                    residual_names = [
                        getattr(item, "object_name", "<unknown>")
                        for item in residual
                    ]
                    cleanup_failures.extend(object_cleanup_errors)
                    cleanup_failures.append(
                        f"objects remain under failed prefix: {residual_names}"
                    )
            except Exception as cleanup_exc:
                cleanup_failures.extend(object_cleanup_errors)
                cleanup_failures.append(
                    f"failed-prefix cleanup or verification failed: {cleanup_exc}"
                )

            if cleanup_failures:
                failure = combine_failures(
                    failure,
                    BackupError(
                        "E_STORAGE",
                        "; ".join(cleanup_failures),
                    ),
                    "E_STORAGE",
                )
            raise failure

        return PublishedArtifact(
            backup_name=artifact.backup_name,
            prefix=prefix,
            encrypted_sha256=expected_sha,
            encrypted_size=expected_size,
            unixtime=unixtime,
        )

    def _list_generations(self, prefix: str) -> dict[str, dict[str, Any]]:
        generations: dict[str, dict[str, Any]] = {}
        try:
            for obj in self.client.list_objects(self.bucket, prefix=prefix, recursive=True):
                key = obj.object_name
                if not isinstance(key, str) or not key.startswith(prefix):
                    raise ValueError(f"unexpected object key {key!r}")
                name, delimiter, filename = key.partition("/")
                if delimiter and (name in generations or is_backup_name(name, self.cluster_name)):
                    generations.setdefault(name, {})[filename] = obj
        except Exception as exc:
            raise BackupError(
                "E_STORAGE",
                f"Failed to list S3 backup objects in '{self.bucket}/{prefix}': {exc}",
            ) from exc
        return generations

    def _backup_metadata(self, key: str) -> tuple[dict[str, Any], bytes]:
        # Replication must publish the same bytes we validated, not reserialize
        # JSON or fetch a second, possibly different version of the object.
        try:
            with self._open_object(key) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8")), raw
        except Exception as exc:
            raise BackupError("E_STORAGE", f"Unreadable metadata in '{key}': {exc}") from exc

    def fetch_latest(
        self,
        work_dir: Path,
        *,
        backup_name: Optional[str] = None,
        check_payload_space: Optional[Callable[[int], None]] = None,
    ) -> ArtifactSet:
        if backup_name is not None:
            validate_backup_name(backup_name, self.cluster_name)
        prefix = f"{backup_name}/" if backup_name is not None else f"galera-{self.cluster_name}-"
        generations = self._list_generations(prefix)
        newest = None
        for name, files in generations.items():
            if not all(filename in files for filename in BACKUP_FILES):
                continue
            key = f"{name}/metadata.json"
            meta, raw = self._backup_metadata(key)
            created = backup_metadata_unixtime(meta, name, self.cluster_name, key)
            if newest is None or (created, name) > newest[:2]:
                newest = created, name, meta, raw

        if newest is None:
            if backup_name is not None:
                raise BackupError("E_STORAGE", f"No complete backup '{backup_name}' in S3 bucket '{self.bucket}'")
            raise BackupError("E_STORAGE", f"No complete backups found in S3 bucket '{self.bucket}' for cluster '{self.cluster_name}'")

        _, chosen, meta, raw = newest
        _, expected_size = payload_expectations(meta, f"{chosen}/metadata.json")
        listed_size = getattr(generations[chosen]["backup.tar.enc"], "size", None)
        if listed_size is not None and listed_size != expected_size:
            raise BackupError(
                "E_INTEGRITY",
                f"Encrypted payload size mismatch: expected {expected_size}, got {listed_size} in '{chosen}'",
            )
        if check_payload_space is not None:
            check_payload_space(expected_size)

        work_dir.mkdir(parents=True, exist_ok=True)
        payload_path, checksum_path, metadata_path = (work_dir / filename for filename in BACKUP_FILES)
        metadata_path.write_bytes(raw)
        self.client.fget_object(self.bucket, f"{chosen}/backup.sha256", str(checksum_path))
        self.client.fget_object(self.bucket, f"{chosen}/backup.tar.enc", str(payload_path))

        return ArtifactSet(chosen, payload_path, checksum_path, metadata_path)

    def _verify_published_payload(
        self,
        name: str,
        payload_obj: Any,
        expected_sha: str,
        expected_size: int,
    ) -> None:
        payload_key = f"{name}/backup.tar.enc"
        listed_size = getattr(payload_obj, "size", None)
        if listed_size is not None and listed_size != expected_size:
            raise BackupError("E_STORAGE", f"Listed payload size mismatch for '{payload_key}'")
        checksum_key = f"{name}/backup.sha256"
        with self._open_object(checksum_key) as resp:
            verify_checksum_sidecar(resp.read(CHECKSUM_READ_LIMIT), expected_sha, checksum_key)

        digest = hashlib.sha256()
        size = 0
        with self._open_object(payload_key) as resp:
            while chunk := resp.read(1024 * 1024):
                size += len(chunk)
                if size > expected_size:
                    break
                digest.update(chunk)
        if size != expected_size or digest.hexdigest() != expected_sha:
            raise BackupError("E_STORAGE", f"Read-back payload size or SHA-256 mismatch for '{payload_key}'")

    def prune(self, now: datetime, retention_days: int) -> int:
        retention_days = validate_retention_days(retention_days)
        generations = self._list_generations(f"galera-{self.cluster_name}-")
        cutoff_ts = (now - timedelta(days=retention_days)).timestamp()
        published: dict[str, int] = {}
        expected: dict[str, tuple[str, int]] = {}
        expired_incomplete: list[str] = []
        failures: list[str] = []

        for name, files in generations.items():
            try:
                if "metadata.json" not in files:
                    # Without completion metadata the prefix is unpublished.
                    # Keep it until even its newest object is old enough.
                    newest = max(obj.last_modified.timestamp() for obj in files.values())
                    if newest < cutoff_ts:
                        expired_incomplete.append(name)
                    continue
                key = f"{name}/metadata.json"
                meta, _ = self._backup_metadata(key)
                created = backup_metadata_unixtime(meta, name, self.cluster_name, key)
                payload = payload_expectations(meta, key)
                if all(filename in files for filename in BACKUP_FILES):
                    expected[name] = payload
                    published[name] = created
                elif created < cutoff_ts:
                    expired_incomplete.append(name)
            except Exception as exc:
                failures.append(f"{name}: {exc}")

        expired = expired_generations_with_survivor(
            published,
            cutoff_ts,
            lambda name: self._verify_published_payload(
                name, generations[name]["backup.tar.enc"], *expected[name]
            ),
            failures,
        )
        deleted_count = 0
        # A generation stops being restorable once its checksum is gone, while
        # metadata.json keeps the original expiry time for a retry after a
        # partial deletion. S3 cannot delete a prefix atomically, so stop at the
        # first failure; independent generations can still expire.
        deletion_order = {"backup.sha256": 0, "backup.tar.enc": 1, "metadata.json": 2}
        for name in expired_incomplete + expired:
            try:
                for filename in sorted(generations[name], key=lambda filename: deletion_order.get(filename, -1)):
                    self.client.remove_object(self.bucket, f"{name}/{filename}")
            except Exception as exc:
                failures.append(f"{name}: failed to delete '{filename}': {exc}")
            else:
                deleted_count += 1

        raise_retention_failures(deleted_count, failures)
        return deleted_count

    # === Znacznik restore drill (patrz storage/artifacts.py) ===
    # Klucz lezy POZA prefiksem `galera-<cluster>-`, ktory skanuja `fetch_latest`
    # i `prune`, wiec retencja go nie usuwa.
    def _drill_marker_key(self) -> str:
        return f"{DRILL_MARKER_S3_PREFIX}/{self.cluster_name}.json"

    def write_drill_marker(self, marker: dict[str, Any]) -> None:
        key = self._drill_marker_key()
        payload = json.dumps(marker, indent=2).encode("utf-8")
        with tempfile.NamedTemporaryFile("wb", suffix=".json", delete=False) as tmp:
            tmp.write(payload)
            tmp_path = Path(tmp.name)
        try:
            self.client.fput_object(
                self.bucket,
                key,
                str(tmp_path),
                content_type="application/json",
            )
        except Exception as exc:
            raise BackupError(
                "E_STORAGE",
                f"Failed to write restore drill marker '{key}': {exc}",
            ) from exc
        finally:
            tmp_path.unlink(missing_ok=True)

    def read_drill_marker(self) -> Optional[dict[str, Any]]:
        key = self._drill_marker_key()
        try:
            return self._get_json(key)
        except Exception as exc:
            # Brak znacznika to normalny stan (klaster bez ani jednego drillu),
            # a nie blad backupu. Rozrozniamy go po nazwie wyjatku SDK, zeby
            # awaria uwierzytelnienia albo sieci NIE udawala pustego znacznika.
            if type(exc).__name__ == "S3Error" and getattr(exc, "code", "") == "NoSuchKey":
                return None
            raise BackupError(
                "E_STORAGE",
                f"Failed to read restore drill marker '{key}': {exc}",
            ) from exc

    def close(self) -> None:
        pass
