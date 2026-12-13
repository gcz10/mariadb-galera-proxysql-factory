import os
import json
import hashlib
import sys
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "roles" / "galera_backup" / "files"))

from galera_backup import pipeline  # noqa: E402


class GaleraBackupFilesystemsTests(unittest.TestCase):
    def _add_generation(self, cluster_dir, name, created, *, format_version=1, payload=b"payload"):
        directory = cluster_dir / name
        directory.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(payload).hexdigest()
        (directory / "backup.tar.enc").write_bytes(payload)
        (directory / "backup.sha256").write_text(f"{digest}  backup.tar.enc\n", encoding="utf-8")
        (directory / "metadata.json").write_text(
            json.dumps(
                {
                    "format_version": format_version,
                    "cluster_name": cluster_dir.name,
                    "backup_name": name,
                    "created_unixtime": created,
                    "encrypted_sha256": digest,
                    "encrypted_size_bytes": len(payload),
                }
            ),
            encoding="utf-8",
        )
        return directory

    def test_publish_refuses_insufficient_destination_before_copy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            name = "galera-claude-r10b-20260701-120000"
            mount = root / "mount"
            target = mount / "claude-r10b"
            target.mkdir(parents=True)
            source = self._add_generation(root / "claude-r10b", name, 1000)
            artifact = pipeline.ArtifactSet(
                name, source / "backup.tar.enc", source / "backup.sha256", source / "metadata.json"
            )
            backend = pipeline.FilesystemBackend(mount, "", "claude-r10b")
            with patch("os.statvfs", return_value=SimpleNamespace(f_frsize=4096, f_bavail=0)):
                with self.assertRaisesRegex(pipeline.BackupError, "Insufficient free disk space for filesystem backup publication"):
                    backend.publish(artifact)
            self.assertEqual(list(target.iterdir()), [])
            self.assertEqual(artifact.payload_path.read_bytes(), b"payload")

    def make_fake_findmnt_info(self, target: str, source: str = "/dev/sdb1", fstype: str = "nfs4", majmin: str = "8:17"):
        return {
            "target": target,
            "source": source,
            "fstype": fstype,
            "majmin": majmin,
            "fsroot": "/",
            "options": "rw,relatime",
        }

    def test_rejects_non_mount_point(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td) / "not_a_mount"
            mount_path.mkdir()

            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )

            # Mock check_mount to simulate not a mount point
            with patch.object(backend, "_get_mount_info", side_effect=pipeline.BackupError("E_STORAGE", "Not a mount point")):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
                self.assertEqual(ctx.exception.code, "E_STORAGE")

    def test_rejects_root_filesystem_or_wrong_fstype(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )

            # Case 1: Root filesystem /
            fake_root = self.make_fake_findmnt_info("/", "/dev/sda1", "ext4")
            with patch.object(backend, "_get_mount_info", return_value=fake_root):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
                self.assertEqual(ctx.exception.code, "E_STORAGE")

            # Case 2: Wrong fstype
            fake_ext4 = self.make_fake_findmnt_info(str(mount_path), "/dev/sdb1", "ext4")
            with patch.object(backend, "_get_mount_info", return_value=fake_ext4):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
                self.assertEqual(ctx.exception.code, "E_STORAGE")

    def test_owner_marker_claim_and_foreign_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))

            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                # 1. Empty mount gets owner marker
                backend.preflight()
                owner_file = mount_path / "claude-r10b" / "galera-backup-owner.json"
                self.assertTrue(owner_file.exists())
                owner_data = json.loads(owner_file.read_text())
                self.assertEqual(owner_data["cluster_name"], "claude-r10b")

                # 2. Foreign owner marker fails
                owner_file.write_text(json.dumps({"format_version": 1, "cluster_name": "foreign-cluster"}))
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
                self.assertEqual(ctx.exception.code, "E_OWNER_CONFLICT")

                # 3. Wersja artefaktu nie jest wersja markera ownership.
                owner_file.write_text(json.dumps({"format_version": 2, "cluster_name": "claude-r10b"}))
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
                self.assertEqual(ctx.exception.code, "E_OWNER_CONFLICT")

    def test_fetch_latest_accepts_v2_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mount_path = root / "mount"
            mount_path.mkdir()
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))
            backup_name = "galera-claude-r10b-20260729-120000"

            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                backend.preflight()
                self._add_generation(
                    mount_path / "claude-r10b", backup_name, 1785240000, format_version=2, payload=b"v2-payload"
                )

                artifact = backend.fetch_latest(root / "fetched")

            self.assertEqual(artifact.backup_name, backup_name)
            self.assertEqual(
                json.loads(artifact.metadata_path.read_text(encoding="utf-8"))["format_version"],
                2,
            )

    def test_fetch_latest_ranks_before_validating_payload_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mount_path = root / "mount"
            mount_path.mkdir()
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            cluster_dir = mount_path / "claude-r10b"
            older = "galera-claude-r10b-20260701-120000"
            newer = "galera-claude-r10b-20260729-120000"

            def drop_payload_size(name):
                metadata = cluster_dir / name / "metadata.json"
                meta = json.loads(metadata.read_text(encoding="utf-8"))
                del meta["encrypted_size_bytes"]
                metadata.write_text(json.dumps(meta), encoding="utf-8")

            with patch.object(backend, "_get_mount_info", return_value=self.make_fake_findmnt_info(str(mount_path))):
                backend.preflight()
                self._add_generation(cluster_dir, older, 1000)
                self._add_generation(cluster_dir, newer, 1785240000, payload=b"newest")
                drop_payload_size(older)
                self.assertEqual(backend.fetch_latest(root / "first").backup_name, newer)

                # A defective newest generation fails closed instead of restoring an older one.
                drop_payload_size(newer)
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.fetch_latest(root / "second")
            self.assertEqual(ctx.exception.code, "E_STORAGE")

    def test_preflight_rejects_symlinked_cluster_directory(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td) / "mount"
            elsewhere = mount_path / "elsewhere"
            elsewhere.mkdir(parents=True)
            (mount_path / "claude-r10b").symlink_to(elsewhere)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )

            with patch.object(backend, "_get_mount_info", return_value=self.make_fake_findmnt_info(str(mount_path))):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    backend.preflight()
            self.assertEqual(ctx.exception.code, "E_STORAGE")
            self.assertFalse((elsewhere / "galera-backup-owner.json").exists())

    def test_fetch_named_generation_ignores_unreadable_newer_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            older = "galera-claude-r10b-20260701-120000"
            newer = "galera-claude-r10b-20260729-120000"
            self._add_generation(root / "claude-r10b", older, 1000, payload=b"requested")
            bad = self._add_generation(root / "claude-r10b", newer, 1785240000)
            (bad / "metadata.json").write_text("{not-json", encoding="utf-8")

            with patch.object(Path, "iterdir") as listing:
                fetched = backend.fetch_latest(root / "work", backup_name=older)
                listing.assert_not_called()
            self.assertEqual(fetched.backup_name, older)
            self.assertEqual(fetched.payload_path.read_bytes(), b"requested")
            with self.assertRaisesRegex(pipeline.BackupError, "Unreadable metadata"):
                backend.fetch_latest(root / "work")

    def test_fetch_named_generation_never_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            chosen = "galera-claude-r10b-20260701-120000"
            newest = "galera-claude-r10b-20260729-120000"
            cluster_dir = root / "claude-r10b"
            self._add_generation(cluster_dir, newest, 1785240000)
            with self.assertRaisesRegex(pipeline.BackupError, f"No complete backup '{chosen}'"):
                backend.fetch_latest(root / "work", backup_name=chosen)
            directory = self._add_generation(cluster_dir, chosen, 1000)
            (directory / "backup.sha256").unlink()
            with self.assertRaisesRegex(pipeline.BackupError, f"No complete backup '{chosen}'"):
                backend.fetch_latest(root / "work", backup_name=chosen)
            self._add_generation(cluster_dir, chosen, 1000)
            metadata = directory / "metadata.json"
            original = json.loads(metadata.read_text(encoding="utf-8"))
            for field, value in (("backup_name", newest), ("cluster_name", "foreign")):
                with self.subTest(field=field):
                    metadata.write_text(json.dumps({**original, field: value}), encoding="utf-8")
                    with self.assertRaisesRegex(pipeline.BackupError, "metadata identity mismatch"):
                        backend.fetch_latest(root / "work", backup_name=chosen)

    def test_fetch_named_generation_rejects_invalid_name_before_mount_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            with patch.object(backend, "_verify_mount_identity") as mount:
                for name in (
                    "/galera-claude-r10b-20260729-120000",
                    "galera-claude-r10b-20260729-120000/../other",
                    "galera-claude-r10b-other-20260729-120000",
                    "galera-claude-r10b-20260230-120000",
                ):
                    with self.subTest(name=name):
                        with self.assertRaisesRegex(pipeline.BackupError, "Invalid backup name"):
                            backend.fetch_latest(root / "work", backup_name=name)
                mount.assert_not_called()

    def test_atomic_publication_and_partial_cleanup(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as work_td:
            mount_path = Path(td)
            work_path = Path(work_td)

            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))

            payload_file = work_path / "backup.tar.enc"
            checksum_file = work_path / "backup.sha256"
            metadata_file = work_path / "metadata.json"

            payload_data = b"payload-bytes-999"
            payload_file.write_bytes(payload_data)

            import hashlib
            sha = hashlib.sha256(payload_data).hexdigest()
            checksum_file.write_text(f"{sha}  backup.tar.enc\n")

            meta = {
                "format_version": 1,
                "cluster_name": "claude-r10b",
                "backup_name": "galera-claude-r10b-20260729-120000",
                "created_unixtime": 1785240000,
                "encrypted_sha256": sha,
                "encrypted_size_bytes": len(payload_data),
            }
            metadata_file.write_text(json.dumps(meta))

            art = pipeline.ArtifactSet(
                backup_name="galera-claude-r10b-20260729-120000",
                payload_path=payload_file,
                checksum_path=checksum_file,
                metadata_path=metadata_file,
            )

            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                backend.preflight()
                backend.publish(art)

                final_dir = mount_path / "claude-r10b" / "galera-claude-r10b-20260729-120000"
                self.assertTrue(final_dir.exists())
                self.assertTrue((final_dir / "metadata.json").exists())

                # Partial dir shouldn't exist
                partial_dir = mount_path / "claude-r10b" / ".partial-galera-claude-r10b-20260729-120000"
                self.assertFalse(partial_dir.exists())

                with self.assertRaises(pipeline.BackupError) as duplicate_ctx:
                    backend.publish(art)
                self.assertEqual(duplicate_ctx.exception.code, "E_STORAGE")
                self.assertTrue(final_dir.exists())
                self.assertEqual(
                    (final_dir / "backup.tar.enc").read_bytes(),
                    payload_data,
                )

    def test_retention_scoped_to_cluster(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))

            cluster_dir = mount_path / "claude-r10b"
            cluster_dir.mkdir(parents=True)

            old_dir = self._add_generation(cluster_dir, "galera-claude-r10b-20260701-120000", 1000)
            new_dir = self._add_generation(cluster_dir, "galera-claude-r10b-20260729-120000", 1785240000)
            foreign = self._add_generation(cluster_dir, "galera-claude-r10b-other-20260701-120000", 1000)

            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
                count = backend.prune(now, retention_days=14)
                self.assertEqual(count, 1)
                self.assertFalse(old_dir.exists())
                self.assertTrue(new_dir.exists())
                self.assertTrue(foreign.exists())

    def test_retention_keeps_one_verified_generation_when_all_are_expired(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            cluster = root / "claude-r10b"
            old = self._add_generation(cluster, "galera-claude-r10b-20260601-120000", 1000)
            newest = self._add_generation(cluster, "galera-claude-r10b-20260701-120000", 2000)
            now = datetime.fromtimestamp(1785240000, tz=timezone.utc)

            with patch.object(backend, "_verify_published_payload", wraps=backend._verify_published_payload) as verify:
                self.assertEqual(backend.prune(now, retention_days=14), 1)
                self.assertEqual([call.args[0] for call in verify.call_args_list], [newest.resolve()])
            self.assertFalse(old.exists())
            self.assertEqual(len(list(newest.iterdir())), 3)
            self.assertEqual(backend.prune(now, retention_days=14), 0)

    def test_retention_keeps_expired_survivor_when_fresh_payload_is_empty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            cluster = root / "claude-r10b"
            old = self._add_generation(cluster, "galera-claude-r10b-20260601-120000", 1000)
            survivor = self._add_generation(cluster, "galera-claude-r10b-20260701-120000", 2000)
            fresh = self._add_generation(cluster, "galera-claude-r10b-20260729-120000", 1785240000)
            (fresh / "backup.tar.enc").write_bytes(b"")

            with self.assertRaisesRegex(pipeline.BackupError, "Listed payload size mismatch"):
                backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
            self.assertFalse(old.exists())
            self.assertTrue(survivor.exists())
            self.assertTrue(fresh.exists())

    def test_retention_leaves_generations_when_no_survivor_can_be_proven(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            cluster = root / "claude-r10b"
            old = self._add_generation(cluster, "galera-claude-r10b-20260701-120000", 1000)
            new = self._add_generation(cluster, "galera-claude-r10b-20260729-120000", 1785240000)
            (old / "backup.tar.enc").write_bytes(b"corrupt")  # Same size, different digest.
            (new / "backup.sha256").write_bytes(b"0" * 64 + b"  backup.tar.enc\n")

            with self.assertRaisesRegex(pipeline.BackupError, "No verified backup survivor"):
                backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
            self.assertTrue(old.exists())
            self.assertTrue(new.exists())

    def test_symlinked_payload_is_not_a_complete_generation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            cluster = root / "claude-r10b"
            old = self._add_generation(cluster, "galera-claude-r10b-20260701-120000", 1000)
            new = self._add_generation(cluster, "galera-claude-r10b-20260729-120000", 1785240000)
            (new / "backup.tar.enc").unlink()
            (new / "backup.tar.enc").symlink_to(old / "backup.tar.enc")

            with self.assertRaisesRegex(pipeline.BackupError, "not a regular file"):
                backend.fetch_latest(root / "work", backup_name=new.name)
            with self.assertRaisesRegex(pipeline.BackupError, "not a regular file"):
                backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
            self.assertTrue(old.exists())

    def test_retention_does_not_delete_when_listing_fails_midstream(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backend = pipeline.FilesystemBackend(root, "", "claude-r10b")
            old = self._add_generation(root / "claude-r10b", "galera-claude-r10b-20260701-120000", 1000)

            def broken_listing(_):
                yield old
                raise OSError("mount went away")

            with patch.object(Path, "iterdir", broken_listing), patch.object(pipeline.shutil, "rmtree") as delete:
                with self.assertRaisesRegex(pipeline.BackupError, "mount went away"):
                    backend.prune(datetime.fromtimestamp(1785240000, tz=timezone.utc), retention_days=14)
                delete.assert_not_called()


    def test_retention_prunes_abandoned_partial_dirs_but_spares_operator_data(self):
        """Porzucone `.partial-*` rosly na udziale bez konca.

        RÓZNICA WZGLEDEM S3, ktora kosztowala mnie jeden bledny fix: tutaj
        publikacja jest atomowa (`os.replace` PO zapisaniu metadanych), wiec
        katalog FINALNY bez metadata.json z tej sciezki powstac nie moze —
        gdyby istnial, jest materialem operatora i retencja nie ma prawa go
        ruszyc. Nieusuwalnym smieciem jest za to katalog `.partial-*` po
        procesie zabitym w polowie: sprzatanie przy publikacji trafia tylko w
        katalog o tej samej nazwie, a nazwa niesie znacznik czasu.
        """
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))

            cluster_dir = mount_path / "claude-r10b"
            cluster_dir.mkdir(parents=True)
            now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
            stale_ts = now.timestamp() - 30 * 86400

            abandoned = cluster_dir / ".partial-galera-claude-r10b-20260601-120000"
            abandoned.mkdir()
            payload = abandoned / "backup.tar.enc"
            payload.write_bytes(b"killed-mid-copy")
            os.utime(payload, (stale_ts, stale_ts))
            os.utime(abandoned, (stale_ts, stale_ts))

            inflight = cluster_dir / ".partial-galera-claude-r10b-20260729-115900"
            inflight.mkdir()
            (inflight / "backup.tar.enc").write_bytes(b"copying-right-now")

            operator_dir = cluster_dir / "galera-claude-r10b-manual-copy"
            operator_dir.mkdir()
            keepsake = operator_dir / "notes.txt"
            keepsake.write_text("recznie odlozona kopia", encoding="utf-8")
            os.utime(keepsake, (stale_ts, stale_ts))
            os.utime(operator_dir, (stale_ts, stale_ts))

            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                count = backend.prune(now, retention_days=14)

            self.assertEqual(count, 1)
            self.assertFalse(abandoned.exists())
            self.assertTrue(inflight.exists())
            self.assertTrue(keepsake.exists(), "retencja skasowala material operatora")

    def test_retention_delete_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))
            cluster = mount_path / "claude-r10b"
            old_dir = self._add_generation(cluster, "galera-claude-r10b-20260701-120000", 1000)
            self._add_generation(cluster, "galera-claude-r10b-20260729-120000", 1785240000)

            now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                with patch.object(
                    pipeline.shutil,
                    "rmtree",
                    side_effect=PermissionError("retention deletion denied"),
                ):
                    with self.assertRaises(pipeline.BackupError) as ctx:
                        backend.prune(now, retention_days=14)

            self.assertEqual(ctx.exception.code, "E_STORAGE")
            self.assertTrue(old_dir.exists())

    def test_retention_refuses_nonpositive_days_without_deleting(self):
        # Entry point destrukcji musi odmowic ZANIM skasuje cokolwiek:
        # retencja <= 0 (takze jako string) dalaby cutoff w przyszlosci
        # i wykasowala kazda kopie, wlacznie swiezo opublikowanej.
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            backend = pipeline.FilesystemBackend(
                mount_point=mount_path,
                expected_fstype="nfs4",
                cluster_name="claude-r10b",
            )
            fake_mount = self.make_fake_findmnt_info(str(mount_path))

            old_dir = self._add_generation(
                mount_path / "claude-r10b", "galera-claude-r10b-20260701-120000", 1000
            )
            (old_dir / "backup.sha256").unlink()

            now = datetime.fromtimestamp(1785240000, tz=timezone.utc)
            with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                for invalid in (0, -1, "0", "-1"):
                    with self.subTest(retention_days=invalid):
                        with self.assertRaises(pipeline.BackupError) as ctx:
                            backend.prune(now, retention_days=invalid)
                        self.assertEqual(ctx.exception.code, "E_CONFIG")
                        self.assertTrue(
                            old_dir.exists(),
                            "odrzucenie retencji nie moze kasowac kopii",
                        )

                # Poprawna retencja nadal dziala: ta sama kopia, ktora
                # przetrwala odrzucone proby, teraz wygasa zgodnie z umowa.
                self.assertEqual(backend.prune(now, retention_days=14), 1)
                self.assertFalse(old_dir.exists())


    def test_retention_rejects_non_integer_metadata_timestamp(self):
        for invalid_timestamp in ("1000", True):
            with self.subTest(invalid_timestamp=invalid_timestamp):
                with tempfile.TemporaryDirectory() as td:
                    mount_path = Path(td)
                    backend = pipeline.FilesystemBackend(
                        mount_point=mount_path,
                        expected_fstype="nfs4",
                        cluster_name="claude-r10b",
                    )
                    fake_mount = self.make_fake_findmnt_info(str(mount_path))
                    old_dir = self._add_generation(
                        mount_path / "claude-r10b", "galera-claude-r10b-20260701-120000", invalid_timestamp
                    )

                    with patch.object(backend, "_get_mount_info", return_value=fake_mount):
                        with self.assertRaises(pipeline.BackupError) as ctx:
                            backend.prune(
                                datetime.fromtimestamp(1785240000, tz=timezone.utc),
                                retention_days=14,
                            )

                    self.assertEqual(ctx.exception.code, "E_STORAGE")
                    self.assertTrue(old_dir.exists())
    def test_fetch_latest_rejects_non_integer_metadata_timestamp(self):
        for invalid_timestamp in ("1000", True):
            with self.subTest(invalid_timestamp=invalid_timestamp):
                with tempfile.TemporaryDirectory() as td:
                    mount_path = Path(td)
                    backend = pipeline.FilesystemBackend(
                        mount_point=mount_path,
                        expected_fstype="nfs4",
                        cluster_name="claude-r10b",
                    )
                    self._add_generation(
                        mount_path / "claude-r10b", "galera-claude-r10b-20260701-120000", invalid_timestamp
                    )

                    with self.assertRaises(pipeline.BackupError) as ctx:
                        backend.fetch_latest(Path(td) / "work")

                    self.assertEqual(ctx.exception.code, "E_STORAGE")

class ManagedSMBTests(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.runner = pipeline.CommandRunner(set())

    def _make_smb(self, **kwargs):
        defaults = {
            "source": "//nas/backups",
            "mount_point": "/mnt/smb",
            "options": ["vers=3.1.1", "seal", "nosuid", "nodev", "noexec"],
            "username": "smbuser",
            "password": "smbpassword",
            "domain": None,
            "cluster_name": "claude-r10b",
            "runner": self.runner,
        }
        defaults.update(kwargs)
        return pipeline.SMBBackend(**defaults)

    def test_smb_fetch_refuses_insufficient_space_before_copy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            name = "galera-claude-r10b-20260701-120000"
            smb = self._make_smb(mount_point=root / "mount")
            source = root / "mount" / "claude-r10b" / name
            source.mkdir(parents=True)
            data = b"encrypted payload"
            digest = hashlib.sha256(data).hexdigest()
            (source / "backup.tar.enc").write_bytes(data)
            (source / "backup.sha256").write_text(f"{digest}  backup.tar.enc\n")
            (source / "metadata.json").write_text(json.dumps({
                "format_version": 1, "cluster_name": "claude-r10b",
                "backup_name": name, "created_unixtime": 1000,
                "encrypted_sha256": digest, "encrypted_size_bytes": len(data),
            }))

            def refuse(size):
                self.assertEqual(size, len(data))
                raise pipeline.BackupError("E_STORAGE", "insufficient staging")

            work = root / "work"
            with self.assertRaisesRegex(pipeline.BackupError, "insufficient staging"):
                smb.fetch_latest(work, backup_name=name, check_payload_space=refuse)
            self.assertFalse(work.exists())
            self.assertEqual(smb.fetch_latest(work, backup_name=name).payload_path.read_bytes(), data)

    def test_missing_cifs_module_diagnostic_without_mount(self):
        smb = self._make_smb(domain="DOMAIN")

        with patch.object(smb, "_check_cifs_available", return_value=(False, "6.12.0-211.16.1.el10_2", "6.12.0-211.39.1.el10_2")):
            with patch.object(smb, "_exec_mount") as mock_mount:
                with self.assertRaises(pipeline.BackupError) as ctx:
                    smb.preflight()
                self.assertEqual(ctx.exception.code, "E_CIFS_MODULE")
                self.assertIn("6.12.0-211.16.1.el10_2", ctx.exception.public_message)
                self.assertIn("6.12.0-211.39.1.el10_2", ctx.exception.public_message)
                self.assertEqual(mock_mount.call_count, 0)

    def test_runtime_rejects_noncanonical_smb_option_case(self):
        for options in (
            ["vers=3.1.1", "Seal", "nosuid", "nodev", "noexec"],
            ["VERS=3.1.1", "seal", "nosuid", "nodev", "noexec"],
        ):
            with self.subTest(options=options):
                errors = pipeline.validate_smb_options(options)
                self.assertTrue(errors)
                self.assertIn("lowercase", " ".join(errors))

    def test_runtime_rejects_noncanonical_smb_source_before_mount(self):
        for source in ("//nas/share/", "//nas/share/nested", "//nas", "nas/share"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as td:
                smb = self._make_smb(source=source, mount_point=Path(td) / "managed")
                with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                    with patch.object(smb, "_exec_mount") as mount:
                        with self.assertRaises(pipeline.BackupError) as raised:
                            smb.preflight()
                self.assertIn("exactly one UNC share", raised.exception.public_message)
                mount.assert_not_called()

    def test_credentials_file_and_mount_argv_safety(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            smb = self._make_smb(mount_point=mount_path, domain="MYDOMAIN")

            mounted_cmds = []

            def fake_exec_mount(cmd):
                mounted_cmds.append(cmd)
                mount_options = cmd[cmd.index("-o") + 1].split(",")
                credential_option = next(option for option in mount_options if option.startswith("credentials="))
                credential_path = Path(credential_option.split("=", 1)[1])
                credential_content = credential_path.read_text(encoding="utf-8")
                self.assertIn("username=smbuser\n", credential_content)
                self.assertIn("password=smbpassword\n", credential_content)
                self.assertIn("domain=MYDOMAIN\n", credential_content)
                self.assertEqual(credential_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(credential_path.parent.stat().st_mode & 0o777, 0o700)
                self.assertNotEqual(
                    credential_path.name,
                    f"smb-credentials-claude-r10b-{os.getpid()}.key",
                )
                return (0, "", "")

            fake_mount_info = {
                "target": str(mount_path),
                "source": "//nas/backups",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,seal,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }

            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", side_effect=fake_exec_mount):
                        with patch.object(smb.fs_backend, "_get_mount_info", return_value=fake_mount_info):
                            with patch.object(smb, "_exec_umount", return_value=(0, "", "")):
                                with smb:
                                    smb.preflight()

            self.assertEqual(len(mounted_cmds), 1)
            cmd_str = " ".join(mounted_cmds[0])
            self.assertNotIn("smbpassword", cmd_str)
            self.assertIn("credentials=", cmd_str)
    def test_managed_smb_creates_missing_mount_point_before_mount(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td) / "managed"
            smb = self._make_smb(mount_point=mount_path)

            mount_observations = []
            def fake_exec_mount(cmd):
                mount_observations.append(
                    (mount_path.is_dir(), mount_path.stat().st_mode & 0o777)
                )
                return (0, "", "")

            mount_info = {
                "target": str(mount_path),
                "source": "//nas/backups",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,seal,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }
            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", side_effect=fake_exec_mount):
                        with patch.object(smb.fs_backend, "_get_mount_info", return_value=mount_info):
                            with patch.object(smb, "_exec_umount", return_value=(0, "", "")):
                                smb.preflight()
                                smb.close()

            self.assertEqual(mount_observations, [(True, 0o750)])

    def test_cleanup_credentials_and_umount_on_failure(self):
        smb = self._make_smb()

        cred_file_created = []

        def fake_exec_mount(cmd):
            mount_options = cmd[cmd.index("-o") + 1].split(",")
            credential_option = next(option for option in mount_options if option.startswith("credentials="))
            cred_file_created.append(Path(credential_option.split("=", 1)[1]))
            return (1, "", "Mount failed")

        with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
            with patch.object(smb, "_check_target_not_mounted"):
                with patch.object(smb, "_exec_mount", side_effect=fake_exec_mount):
                    with self.assertRaises(pipeline.BackupError) as ctx:
                        with smb:
                            smb.preflight()
                    self.assertEqual(ctx.exception.code, "E_STORAGE")

        # Credential file should be cleaned up
        for cp in cred_file_created:
            self.assertFalse(os.path.exists(cp))
    def test_missing_mount_cifs_is_reported_as_cifs_unavailable(self):
        smb = self._make_smb()
        probe_result = MagicMock(returncode=0, stdout="6.12.0-test\n", stderr="")

        with patch("shutil.which", return_value=None):
            with patch("subprocess.run", return_value=probe_result):
                available, running_kernel, _ = smb._check_cifs_available()

        self.assertFalse(available)
        self.assertEqual(running_kernel, "6.12.0-test")

    def test_missing_mount_cifs_preflight_names_userspace_remediation(self):
        smb = self._make_smb()
        probe_result = MagicMock(returncode=0, stdout="6.12.0-test\n", stderr="")

        with patch("shutil.which", return_value=None):
            with patch("subprocess.run", return_value=probe_result):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    smb.preflight()

        self.assertEqual(ctx.exception.code, "E_CIFS_MODULE")
        self.assertIn("mount.cifs", ctx.exception.public_message)
        self.assertIn("cifs-utils", ctx.exception.public_message)
        self.assertNotIn("reboot required", ctx.exception.public_message)

    def test_preflight_rejects_wrong_observed_smb_source(self):
        with tempfile.TemporaryDirectory() as td:
            smb = self._make_smb(mount_point=td)
            observed = {
                "target": str(Path(td).resolve()),
                "source": "//other/share",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,seal,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }

            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", return_value=(0, "", "")):
                        with patch.object(smb, "_exec_umount", return_value=(0, "", "")):
                            with patch.object(smb.fs_backend, "_get_mount_info", return_value=observed):
                                with self.assertRaises(pipeline.BackupError) as raised:
                                    with smb:
                                        smb.preflight()

            self.assertEqual(raised.exception.code, "E_STORAGE")
            self.assertIn("source", raised.exception.public_message)
            self.assertFalse((Path(td) / "claude-r10b").exists())

    def test_preflight_normalizes_equivalent_smb_sources(self):
        with tempfile.TemporaryDirectory() as td:
            smb = self._make_smb(source="//NAS/backups", mount_point=td)
            observed = {
                "target": str(Path(td).resolve()),
                "source": "//nas/backups",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,seal,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }
            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", return_value=(0, "", "")):
                        with patch.object(smb, "_exec_umount", return_value=(0, "", "")):
                            with patch.object(smb.fs_backend, "_get_mount_info", return_value=observed):
                                smb.preflight()
                                smb.close()

            self.assertTrue((Path(td) / "claude-r10b" / "galera-backup-owner.json").is_file())


    def test_preflight_rejects_missing_observed_smb_security_option(self):
        with tempfile.TemporaryDirectory() as td:
            smb = self._make_smb(mount_point=td)
            observed = {
                "target": str(Path(td).resolve()),
                "source": "//nas/backups",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }

            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", return_value=(0, "", "")):
                        with patch.object(smb, "_exec_umount", return_value=(0, "", "")):
                            with patch.object(smb.fs_backend, "_get_mount_info", return_value=observed):
                                with self.assertRaises(pipeline.BackupError) as raised:
                                    with smb:
                                        smb.preflight()

            self.assertEqual(raised.exception.code, "E_STORAGE")
            self.assertIn("observed mount options", raised.exception.public_message)
            self.assertFalse((Path(td) / "claude-r10b").exists())

    def test_preflight_preserves_primary_failure_when_unmount_fails(self):
        with tempfile.TemporaryDirectory() as td:
            mount_path = Path(td)
            cluster_dir = mount_path / "claude-r10b"
            cluster_dir.mkdir()
            (cluster_dir / "galera-backup-owner.json").write_text(
                json.dumps({"format_version": 1, "cluster_name": "another-cluster"}),
                encoding="utf-8",
            )
            smb = self._make_smb(mount_point=mount_path)
            observed = {
                "target": str(mount_path.resolve()),
                "source": "//nas/backups",
                "fstype": "cifs",
                "options": "rw,vers=3.1.1,seal,nosuid,nodev,noexec",
                "majmin": "0:42",
                "fsroot": "/",
            }

            with patch.object(smb, "_check_cifs_available", return_value=(True, "6.12", "6.12")):
                with patch.object(smb, "_check_target_not_mounted"):
                    with patch.object(smb, "_exec_mount", return_value=(0, "", "")):
                        with patch.object(smb, "_exec_umount", return_value=(1, "", "target is busy")):
                            with patch.object(smb.fs_backend, "_get_mount_info", return_value=observed):
                                with self.assertRaises(pipeline.BackupError) as raised:
                                    smb.preflight()

            self.assertEqual(raised.exception.code, "E_OWNER_CONFLICT")
            self.assertIn("another cluster", raised.exception.public_message)
            self.assertIn("unmount failed", raised.exception.public_message)
            self.assertIsNone(smb._credentials_file)


    def test_unmount_failure_removes_credentials_and_returns_failure(self):
        with tempfile.TemporaryDirectory() as td:
            smb = self._make_smb(mount_point=td)
            credentials_file = smb._create_credentials_file()
            smb._credentials_file = credentials_file
            smb._is_mounted = True

            with patch.object(smb, "_exec_umount", return_value=(1, "", "target is busy")):
                with self.assertRaises(pipeline.BackupError) as raised:
                    smb.close()

            self.assertEqual(raised.exception.code, "E_STORAGE")
            self.assertIn("unmount", raised.exception.public_message.lower())
            self.assertFalse(credentials_file.exists())
            self.assertIsNone(smb._credentials_file)

    def test_live_probe_round_trip_exercises_backend_contract(self):
        import importlib.util

        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_backends", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = root / "backup.tar.enc"
            checksum = root / "backup.sha256"
            metadata = root / "metadata.json"
            payload.write_bytes(b"non-empty-encrypted-payload")
            payload_sha = hashlib.sha256(payload.read_bytes()).hexdigest()
            checksum.write_text(f"{payload_sha}  backup.tar.enc\n", encoding="utf-8")
            metadata.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "cluster_name": "claude-r10b",
                        "created_unixtime": 1785360000,
                        "encrypted_sha256": payload_sha,
                        "plaintext_sha256": "0" * 64,
                        "encrypted_size_bytes": payload.stat().st_size,
                    }
                ),
                encoding="utf-8",
            )
            artifact = pipeline.ArtifactSet(
                backup_name="galera-claude-r10b-20260729-220000",
                payload_path=payload,
                checksum_path=checksum,
                metadata_path=metadata,
            )
            backend = MagicMock()
            backend.publish.return_value = pipeline.PublishedArtifact(
                backup_name=artifact.backup_name,
                prefix="published",
                encrypted_sha256=payload_sha,
                encrypted_size=payload.stat().st_size,
                unixtime=1785360000,
            )
            backend.fetch_latest.return_value = artifact
            backend.prune.return_value = 0

            result = probe.verify_backend_round_trip(
                backend,
                artifact,
                root / "fetched",
                retention_days=14,
            )

            self.assertEqual(result["backup_name"], artifact.backup_name)
            backend.preflight.assert_called_once_with()
            backend.publish.assert_called_once_with(artifact)
            backend.fetch_latest.assert_called_once_with(root / "fetched")
            backend.prune.assert_called_once()
            prune_args = backend.prune.call_args.args
            self.assertEqual(prune_args[1], 36500)

            tampered_payload = root / "tampered.tar.enc"
            tampered_bytes = bytearray(payload.read_bytes())
            tampered_bytes[0] ^= 1
            tampered_payload.write_bytes(bytes(tampered_bytes))
            backend.fetch_latest.return_value = pipeline.ArtifactSet(
                backup_name=artifact.backup_name,
                payload_path=tampered_payload,
                checksum_path=checksum,
                metadata_path=metadata,
            )
            with self.assertRaisesRegex(RuntimeError, "Fetched encrypted SHA-256"):
                probe.verify_backend_round_trip(
                    backend,
                    artifact,
                    root / "fetched-tampered",
                    retention_days=14,
                )

    def test_live_probe_resolves_restore_connection_from_inventory(self):
        import importlib.util

        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_inventory", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)

        with tempfile.TemporaryDirectory() as td:
            inventory_path = Path(td) / "inventory.yml"
            inventory_path.write_text(
                "all:\n"
                "  vars:\n"
                "    ansible_user: operator\n"
                "    ansible_ssh_private_key_file: keys/cluster\n"
                "  children:\n"
                "    restore:\n"
                "      hosts:\n"
                "        restore-a:\n"
                "          ansible_host: 192.0.2.55\n"
                "          ansible_port: 2222\n",
                encoding="utf-8",
            )

            connection = probe.resolve_remote_connection(
                "dynamic-cluster",
                str(inventory_path),
            )

        self.assertEqual(connection["host"], "192.0.2.55")
        self.assertEqual(connection["port"], 2222)
        self.assertEqual(connection["user"], "operator")
        self.assertEqual(connection["ssh_key"], "keys/cluster")
        self.assertEqual(connection["known_hosts"], str(inventory_path.parent / "known_hosts"))

    def test_probe_cifs_diagnostic_parsing_and_no_mount_verification(self):
        import importlib.util
        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_backends", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        msg = (
            "CIFS kernel module ('cifs.ko') is unavailable for running kernel "
            "6.12.0-211.16.1.el10_2.0.1.x86_64. Installed kernel with CIFS: "
            "6.12.0-211.39.1.el10_2.x86_64. Database host reboot required to boot matching kernel."
        )

        parsed = probe.parse_cifs_diagnostic(msg)
        self.assertEqual(parsed.get("running_kernel"), "6.12.0-211.16.1.el10_2.0.1.x86_64")
        self.assertEqual(parsed.get("installed_kernel"), "6.12.0-211.39.1.el10_2.x86_64")

        mock_backend = MagicMock()
        mock_backend._credentials_file = None
        mock_backend._is_mounted = False
        self.assertTrue(probe.verify_no_mount_performed(mock_backend))

        mock_backend._is_mounted = True
        self.assertFalse(probe.verify_no_mount_performed(mock_backend))

    def test_probe_preflight_exercises_production_error_path(self):
        import importlib.util

        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_preflight", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)

        backend = MagicMock()
        backend._credentials_file = None
        backend._is_mounted = False
        backend._check_cifs_available.return_value = (
            False,
            "6.12.0-running",
            "6.12.0-installed",
        )
        backend.preflight.side_effect = pipeline.BackupError(
            "E_CIFS_MODULE",
            "CIFS kernel module ('cifs.ko') is unavailable for running kernel "
            "6.12.0-running. Installed kernel with CIFS: 6.12.0-installed.",
        )
        fake_mod = MagicMock()
        fake_mod.SMBBackend.return_value = backend
        fake_mod.BackupError = pipeline.BackupError

        with patch.object(probe, "load_installed_runner", return_value=fake_mod):
            ok, details = probe.run_on_node_preflight("claude-r10b")

        self.assertTrue(ok)
        self.assertEqual(details["error_code"], "E_CIFS_MODULE")
        self.assertTrue(details["no_mount_performed"])
        backend.preflight.assert_called_once_with()

    def test_wrong_password_probe_always_closes_backend(self):
        import importlib.util

        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_wrong_password", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            secrets_path = root / "smb.env"
            secrets_path.write_text(
                "GALERA_BACKUP_TEST_SMB_USERNAME=test-user\n"
                "GALERA_BACKUP_TEST_SMB_PASSWORD=test-secret\n",
                encoding="utf-8",
            )
            backend = MagicMock()
            backend._credentials_file = None
            backend._is_mounted = False
            fake_mod = MagicMock()
            fake_mod.SMBBackend.return_value = backend
            fake_mod.BackupError = pipeline.BackupError

            with patch.object(probe, "load_installed_runner", return_value=fake_mod):
                ok, message = probe.run_on_node_full(
                    cluster_name="claude-r10b",
                    mode="wrong-password",
                    source="//nas/share",
                    mount_point=str(root / "mount"),
                    smb_secrets_path=secrets_path,
                )

        self.assertFalse(ok)
        self.assertIn("unexpectedly mounted", message)
        backend.close.assert_called_once_with()

    def test_probe_env_parser_preserves_unmatched_quotes(self):
        import importlib.util

        probe_path = Path(__file__).resolve().parents[1] / "live" / "probe-galera-backup-backends.py"
        spec = importlib.util.spec_from_file_location("probe_galera_backup_env", str(probe_path))
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "secrets.env"
            env_file.write_text(
                'MATCHED="value"\nUNMATCHED="unterminated\n',
                encoding="utf-8",
            )
            parsed = probe.read_env_file(env_file)

        self.assertEqual(parsed["MATCHED"], "value")
        self.assertEqual(parsed["UNMATCHED"], '"unterminated')
if __name__ == "__main__":
    unittest.main()
