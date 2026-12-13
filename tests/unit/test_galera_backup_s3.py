import hashlib
import importlib.util
import io
import json
import sys
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "roles" / "galera_backup" / "files"))

from galera_backup import pipeline  # noqa: E402


class FakeResponse(io.BytesIO):
    """Kontrakt minio: get_object zwraca HTTPResponse z close() i
    release_conn(); fake je liczy, żeby testy mogły wykazać wyciek
    (odpowiedź pobrana, ale niezamknięta)."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.closed_count = 0
        self.released_count = 0

    def close(self):
        self.closed_count += 1
        super().close()

    def release_conn(self):
        self.released_count += 1


class FakeMinioClient:
    def __init__(self, bucket_exists=True):
        self._bucket_exists = bucket_exists
        self.objects: dict[str, bytes] = {}
        self.responses: list[FakeResponse] = []
        # Retencja niedokonczonych publikacji (prefiks bez metadata.json) liczy
        # wiek z `last_modified`, wiec atrapa musi umiec podac inny czas niz
        # "teraz". Klucze bez wpisu zachowuja dotychczasowe zachowanie.
        self.mtimes: dict[str, datetime] = {}

    def bucket_exists(self, bucket_name: str) -> bool:
        return self._bucket_exists

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        results = []
        for key in sorted(self.objects.keys()):
            if not prefix or key.startswith(prefix):
                obj = MagicMock()
                obj.object_name = key
                obj.size = len(self.objects[key])
                obj.last_modified = self.mtimes.get(key, datetime.now(timezone.utc))
                results.append(obj)
        return results

    def get_object(self, bucket_name: str, object_name: str):
        if object_name not in self.objects:
            raise Exception("NoSuchKey")
        data = self.objects[object_name]
        response = FakeResponse(data)
        self.responses.append(response)
        return response

    def fget_object(self, bucket_name: str, object_name: str, file_path: str):
        if object_name not in self.objects:
            raise Exception("NoSuchKey")
        data = self.objects[object_name]
        with open(file_path, "wb") as f:
            f.write(data)

    def put_object(self, bucket_name: str, object_name: str, data, length: int, content_type: str = ""):
        buf = data.read(length)
        self.objects[object_name] = buf

    def fput_object(self, bucket_name: str, object_name: str, file_path: str):
        with open(file_path, "rb") as f:
            self.objects[object_name] = f.read()

    def remove_object(self, bucket_name: str, object_name: str):
        if object_name in self.objects:
            del self.objects[object_name]

    def remove_objects(self, bucket_name: str, delete_object_list):
        for item in delete_object_list:
            name = item.name if hasattr(item, "name") else item
            if name in self.objects:
                del self.objects[name]


class GaleraBackupS3Tests(unittest.TestCase):
    def setUp(self):

        self.client = FakeMinioClient()
        self.backend = pipeline.S3Backend(
            endpoint="192.168.1.47:9000",
            bucket="r10b-galera-backups",
            secure=False,
            access_key="access",
            secret_key="secret",
            cluster_name="claude-r10b",
            client=self.client,
        )

    def _add_generation(self, name, created, *, format_version=1, payload=b"payload"):
        digest = hashlib.sha256(payload).hexdigest()
        self.client.objects[f"{name}/backup.tar.enc"] = payload
        self.client.objects[f"{name}/backup.sha256"] = f"{digest}  backup.tar.enc\n".encode()
        self.client.objects[f"{name}/metadata.json"] = json.dumps(
            {
                "format_version": format_version,
                "cluster_name": self.backend.cluster_name,
                "backup_name": name,
                "created_unixtime": created,
                "encrypted_sha256": digest,
                "encrypted_size_bytes": len(payload),
            }
        ).encode()

    def test_missing_owner_marker_fails_closed(self):
        with self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.preflight()
        self.assertEqual(ctx.exception.code, "E_OWNER_CONFLICT")
        self.assertIn("storage administrator", ctx.exception.public_message)

    def test_owner_marker_matching_is_idempotent(self):
        self.client.objects["galera-backup-owner.json"] = json.dumps(
            {"format_version": 1, "cluster_name": "claude-r10b"}
        ).encode()
        self.backend.preflight()
        self.assertIn("galera-backup-owner.json", self.client.objects)

    def test_owner_marker_rejects_artifact_format_version(self):
        self.client.objects["galera-backup-owner.json"] = json.dumps(
            {"format_version": 2, "cluster_name": "claude-r10b"}
        ).encode()
        with self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.preflight()
        self.assertEqual(ctx.exception.code, "E_OWNER_CONFLICT")

    def test_owner_marker_foreign_fails(self):
        self.client.objects["galera-backup-owner.json"] = json.dumps(
            {"format_version": 1, "cluster_name": "other-cluster"}
        ).encode()
        with self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.preflight()
        self.assertEqual(ctx.exception.code, "E_OWNER_CONFLICT")

    def test_fetch_latest_accepts_v2_metadata(self):
        backup_name = "galera-claude-r10b-20260729-120000"
        self._add_generation(backup_name, 1785240000, format_version=2, payload=b"v2-payload")

        with tempfile.TemporaryDirectory() as td:
            artifact = self.backend.fetch_latest(Path(td))

            self.assertEqual(artifact.backup_name, backup_name)
            self.assertEqual(
                json.loads(artifact.metadata_path.read_text(encoding="utf-8"))["format_version"],
                2,
            )

    def test_fetch_checks_selected_size_before_downloading_and_reuses_metadata(self):
        name = "galera-claude-r10b-20260729-120000"
        payload = b"selected backup contents"
        self._add_generation(name, 1000, payload=payload)
        key = f"{name}/metadata.json"
        original = json.dumps(json.loads(self.client.objects[key]), indent=2).encode() + b"\n"
        self.client.objects[key] = original

        def refuse(size):
            self.assertEqual(size, len(payload))
            raise pipeline.BackupError("E_STORAGE", "insufficient staging")

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(self.client, "get_object", wraps=self.client.get_object) as read,
            patch.object(self.client, "fget_object", wraps=self.client.fget_object) as download,
        ):
            work = Path(td)
            with self.assertRaisesRegex(pipeline.BackupError, "insufficient staging"):
                self.backend.fetch_latest(work, check_payload_space=refuse)
            read.assert_called_once_with(self.backend.bucket, f"{name}/metadata.json")
            download.assert_not_called()
            self.assertEqual(list(work.iterdir()), [])

            read.reset_mock()
            artifact = self.backend.fetch_latest(work)
            self.assertEqual(artifact.payload_path.read_bytes(), payload)
            self.assertEqual(artifact.metadata_path.read_bytes(), original)
            read.assert_called_once_with(self.backend.bucket, f"{name}/metadata.json")
            self.assertNotIn(f"{name}/metadata.json", [call.args[1] for call in download.call_args_list])

    def test_fetch_named_generation_ignores_unreadable_newer_metadata(self):
        older = "galera-claude-r10b-20260701-120000"
        newer = "galera-claude-r10b-20260729-120000"
        self._add_generation(older, 1000, payload=b"requested")
        self._add_generation(newer, 1785240000)
        self.client.objects[f"{newer}/metadata.json"] = b"{not-json"

        with tempfile.TemporaryDirectory() as td, patch.object(
            self.client, "list_objects", wraps=self.client.list_objects
        ) as listing:
            artifact = self.backend.fetch_latest(Path(td), backup_name=older)
            self.assertEqual(artifact.backup_name, older)
            self.assertEqual(artifact.payload_path.read_bytes(), b"requested")
            listing.assert_called_once_with(self.backend.bucket, prefix=f"{older}/", recursive=True)
            with self.assertRaisesRegex(pipeline.BackupError, "Unreadable metadata"):
                self.backend.fetch_latest(Path(td))

    def test_fetch_named_generation_never_falls_back(self):
        chosen = "galera-claude-r10b-20260701-120000"
        newest = "galera-claude-r10b-20260729-120000"
        self._add_generation(newest, 1785240000)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(pipeline.BackupError, f"No complete backup '{chosen}'"):
                self.backend.fetch_latest(Path(td), backup_name=chosen)
            self._add_generation(chosen, 1000)
            self.client.objects[f"{chosen}/backup.sha256/nested"] = self.client.objects.pop(
                f"{chosen}/backup.sha256"
            )
            with self.assertRaisesRegex(pipeline.BackupError, f"No complete backup '{chosen}'"):
                self.backend.fetch_latest(Path(td), backup_name=chosen)
            self._add_generation(chosen, 1000)
            for field, value in (("backup_name", newest), ("cluster_name", "foreign")):
                with self.subTest(field=field):
                    key = f"{chosen}/metadata.json"
                    meta = json.loads(self.client.objects[key])
                    self.client.objects[key] = json.dumps({**meta, field: value}).encode()
                    with self.assertRaisesRegex(pipeline.BackupError, "metadata identity mismatch"):
                        self.backend.fetch_latest(Path(td), backup_name=chosen)
                    self.client.objects[key] = json.dumps(meta).encode()

    def test_fetch_named_rejects_invalid_generation_before_listing(self):
        with tempfile.TemporaryDirectory() as td, patch.object(self.client, "list_objects") as listing:
            for name in (
                "../galera-claude-r10b-20260729-120000",
                "galera-claude-r10b-other-20260729-120000",
                "galera-claude-r10b-20260230-120000",
                "galera-claude-r10b-20260729-120000\n",
                "",
            ):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(pipeline.BackupError, "Invalid backup name"):
                        self.backend.fetch_latest(Path(td), backup_name=name)
            listing.assert_not_called()

    def test_publication_order_and_verification(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            payload_file = td_path / "backup.tar.enc"
            checksum_file = td_path / "backup.sha256"
            metadata_file = td_path / "metadata.json"

            payload_content = b"encrypted-data-payload-12345"
            payload_file.write_bytes(payload_content)

            import hashlib
            sha = hashlib.sha256(payload_content).hexdigest()
            checksum_file.write_text(f"{sha}  backup.tar.enc\n")

            meta = {
                "format_version": 1,
                "cluster_name": "claude-r10b",
                "backup_name": "galera-claude-r10b-20260729-120000",
                "created_at_utc": "2026-07-29T12:00:00Z",
                "created_unixtime": 1785240000,
                "encrypted_sha256": sha,
                "plaintext_sha256": "plain-sha",
                "encrypted_size_bytes": len(payload_content),
                "wsrep_uuid": "uuid-123",
                "wsrep_seqno": "456",
            }
            metadata_file.write_text(json.dumps(meta))

            art = pipeline.ArtifactSet(
                backup_name="galera-claude-r10b-20260729-120000",
                payload_path=payload_file,
                checksum_path=checksum_file,
                metadata_path=metadata_file,
            )

            call_sequence = []
            original_put = self.client.fput_object
            original_get = self.client.fget_object

            def record_fput(bucket, name, path):
                call_sequence.append(("put", name))
                original_put(bucket, name, path)

            def record_fget(bucket, name, path):
                call_sequence.append(("get", name))
                original_get(bucket, name, path)

            self.client.fput_object = record_fput
            self.client.fget_object = record_fget

            self.backend.publish(art)

            prefix = "galera-claude-r10b-20260729-120000/"
            self.assertEqual(
                call_sequence,
                [
                    ("put", f"{prefix}backup.tar.enc"),
                    ("put", f"{prefix}backup.sha256"),
                    ("get", f"{prefix}backup.tar.enc"),
                    ("put", f"{prefix}metadata.json"),
                ],
            )

            original_remote_payload = self.client.objects[
                f"{prefix}backup.tar.enc"
            ]
            payload_file.write_bytes(b"different encrypted payload")
            with self.assertRaises(pipeline.BackupError) as duplicate_ctx:
                self.backend.publish(art)
            self.assertEqual(duplicate_ctx.exception.code, "E_STORAGE")
            self.assertEqual(
                self.client.objects[f"{prefix}backup.tar.enc"],
                original_remote_payload,
            )

    def test_failed_publication_removes_incomplete_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = root / "backup.tar.enc"
            checksum = root / "backup.sha256"
            metadata = root / "metadata.json"
            payload_content = b"encrypted-payload"
            payload.write_bytes(payload_content)

            import hashlib

            digest = hashlib.sha256(payload_content).hexdigest()
            checksum.write_text(
                f"{digest}  backup.tar.enc\n",
                encoding="utf-8",
            )
            backup_name = "galera-claude-r10b-20260729-120001"
            metadata.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "cluster_name": "claude-r10b",
                        "backup_name": backup_name,
                        "created_unixtime": 1785240001,
                        "encrypted_sha256": digest,
                        "encrypted_size_bytes": len(payload_content),
                    }
                ),
                encoding="utf-8",
            )
            artifact = pipeline.ArtifactSet(
                backup_name=backup_name,
                payload_path=payload,
                checksum_path=checksum,
                metadata_path=metadata,
            )

            original_put = self.client.fput_object

            def fail_checksum(bucket, name, path):
                original_put(bucket, name, path)
                if name.endswith("/backup.sha256"):
                    raise OSError("checksum upload interrupted after write")

            self.client.fput_object = fail_checksum
            with self.assertRaises(pipeline.BackupError) as ctx:
                self.backend.publish(artifact)

            self.assertEqual(ctx.exception.code, "E_STORAGE")
            prefix = f"{backup_name}/"
            self.assertEqual(
                [
                    key
                    for key in self.client.objects
                    if key.startswith(prefix)
                ],
                [],
            )

            def refuse_cleanup(bucket, name):
                raise OSError("cleanup denied")

            self.client.remove_object = refuse_cleanup
            with self.assertRaises(pipeline.BackupError) as cleanup_ctx:
                self.backend.publish(artifact)

            self.assertEqual(cleanup_ctx.exception.code, "E_STORAGE")
            self.assertIn(
                "checksum upload interrupted after write",
                cleanup_ctx.exception.public_message,
            )
            self.assertIn("cleanup denied", cleanup_ctx.exception.public_message)

    def _published_artifact(self, root: Path, backup_name: str) -> pipeline.ArtifactSet:
        import hashlib

        payload = root / "backup.tar.enc"
        payload_content = b"encrypted-readback-payload"
        payload.write_bytes(payload_content)
        checksum = root / "backup.sha256"
        digest = hashlib.sha256(payload_content).hexdigest()
        checksum.write_text(f"{digest}  backup.tar.enc\n", encoding="utf-8")
        metadata = root / "metadata.json"
        metadata.write_text(
            json.dumps(
                {
                    "format_version": 1,
                    "cluster_name": "claude-r10b",
                    "backup_name": backup_name,
                    "created_unixtime": 1785240002,
                    "encrypted_sha256": digest,
                    "encrypted_size_bytes": len(payload_content),
                }
            ),
            encoding="utf-8",
        )
        return pipeline.ArtifactSet(
            backup_name=backup_name,
            payload_path=payload,
            checksum_path=checksum,
            metadata_path=metadata,
        )

    def test_publish_checks_readback_capacity_before_upload(self):
        with tempfile.TemporaryDirectory() as td:
            artifact = self._published_artifact(Path(td), "galera-claude-r10b-20260729-120002")
            with patch("os.statvfs", return_value=SimpleNamespace(f_frsize=4096, f_bavail=0)):
                with self.assertRaisesRegex(pipeline.BackupError, "Insufficient free disk space for S3 backup read-back"):
                    self.backend.publish(artifact)
            self.assertFalse(self.client.objects)

    def test_readback_allocates_on_staging_filesystem(self):
        # Read-back calego payloadu MUSI powstac na filesystemie stagingu
        # (obok artefaktu), a nie w domyslnym tempdirze procesu — inaczej
        # publikacja omija przydzial miejsca wymiarowany pod kopie.
        # Obserwacja: realna sciezka przekazana do fget_object.
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)
            artifact = self._published_artifact(
                staging, "galera-claude-r10b-20260729-120002"
            )

            readback_targets = []
            original_fget = self.client.fget_object

            def record_fget(bucket, name, path):
                if name.endswith("/backup.tar.enc"):
                    readback_targets.append(Path(path))
                original_fget(bucket, name, path)

            self.client.fget_object = record_fget
            self.backend.publish(artifact)

            self.assertEqual(len(readback_targets), 1)
            readback_path = readback_targets[0]
            self.assertEqual(readback_path.parent, artifact.payload_path.parent)
            self.assertEqual(readback_path.parent, staging)
            # Udany publish nie zostawia na stagingu zadnych plikow
            # oprocz trzech artefaktow.
            self.assertEqual(
                sorted(path.name for path in staging.iterdir()),
                ["backup.sha256", "backup.tar.enc", "metadata.json"],
            )

    def test_failed_readback_cleans_up_staging_allocation(self):
        # Porazka weryfikacji read-backu tez nie moze zostawic pliku
        # tymczasowego na filesystemie stagingu.
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)
            artifact = self._published_artifact(
                staging, "galera-claude-r10b-20260729-120003"
            )

            readback_targets = []

            def corrupted_readback(bucket, name, path):
                readback_targets.append(Path(path))
                with open(path, "wb") as handle:
                    handle.write(b"tampered-in-transit")

            self.client.fget_object = corrupted_readback
            with self.assertRaises(pipeline.BackupError) as ctx:
                self.backend.publish(artifact)

            self.assertEqual(ctx.exception.code, "E_INTEGRITY")
            self.assertEqual(len(readback_targets), 1)
            self.assertEqual(readback_targets[0].parent, staging)
            self.assertEqual(
                sorted(path.name for path in staging.iterdir()),
                ["backup.sha256", "backup.tar.enc", "metadata.json"],
            )


    def test_retention_prunes_only_own_expired_backups(self):
        old = "galera-claude-r10b-20260701-120000"
        new = "galera-claude-r10b-20260729-120000"
        foreign = "galera-claude-r10b-other-20260701-120000"
        self._add_generation(old, 1000)
        self._add_generation(new, 1785240000)
        self.client.objects[f"{foreign}/metadata.json"] = b"{}"

        now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
        deleted_count = self.backend.prune(now, retention_days=14)

        self.assertEqual(deleted_count, 1)
        self.assertNotIn(f"{old}/metadata.json", self.client.objects)
        self.assertIn(f"{new}/metadata.json", self.client.objects)
        self.assertIn(f"{foreign}/metadata.json", self.client.objects)

    def test_retention_keeps_one_verified_generation_when_all_are_expired(self):
        older = "galera-claude-r10b-20260601-120000"
        newest = "galera-claude-r10b-20260701-120000"
        self._add_generation(older, 1000)
        self._add_generation(newest, 2000)
        now = datetime.fromtimestamp(1785240000, tz=timezone.utc)

        with patch.object(self.client, "get_object", wraps=self.client.get_object) as read:
            self.assertEqual(self.backend.prune(now, retention_days=14), 1)
            payload_keys = [
                call.args[1] for call in read.call_args_list if call.args[1].endswith("/backup.tar.enc")
            ]
            self.assertEqual(payload_keys, [f"{newest}/backup.tar.enc"])
        self.assertFalse(any(key.startswith(f"{older}/") for key in self.client.objects))
        self.assertEqual(len(self.client.objects), 3)
        self.assertEqual(self.backend.prune(now, retention_days=14), 0)
        for response in self.client.responses:
            self.assertEqual((response.closed_count, response.released_count), (1, 1))

    def test_retention_leaves_unverified_generations_when_no_survivor_can_be_proven(self):
        expired = "galera-claude-r10b-20260701-120000"
        fresh = "galera-claude-r10b-20260729-120000"
        self._add_generation(expired, 1000)
        self._add_generation(fresh, 1785240000)
        # A same-size payload with wrong contents and a present, wrong sidecar
        # must not count as survivors, regardless of metadata or listing size.
        self.client.objects[f"{expired}/backup.tar.enc"] = b"corrupt"
        self.client.objects[f"{fresh}/backup.sha256"] = b"0" * 64 + b"  backup.tar.enc\n"
        before = self.client.objects.copy()

        with self.assertRaisesRegex(pipeline.BackupError, "No verified backup survivor") as ctx:
            self.backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
        self.assertIn(expired, ctx.exception.public_message)
        self.assertIn(fresh, ctx.exception.public_message)
        self.assertEqual(self.client.objects, before)

    def test_retention_isolates_unreadable_metadata_and_delete_failure(self):
        malformed = "galera-claude-r10b-20260601-120000"
        unreadable = "galera-claude-r10b-20260602-120000"
        denied = "galera-claude-r10b-20260603-120000"
        expired = "galera-claude-r10b-20260604-120000"
        fresh = "galera-claude-r10b-20260729-120000"
        for name in (malformed, unreadable, denied, expired):
            self._add_generation(name, 1000)
        self._add_generation(fresh, 1785240000)
        self.client.objects[f"{malformed}/metadata.json"] = b"{broken"
        before = self.client.objects.copy()
        get_object = self.client.get_object
        remove_object = self.client.remove_object

        def get(bucket, key):
            if key == f"{unreadable}/metadata.json":
                raise OSError("cannot read metadata")
            return get_object(bucket, key)

        def remove(bucket, key):
            if key == f"{denied}/backup.sha256":
                raise PermissionError("deletion denied")
            return remove_object(bucket, key)

        with patch.object(self.client, "get_object", side_effect=get), patch.object(
            self.client, "remove_object", side_effect=remove
        ), self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
        for message in (malformed, unreadable, denied, "cannot read metadata", "deletion denied", "deleting 1 generation"):
            self.assertIn(message, ctx.exception.public_message)
        self.assertEqual(self.client.objects, {key: body for key, body in before.items() if not key.startswith(f"{expired}/")})

    def test_fetch_latest_ranks_before_validating_payload_metadata(self):
        older = "galera-claude-r10b-20260701-120000"
        newer = "galera-claude-r10b-20260729-120000"
        self._add_generation(older, 1000)
        self._add_generation(newer, 1785240000, payload=b"newest")

        def drop_payload_size(name):
            meta = json.loads(self.client.objects[f"{name}/metadata.json"])
            del meta["encrypted_size_bytes"]
            self.client.objects[f"{name}/metadata.json"] = json.dumps(meta).encode()

        drop_payload_size(older)
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(self.backend.fetch_latest(Path(td)).backup_name, newer)

        # A defective newest generation fails closed instead of restoring an older one.
        drop_payload_size(newer)
        with tempfile.TemporaryDirectory() as td, self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.fetch_latest(Path(td))
        self.assertEqual(ctx.exception.code, "E_STORAGE")

    def test_retention_retries_partial_deletion_from_metadata_expiry(self):
        expired = "galera-claude-r10b-20260601-120000"
        self._add_generation(expired, 1000)
        self._add_generation("galera-claude-r10b-20260729-120000", 1785240000)
        now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
        remove_object = self.client.remove_object

        def deny_payload(bucket, key):
            if key == f"{expired}/backup.tar.enc":
                raise PermissionError("payload deletion denied")
            return remove_object(bucket, key)

        with patch.object(self.client, "remove_object", side_effect=deny_payload), self.assertRaises(pipeline.BackupError):
            self.backend.prune(now, retention_days=14)
        self.assertNotIn(f"{expired}/backup.sha256", self.client.objects)
        self.assertIn(f"{expired}/metadata.json", self.client.objects)

        self.assertEqual(self.backend.prune(now, retention_days=14), 1)
        self.assertFalse(any(key.startswith(f"{expired}/") for key in self.client.objects))

    def test_retention_does_not_delete_when_listing_fails_midstream(self):
        name = "galera-claude-r10b-20260601-120000"
        self._add_generation(name, 1000)
        objects = self.client.list_objects(self.backend.bucket, prefix=f"{name}/")

        def broken_listing(*args, **kwargs):
            yield objects[0]
            raise OSError("listing page unavailable")

        with patch.object(self.client, "list_objects", side_effect=broken_listing), patch.object(
            self.client, "remove_object"
        ) as remove:
            with self.assertRaisesRegex(pipeline.BackupError, "listing page unavailable"):
                self.backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
            remove.assert_not_called()


    def test_retention_prunes_expired_incomplete_prefix_but_spares_inflight(self):
        """Prefiks bez metadata.json byl pomijany NA ZAWSZE i rosl w buckecie.

        Powstaje, gdy proces zginie miedzy wgraniem payloadu a metadanymi
        (SIGKILL, OOM, padniety host). Retencja go nie widziala, bo `prune`
        wymagal metadanych, zeby ustalic wiek. Teraz wiek bierzemy z
        najmlodszego obiektu prefiksu — ale wgrywanie trwajace w tej chwili
        (swieze obiekty) musi przezyc.
        """
        now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
        stale = now - timedelta(days=30)

        abandoned = "galera-claude-r10b-20260601-120000/"
        self.client.objects[f"{abandoned}backup.tar.enc"] = b"orphaned-payload"
        self.client.mtimes[f"{abandoned}backup.tar.enc"] = stale

        inflight = "galera-claude-r10b-20260729-115900/"
        self.client.objects[f"{inflight}backup.tar.enc"] = b"uploading-right-now"
        self.client.mtimes[f"{inflight}backup.tar.enc"] = now

        deleted_count = self.backend.prune(now, retention_days=14)

        self.assertEqual(deleted_count, 1)
        self.assertNotIn(f"{abandoned}backup.tar.enc", self.client.objects)
        self.assertIn(f"{inflight}backup.tar.enc", self.client.objects)

    def test_retention_rejects_non_integer_metadata_timestamp(self):
        name = "galera-claude-r10b-20260701-120000"
        prefix = f"{name}/"
        self._add_generation(name, "1000")

        with self.assertRaises(pipeline.BackupError) as ctx:
            self.backend.prune(
                datetime.fromtimestamp(1785240000, tz=timezone.utc),
                retention_days=14,
            )

        self.assertEqual(ctx.exception.code, "E_STORAGE")
        self.assertIn(f"{prefix}metadata.json", self.client.objects)

    def test_retention_refuses_nonpositive_days_without_deleting(self):
        # Entry point destrukcji musi odmowic ZANIM skasuje cokolwiek:
        # retencja <= 0 (takze jako string) dalaby cutoff w przyszlosci
        # i wykasowala kazda kopie, wlacznie swiezo opublikowanej.
        old = "galera-claude-r10b-20260701-120000"
        prefix_old = f"{old}/"
        self._add_generation(old, 1000)
        del self.client.objects[f"{old}/backup.sha256"]

        now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
        for invalid in (0, -1, "0", "-1"):
            with self.subTest(retention_days=invalid):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    self.backend.prune(now, retention_days=invalid)
                self.assertEqual(ctx.exception.code, "E_CONFIG")
                self.assertIn(
                    f"{prefix_old}metadata.json",
                    self.client.objects,
                    "odrzucenie retencji nie moze kasowac kopii",
                )

        # Poprawna retencja nadal dziala: ta sama kopia, ktora przetrwala
        # odrzucone proby, teraz wygasa zgodnie z umowa.
        self.assertEqual(self.backend.prune(now, retention_days=14), 1)
        self.assertNotIn(f"{prefix_old}metadata.json", self.client.objects)

    def test_fetch_latest_rejects_non_integer_metadata_timestamp(self):
        self._add_generation("galera-claude-r10b-20260701-120000", "1000")

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(pipeline.BackupError) as ctx:
                self.backend.fetch_latest(Path(td))

        self.assertEqual(ctx.exception.code, "E_STORAGE")

    def load_minio_access_key_filters(self):
        plugin_path = (
            Path(__file__).resolve().parents[2]
            / "roles"
            / "galera_backup"
            / "filter_plugins"
            / "minio_access_keys.py"
        )
        self.assertTrue(plugin_path.is_file(), "MinIO access-key filter plugin is missing")
        spec = importlib.util.spec_from_file_location("minio_access_keys", plugin_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.minio_service_account_keys, module.minio_access_keys_named

    def test_minio_service_account_list_extracts_actual_keys(self):
        list_keys, _ = self.load_minio_access_key_filters()
        output = json.dumps(
            {
                "status": "success",
                "user": "rootuser",
                "svcaccs": [
                    {"accessKey": "matching-key-1", "parentUser": "rootuser"},
                    {"accessKey": "other-key", "parentUser": "rootuser"},
                    {"accessKey": "matching-key-1", "parentUser": "rootuser"},
                ],
            }
        )

        self.assertEqual(list_keys(output), ["matching-key-1", "other-key"])

    def test_minio_service_account_list_accepts_null_svcaccs_on_fresh_server(self):
        # Regresja: swieze MinIO zwraca dokladnie ta linie dla principala bez
        # kont serwisowych. Filtr traktowal `null` jak uszkodzone wyjscie i
        # wywalal `cluster-backup-configure` na kazdej nowej instancji.
        list_keys, _ = self.load_minio_access_key_filters()
        output = '{"status":"success","user":"4aqtYG964aX9","stsKeys":null,"svcaccs":null}'

        self.assertEqual(list_keys(output), [])

    def test_minio_service_account_list_rejects_wrong_typed_svcaccs(self):
        # `null` jest legalnym "zero kont", ale wartosc OBECNA i zlego typu
        # oznacza zmiane kontraktu `mc` — cicha akceptacja gubilaby klucze.
        list_keys, _ = self.load_minio_access_key_filters()
        output = json.dumps({"status": "success", "user": "root", "svcaccs": "not-a-list"})

        with self.assertRaises(ValueError):
            list_keys(output)

    def test_minio_service_account_info_selects_keys_by_exact_name(self):
        _, select_keys = self.load_minio_access_key_filters()
        info_outputs = [
            json.dumps(
                {
                    "status": "success",
                    "accessKey": "matching-key-1",
                    "name": "galera-backup-claude-r10b",
                }
            ),
            json.dumps(
                {
                    "status": "success",
                    "accessKey": "other-key",
                    "name": "galera-backup-other",
                }
            ),
            json.dumps(
                {
                    "status": "success",
                    "accessKey": "matching-key-2",
                    "name": "galera-backup-claude-r10b",
                }
            ),
        ]

        self.assertEqual(
            select_keys(info_outputs, "galera-backup-claude-r10b"),
            ["matching-key-1", "matching-key-2"],
        )

    def test_minio_service_account_filter_rejects_malformed_list_output(self):
        list_keys, _ = self.load_minio_access_key_filters()

        with self.assertRaisesRegex(ValueError, "line 1 is not valid JSON"):
            list_keys("not-json")

    def test_minio_service_account_filter_rejects_matching_info_without_key(self):
        _, select_keys = self.load_minio_access_key_filters()
        info_outputs = [
            json.dumps(
                {
                    "status": "success",
                    "name": "galera-backup-claude-r10b",
                }
            )
        ]

        with self.assertRaisesRegex(ValueError, "matching service account has no accessKey"):
            select_keys(info_outputs, "galera-backup-claude-r10b")


class S3ResponseCloseContractTests(unittest.TestCase):
    """Każde get_object MUSI zostać zamknięte i zwolnione do puli.

    Falsyfikacja: usuń `finally` w S3Backend._get_json — test łapie wyciek.
    """

    def test_every_fetch_closes_and_releases(self):
        client = FakeMinioClient()
        client.objects["galera-backup-owner.json"] = json.dumps(
            {"format_version": 1, "cluster_name": "claude-r10b"}
        ).encode()
        backend = pipeline.S3Backend(
            endpoint="192.168.1.47:9000",
            bucket="r10b-galera-backups",
            secure=False,
            access_key="access",
            secret_key="secret",
            cluster_name="claude-r10b",
            client=client,
        )
        backend.preflight()
        self.assertTrue(client.responses, "preflight nie pobrał żadnego obiektu")
        for response in client.responses:
            self.assertEqual(
                response.closed_count, 1,
                "odpowiedź niezamknięta — połączenie wycieka z puli",
            )
            self.assertEqual(
                response.released_count, 1,
                "połączenie niewydane do puli (brak release_conn)",
            )


if __name__ == "__main__":
    unittest.main()
