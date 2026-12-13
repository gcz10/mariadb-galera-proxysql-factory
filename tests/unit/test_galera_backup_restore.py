import hashlib
import json
import os
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "roles" / "galera_backup" / "files"))

from galera_backup import pipeline, restore  # noqa: E402
from galera_backup.crypto import FORMAT_VERSION, encrypt_payload  # noqa: E402
from galera_backup.storage.filesystem import FilesystemBackend  # noqa: E402


class GaleraBackupRestoreTests(unittest.TestCase):
    def test_restore_missing_confirm_fails(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.json"
            env_path = td_path / "secrets.env"

            cfg_data = {
                "format_version": 1,
                "cluster_name": "claude-r10b",
                "metric_cluster_label": "r10b-galera",
                "local_role": "restore",
                "scheduler_system_hostname": "gnode4",
                "galera_nodes_expected": 3,
                "mariadb_version": "11.4.12",
                "retention_days": 14,
                "flow_control_threshold_ns": 1000000000,
                "backend": {"type": "s3", "endpoint": "192.168.1.47:9000", "bucket": "r10b-galera-backups", "secure": False},
                "paths": {
                    "install_root": str(td_path),
                    "cluster_dir": str(td_path / "clusters" / "claude-r10b"),
                    "staging_root": str(td_path / "staging"),
                    "datadir": str(td_path / "datadir"),
                    "socket": str(td_path / "mysql.sock"),
                    "metric_file": str(td_path / "metrics.prom"),
                },
            }
            cfg_path.write_text(json.dumps(cfg_data))
            env_path.write_text('GALERA_BACKUP_ENCRYPTION_KEY="key"\nGALERA_BACKUP_S3_ACCESS_KEY="a"\nGALERA_BACKUP_S3_SECRET_KEY="s"\n')
            os.chmod(env_path, 0o600)

            with patch("socket.gethostname", return_value="rnode1"):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    pipeline.run_restore(config_path=cfg_path, secrets_path=env_path, cluster_name="claude-r10b", confirm=False)
                self.assertEqual(ctx.exception.code, "E_RESTORE_CONFIRM")

    def test_restore_role_or_hostname_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.json"
            env_path = td_path / "secrets.env"

            # Case A: local_role is scheduler instead of restore
            cfg_data = {
                "format_version": 1,
                "cluster_name": "claude-r10b",
                "metric_cluster_label": "r10b-galera",
                "local_role": "scheduler",
                "scheduler_system_hostname": "gnode4",
                "galera_nodes_expected": 3,
                "mariadb_version": "11.4.12",
                "retention_days": 14,
                "flow_control_threshold_ns": 1000000000,
                "backend": {"type": "s3", "endpoint": "192.168.1.47:9000", "bucket": "r10b-galera-backups", "secure": False},
                "paths": {
                    "install_root": str(td_path),
                    "cluster_dir": str(td_path / "clusters" / "claude-r10b"),
                    "staging_root": str(td_path / "staging"),
                    "datadir": str(td_path / "datadir"),
                    "socket": str(td_path / "mysql.sock"),
                    "metric_file": str(td_path / "metrics.prom"),
                },
            }
            cfg_path.write_text(json.dumps(cfg_data))
            env_path.write_text('GALERA_BACKUP_ENCRYPTION_KEY="key"\nGALERA_BACKUP_S3_ACCESS_KEY="a"\nGALERA_BACKUP_S3_SECRET_KEY="s"\n')
            os.chmod(env_path, 0o600)

            with patch("socket.gethostname", return_value="rnode1"):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    pipeline.run_restore(config_path=cfg_path, secrets_path=env_path, cluster_name="claude-r10b", confirm=True)
                self.assertEqual(ctx.exception.code, "E_RESTORE_CONFIRM")

            # Case B: hostname matches scheduler host gnode4
            cfg_data["local_role"] = "restore"
            cfg_path.write_text(json.dumps(cfg_data))
            with patch("socket.gethostname", return_value="gnode4"):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    pipeline.run_restore(config_path=cfg_path, secrets_path=env_path, cluster_name="claude-r10b", confirm=True)
                self.assertEqual(ctx.exception.code, "E_RESTORE_CONFIRM")

            # Case C: a concurrent restore is rejected before backend mutation
            with patch("socket.gethostname", return_value="rnode1"):
                with patch.object(
                    pipeline.LockManager,
                    "acquire",
                    side_effect=pipeline.BackupError("E_LOCKED", "already running"),
                ):
                    with self.assertRaises(pipeline.BackupError) as ctx:
                        pipeline.run_restore(
                            config_path=cfg_path,
                            secrets_path=env_path,
                            cluster_name="claude-r10b",
                            confirm=True,
                        )
            self.assertEqual(ctx.exception.code, "E_LOCKED")
            state = json.loads(
                (Path(cfg_data["paths"]["cluster_dir"]) / "state.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(state["last_run"]["command"], "restore")
            self.assertEqual(state["last_run"]["status"], "locked")

    def test_restore_preflight_failure_is_recorded_and_backend_is_closed(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cluster_dir = td_path / "clusters" / "claude-r10b"
            cfg_path = td_path / "config.json"
            env_path = td_path / "secrets.env"
            cfg_path.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "cluster_name": "claude-r10b",
                        "metric_cluster_label": "r10b-galera",
                        "local_role": "restore",
                        "scheduler_system_hostname": "gnode4",
                        "galera_nodes_expected": 3,
                        "mariadb_version": "11.4.12",
                        "retention_days": 14,
                        "flow_control_threshold_ns": 1000000000,
                        "backend": {
                            "type": "s3",
                            "endpoint": "192.168.1.47:9000",
                            "bucket": "r10b-galera-backups",
                            "secure": False,
                        },
                        "paths": {
                            "install_root": str(td_path),
                            "cluster_dir": str(cluster_dir),
                            "staging_root": str(td_path / "staging"),
                            "datadir": str(td_path / "datadir"),
                            "socket": str(td_path / "mysql.sock"),
                            "metric_file": str(td_path / "metrics.prom"),
                        },
                    }
                ),
                encoding="utf-8",
            )
            env_path.write_text(
                'GALERA_BACKUP_ENCRYPTION_KEY="encryption_fixture_value"\n'
                'GALERA_BACKUP_S3_ACCESS_KEY="access_fixture_value"\n'
                'GALERA_BACKUP_S3_SECRET_KEY="secret_fixture_value"\n',
                encoding="utf-8",
            )
            os.chmod(env_path, 0o600)

            backend = MagicMock()
            backend.preflight.side_effect = pipeline.BackupError(
                "E_OWNER_CONFLICT",
                "Backend belongs to another cluster",
            )
            with patch("socket.gethostname", return_value="rnode1"):
                with patch.object(restore, "get_storage_backend", return_value=backend), \
                        patch.object(restore.time, "monotonic", side_effect=[10.0, 12.5]):
                    with self.assertRaises(pipeline.BackupError):
                        pipeline.run_restore(
                            config_path=cfg_path,
                            secrets_path=env_path,
                            cluster_name="claude-r10b",
                            confirm=True,
                        )

            backend.close.assert_called()
            state = json.loads((cluster_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["last_failure"]["command"], "restore")
            self.assertEqual(state["last_failure"]["error_code"], "E_OWNER_CONFLICT")
            metrics = (td_path / "galera_restore-claude-r10b.prom").read_text()
            duration_line = next(
                line for line in metrics.splitlines()
                if line.startswith("galera_restore_last_duration_seconds{")
            )
            self.assertEqual(float(duration_line.rsplit(" ", 1)[1]), 2.5)

            backend.close.side_effect = pipeline.BackupError(
                "E_STORAGE",
                "SMB cleanup failed: unmount failed",
            )
            with patch("socket.gethostname", return_value="rnode1"):
                with patch.object(restore, "get_storage_backend", return_value=backend):
                    with self.assertRaises(pipeline.BackupError) as cleanup_ctx:
                        pipeline.run_restore(
                            config_path=cfg_path,
                            secrets_path=env_path,
                            cluster_name="claude-r10b",
                            confirm=True,
                        )
            self.assertEqual(cleanup_ctx.exception.code, "E_OWNER_CONFLICT")
            self.assertIn("another cluster", cleanup_ctx.exception.public_message)
            self.assertIn("unmount failed", cleanup_ctx.exception.public_message)
            state = json.loads((cluster_dir / "state.json").read_text(encoding="utf-8"))
            self.assertIn("unmount failed", state["last_failure"]["error_message"])
            self.assertIn("another cluster", state["last_failure"]["error_message"])

    def test_restore_refuses_low_capacity_without_destroying_existing_datadir(self):
        for case, message in (
            ("download", "restore download and decryption"),
            ("decrypt", "restore decryption"),
            ("shared", "restore extraction and copy-back on shared staging/target filesystem"),
            ("separate", "restore copy-back"),
            ("copy-back", "restore copy-back"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                cluster = "claude-r10b"
                generation = f"galera-{cluster}-20260701-020000"
                key = "fixture-encryption-key"
                mount = root / "storage"
                datadir = root / "datadir"
                staging = root / "staging"
                datadir.mkdir()
                old_data = datadir / "ibdata1"
                old_data.write_bytes(b"old datadir")
                config = root / "config.json"
                config.write_text(json.dumps({
                    "format_version": 1, "cluster_name": cluster, "local_role": "restore",
                    "paths": {
                        "install_root": str(root), "cluster_dir": str(root / "state"),
                        "datadir": str(datadir), "staging_root": str(staging),
                        "socket": str(root / "db.sock"), "metric_file": str(root / "unused.prom"),
                    },
                    "backend": {"type": "filesystem", "mount_point": str(mount)},
                }))
                secrets = root / "secrets.env"
                secrets.write_text(f'GALERA_BACKUP_ENCRYPTION_KEY="{key}"\n')
                secrets.chmod(0o600)
                chosen = mount / cluster / generation
                chosen.mkdir(parents=True)
                plaintext = root / "backup.tar"
                table = root / "table.ibd"
                table.write_bytes(b"\0" * (256 * 1024))
                # Compressed legacy-style archives can have an extracted footprint
                # much larger than the encrypted payload or the decrypted tar.
                with tarfile.open(plaintext, "w:gz") as archive:
                    archive.add(table, arcname=table.name)
                payload = chosen / "backup.tar.enc"
                encrypt_payload(plaintext, payload, key)
                encrypted_sha = hashlib.sha256(payload.read_bytes()).hexdigest()
                (chosen / "backup.sha256").write_text(f"{encrypted_sha}  backup.tar.enc\n")
                (chosen / "metadata.json").write_text(json.dumps({
                    "cluster_name": cluster, "backup_name": generation, "created_unixtime": 1000,
                    "format_version": FORMAT_VERSION,
                    "encrypted_sha256": encrypted_sha, "encrypted_size_bytes": payload.stat().st_size,
                    "plaintext_sha256": hashlib.sha256(plaintext.read_bytes()).hexdigest(),
                }))

                def capacity(path):
                    free_kib = 1024
                    if case == "download":
                        free_kib = 0
                    elif case == "decrypt" and (path / "backup.tar.enc").exists():
                        free_kib = 0
                    elif case == "shared":
                        # Enough for either 256 KiB copy alone, but not both.
                        free_kib = 350
                    elif path == datadir:
                        if case == "separate" or (
                            case == "copy-back" and any(staging.glob("*/extracted/table.ibd"))
                        ):
                            free_kib = 32
                    return SimpleNamespace(f_frsize=4096, f_bavail=free_kib // 4)

                real_space = restore.filesystem_space

                def separate_target(path):
                    space = real_space(path)
                    return replace(space, device=space.device + 1) if path == datadir else space

                with (
                    patch.object(FilesystemBackend, "_get_mount_info", return_value={"target": str(mount)}),
                    patch("os.statvfs", side_effect=capacity),
                    patch.object(restore, "filesystem_space", side_effect=separate_target if case == "separate" else real_space),
                    patch.object(restore.shutil, "copy2", wraps=restore.shutil.copy2) as copy_file,
                    patch.object(restore, "decrypt_payload", wraps=restore.decrypt_payload) as decrypt,
                    patch.object(restore, "CommandRunner") as commands,
                ):
                    with self.assertRaisesRegex(pipeline.BackupError, message) as ctx:
                        pipeline.run_restore(config, secrets, cluster, True, backup_name=generation)
                    self.assertEqual(ctx.exception.code, "E_STORAGE")
                if case == "download":
                    copy_file.assert_not_called()
                if case in ("download", "decrypt"):
                    decrypt.assert_not_called()
                commands.return_value.run.assert_not_called()
                self.assertEqual(old_data.read_bytes(), b"old datadir")
                self.assertEqual(list(staging.iterdir()), [])

    def test_selected_restore_ignores_unreadable_newest_and_preserves_drill_evidence(self):
        cluster = "claude-r10b"
        generation = f"galera-{cluster}-20260701-020000"
        key = "fixture-encryption-key"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            paths = {
                "install_root": root, "cluster_dir": root / "runner",
                "datadir": root / "datadir", "staging_root": root / "staging",
                "socket": root / "db.sock", "metric_file": root / "unused.prom",
            }
            cfg = root / "config.json"
            cfg.write_text(json.dumps({
                "format_version": 1, "cluster_name": cluster, "local_role": "restore",
                "paths": {name: str(value) for name, value in paths.items()},
                "backend": {"type": "filesystem", "mount_point": str(root / "storage")},
            }))
            secrets = root / "secrets.env"
            secrets.write_text(f'GALERA_BACKUP_ENCRYPTION_KEY="{key}"\n')
            secrets.chmod(0o600)
            paths["socket"].touch()
            paths["cluster_dir"].mkdir()
            state = paths["cluster_dir"] / "state.json"
            state.write_text('{"last_success":{"command":"restore","unixtime":123}}\n')
            prior_state = state.read_bytes()

            mount = root / "storage"
            chosen = mount / cluster / generation
            chosen.mkdir(parents=True)
            plaintext = root / "backup.tar"
            sample = root / "table.ibd"
            sample.write_bytes(b"older data")
            with tarfile.open(plaintext, "w") as archive:
                archive.add(sample, arcname=sample.name)
            payload = chosen / "backup.tar.enc"
            encrypt_payload(plaintext, payload, key)
            encrypted_sha = hashlib.sha256(payload.read_bytes()).hexdigest()
            (chosen / "backup.sha256").write_text(f"{encrypted_sha}  backup.tar.enc\n")
            (chosen / "metadata.json").write_text(json.dumps({
                "cluster_name": cluster, "backup_name": generation, "created_unixtime": 1000,
                "format_version": FORMAT_VERSION,
                "encrypted_sha256": encrypted_sha, "encrypted_size_bytes": payload.stat().st_size,
                "plaintext_sha256": hashlib.sha256(plaintext.read_bytes()).hexdigest(),
            }))
            unreadable = mount / cluster / f"galera-{cluster}-20260702-020000"
            unreadable.mkdir()
            for name in ("backup.tar.enc", "backup.sha256", "metadata.json"):
                (unreadable / name).write_bytes(b"not readable as a backup")

            # Mount identity and MariaDB are external; storage selection, cipher,
            # checksums and tar extraction all use the real runner.
            with patch.object(FilesystemBackend, "_get_mount_info", return_value={"target": str(mount)}), \
                    patch.object(restore, "CommandRunner") as command_runner, \
                    patch.object(restore.os, "geteuid", return_value=1000), \
                    patch.object(restore.subprocess, "Popen"), \
                    patch.object(restore, "stop_standalone_server"), \
                    patch.object(restore, "verify_restored_database", return_value=(1, 1, 1)):
                def run_db(argv):
                    if "--copy-back" in argv:
                        extracted = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--target-dir=")))
                        (paths["datadir"] / sample.name).write_bytes((extracted / sample.name).read_bytes())
                    return 0, "", ""

                command_runner.return_value.run.side_effect = run_db
                pipeline.run_restore(cfg, secrets, cluster, True, backup_name=generation)
                self.assertEqual((paths["datadir"] / sample.name).read_bytes(), b"older data")
                self.assertEqual(state.read_bytes(), prior_state)
                self.assertFalse((mount / cluster / "drill-state.json").exists())
                self.assertFalse((root / f"galera_restore-{cluster}.prom").exists())

                payload.write_bytes(b"damaged selected generation")
                with self.assertRaisesRegex(pipeline.BackupError, "Encrypted payload size mismatch"):
                    pipeline.run_restore(cfg, secrets, cluster, True, backup_name=generation)
                self.assertEqual((paths["datadir"] / sample.name).read_bytes(), b"older data")
                self.assertEqual(state.read_bytes(), prior_state)

    def test_tar_member_safety_validation(self):
        # Validate member check logic
        member_safe = MagicMock()
        member_safe.name = "var/lib/mysql/ibdata1"
        member_safe.isreg.return_value = True
        member_safe.isdir.return_value = False
        member_safe.issym.return_value = False
        member_safe.islnk.return_value = False
        member_safe.isfifo.return_value = False
        member_safe.ischr.return_value = False
        member_safe.isblk.return_value = False

        self.assertTrue(pipeline.is_safe_tar_member(member_safe))

        # Unsafe cases
        unsafe_names = ["/etc/passwd", "../etc/shadow", "foo/../../bar"]
        for name in unsafe_names:
            m = MagicMock()
            m.name = name
            m.isreg.return_value = True
            m.isdir.return_value = False
            m.issym.return_value = False
            m.islnk.return_value = False
            self.assertFalse(pipeline.is_safe_tar_member(m))

        # Symlink/FIFO unsafe
        m_sym = MagicMock()
        m_sym.name = "symlink_file"
        m_sym.isreg.return_value = False
        m_sym.isdir.return_value = False
        m_sym.issym.return_value = True
        self.assertFalse(pipeline.is_safe_tar_member(m_sym))

    def test_mariadb_version_compatibility(self):
        # Equal version is compatible
        self.assertTrue(pipeline.is_mariadb_version_compatible("11.4.12", "11.4.12"))
        # Older backup version is compatible
        self.assertTrue(pipeline.is_mariadb_version_compatible("10.6.18", "11.4.12"))
        # Newer backup version is incompatible
        self.assertFalse(pipeline.is_mariadb_version_compatible("11.5.1", "11.4.12"))
        # Malformed or incomplete versions must fail closed.
        self.assertFalse(pipeline.is_mariadb_version_compatible("not-a-version", "11.4.12"))
        self.assertFalse(pipeline.is_mariadb_version_compatible("11", "11.4.12"))
        self.assertFalse(pipeline.is_mariadb_version_compatible("11.4.12", "invalid"))


    def test_restore_verification_accepts_empty_tables_after_full_schema_check(self):
        runner = MagicMock()
        runner.run.side_effect = [
            (0, "all tables OK", ""),
            (0, "mysql\ninformation_schema\napp\n", ""),
            (0, "empty_table\n", ""),
            (0, "0\n", ""),
        ]

        result = pipeline.verify_restored_database(Path("/run/mariadb.sock"), runner)

        self.assertEqual(result, (1, 1, 0))
        self.assertIn("--all-databases", runner.run.call_args_list[0].args[0])

    def test_restore_verification_fails_when_full_schema_check_fails(self):
        runner = MagicMock()
        runner.run.return_value = (1, "", "table corruption")

        with self.assertRaises(pipeline.BackupError) as ctx:
            pipeline.verify_restored_database(Path("/run/mariadb.sock"), runner)

        self.assertEqual(ctx.exception.code, "E_INTEGRITY")
        self.assertIn("table corruption", ctx.exception.public_message)

    def test_clear_datadir_delete_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            datadir = Path(td) / "mysql"
            blocked_directory = datadir / "blocked"
            blocked_directory.mkdir(parents=True)
            (blocked_directory / "ibdata").write_text("data", encoding="utf-8")
            # Znacznik na POZIOMIE datadir: bez niego katalog nie przechodzi
            # bramki "to naprawde datadir" i test konczylby sie tym samym kodem
            # bledu, nie dotykajac wcale sciezki kasowania.
            (datadir / "ibdata1").write_text("data", encoding="utf-8")

            with patch.object(
                pipeline.shutil,
                "rmtree",
                side_effect=PermissionError("deletion denied"),
            ):
                with self.assertRaises(pipeline.BackupError) as ctx:
                    pipeline.clear_datadir(datadir)

            self.assertEqual(ctx.exception.code, "E_INTEGRITY")
            self.assertIn("Failed to clear datadir entry", ctx.exception.public_message)
            self.assertTrue(blocked_directory.exists())

    def test_clear_datadir_refuses_system_directory_one_level_deep(self):
        """`/var/lib` przechodzilo: lista chronila tylko DOKLADNE korzenie."""
        with tempfile.TemporaryDirectory() as td:
            system_like = Path(td) / "var" / "lib"
            (system_like / "rpm").mkdir(parents=True)
            (system_like / "rpm" / "Packages").write_text("db", encoding="utf-8")

            with self.assertRaises(pipeline.BackupError) as ctx:
                pipeline.clear_datadir(system_like)

            self.assertEqual(ctx.exception.code, "E_INTEGRITY")
            self.assertTrue((system_like / "rpm" / "Packages").exists())

    def test_clear_datadir_refuses_ancestor_of_protected_root(self):
        with self.assertRaises(pipeline.BackupError) as ctx:
            pipeline.clear_datadir(Path("/"))
        self.assertEqual(ctx.exception.code, "E_INTEGRITY")

    def test_clear_datadir_accepts_real_datadir_and_empty_dir(self):
        with tempfile.TemporaryDirectory() as td:
            datadir = Path(td) / "srv" / "mysql"
            (datadir / "mysql").mkdir(parents=True)
            (datadir / "ibdata1").write_text("x", encoding="utf-8")

            pipeline.clear_datadir(datadir)
            self.assertEqual(list(datadir.iterdir()), [])

            empty = Path(td) / "srv" / "empty"
            empty.mkdir()
            pipeline.clear_datadir(empty)
            self.assertTrue(empty.is_dir())

    # Regression: a restore drill hung for 50 minutes because the teardown asked
    # `mariadb-admin shutdown` to stop the mariadbd this process owns. That client
    # waits for the server PID to leave the process table, while the PID stays
    # <defunct> precisely because the runner is blocked on the client — only the
    # runner can reap it. The teardown must therefore signal and reap directly.
    def test_standalone_teardown_signals_and_reaps_without_external_client(self):
        events = MagicMock()
        server_proc = MagicMock()
        server_proc.poll.return_value = None
        server_proc.wait.return_value = 0

        pipeline.stop_standalone_server(server_proc, events)

        server_proc.terminate.assert_called_once_with()
        server_proc.wait.assert_called_once_with(timeout=60)
        server_proc.kill.assert_not_called()
        events.emit.assert_not_called()

    def test_standalone_teardown_reaps_already_exited_server_without_signalling(self):
        events = MagicMock()
        server_proc = MagicMock()
        server_proc.poll.return_value = 0
        server_proc.wait.return_value = 0

        pipeline.stop_standalone_server(server_proc, events)

        server_proc.terminate.assert_not_called()
        server_proc.wait.assert_called_once_with(timeout=60)
        events.emit.assert_not_called()

    def test_standalone_teardown_kills_and_records_when_sigterm_ignored(self):
        events = MagicMock()
        server_proc = MagicMock()
        server_proc.poll.return_value = None
        server_proc.wait.side_effect = [
            pipeline.subprocess.TimeoutExpired(cmd="mariadbd", timeout=60),
            -9,
        ]

        pipeline.stop_standalone_server(server_proc, events)

        server_proc.terminate.assert_called_once_with()
        server_proc.kill.assert_called_once_with()
        emitted = [call.args[0] for call in events.emit.call_args_list]
        self.assertEqual(emitted, ["restore.shutdown_failure"])

    def test_standalone_teardown_records_nonzero_exit_without_raising(self):
        events = MagicMock()
        server_proc = MagicMock()
        server_proc.poll.return_value = None
        server_proc.wait.return_value = 3

        pipeline.stop_standalone_server(server_proc, events)

        events.emit.assert_called_once()
        self.assertEqual(events.emit.call_args.args[0], "restore.shutdown_failure")
        self.assertIn("exit 3", events.emit.call_args.args[1]["message"])

if __name__ == "__main__":
    unittest.main()
