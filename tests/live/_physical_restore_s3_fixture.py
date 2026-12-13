"""Container-side fixture for probe-physical-restore-s3-tls.py; not an operator CLI."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from galera_backup.common import get_storage_backend
from galera_backup.config import load_run_config, load_secrets
from galera_backup.crypto import ENCRYPTION_METHOD_V3, FORMAT_VERSION, encrypt_payload
from galera_backup.fsutil import file_sha256_and_size
from galera_backup.storage.artifacts import ArtifactSet

FIXTURE = Path("/fixture")
SCRATCH = Path("/scratch")
ROWS = 1005
SEED = """\
CREATE DATABASE restore_proof;
USE restore_proof;
CREATE TABLE accounts (id INT PRIMARY KEY, label VARCHAR(50) NOT NULL) ENGINE=InnoDB;
INSERT INTO accounts VALUES (1,'alpha'),(2,'beta'),(3,'gamma'),(4,'delta'),(5,'epsilon');
CREATE TABLE ledger (
    id INT PRIMARY KEY, account_id INT NOT NULL, cents INT NOT NULL, memo VARCHAR(255),
    FOREIGN KEY (account_id) REFERENCES accounts(id)
) ENGINE=InnoDB;
INSERT INTO ledger SELECT seq, 1 + MOD(seq,5), seq * 17,
    IF(MOD(seq,17)=0,NULL,CONCAT('payment_',seq)) FROM seq_1_to_1000;
"""
COMPARE = """\
SHOW CREATE TABLE restore_proof.accounts;
SHOW CREATE TABLE restore_proof.ledger;
SELECT id, label FROM restore_proof.accounts ORDER BY id;
SELECT id, account_id, cents, memo FROM restore_proof.ledger ORDER BY id;
"""


def run(*command, capture=False, timeout=35):
    result = subprocess.run(command, stdout=subprocess.PIPE if capture else sys.stderr,
                            stderr=subprocess.PIPE, check=False, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{command[0]} exited {result.returncode}: {result.stderr.decode(errors='replace')}")
    return result.stdout


def sql(socket, statements):
    return run("mariadb", "--no-defaults", f"--socket={socket}", "-uroot", "-NB", "-e", statements, capture=True)


@contextmanager
def standalone(paths):
    log = paths.socket.parent / "mariadbd.log"
    with subprocess.Popen(
        ["mariadbd", "--no-defaults", f"--datadir={paths.datadir}", f"--socket={paths.socket}",
         f"--pid-file={paths.socket.parent / 'mariadbd.pid'}", f"--log-error={log}",
         "--skip-networking", "--wsrep-provider=none", "--user=mysql"],
        stdout=sys.stderr, stderr=sys.stderr,
    ) as server:
        try:
            for _ in range(40):
                if server.poll() is not None:
                    break
                if paths.socket.exists():
                    try:
                        sql(paths.socket, "SELECT 1")
                        break
                    except RuntimeError:
                        pass
                time.sleep(0.25)
            else:
                raise RuntimeError("MariaDB did not accept local SQL connections")
            if server.poll() is not None:
                raise RuntimeError("MariaDB did not start")
            yield
        except Exception:
            if log.exists():
                print(log.read_text(errors="replace")[-4000:], file=sys.stderr)
            raise
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()


def capture(cfg, backend, key):
    paths = cfg.paths
    shutil.chown(paths.datadir, user="mysql", group="mysql")
    run("mariadb-install-db", "--no-defaults", f"--datadir={paths.datadir}", "--user=mysql",
        "--skip-test-db", "--auth-root-authentication-method=socket", capture=True)
    raw = SCRATCH / "raw"
    with standalone(paths):
        sql(paths.socket, SEED)
        expected = sql(paths.socket, COMPARE)
        run("mariadb-backup", "--no-defaults", "--backup", f"--target-dir={raw}",
            f"--datadir={paths.datadir}", f"--socket={paths.socket}", "--user=root")
    run("mariadb-backup", "--no-defaults", "--prepare", f"--target-dir={raw}")
    info = (raw / "mariadb_backup_info").read_text()
    version = re.search(r"^server_version\s*=\s*(\d+\.\d+\.\d+)", info, re.MULTILINE)
    if not version or version[1] != cfg.mariadb_version:
        raise RuntimeError(f"Physical backup source is not pinned MariaDB {cfg.mariadb_version}")

    tar = SCRATCH / "backup.tar"
    run("tar", "-cf", str(tar), "-C", str(raw), ".")
    now = datetime.now(timezone.utc)
    name = f"galera-{cfg.cluster_name}-{now:%Y%m%d-%H%M%S}"
    artifact = ArtifactSet(name, SCRATCH / "backup.tar.enc", SCRATCH / "backup.sha256", SCRATCH / "metadata.json")
    encrypt_payload(tar, artifact.payload_path, key)
    sha, size = file_sha256_and_size(artifact.payload_path)
    artifact.checksum_path.write_text(f"{sha}  backup.tar.enc\n")
    artifact.metadata_path.write_text(json.dumps({
        "format_version": FORMAT_VERSION, "encryption_method": ENCRYPTION_METHOD_V3,
        "cluster_name": cfg.cluster_name, "backup_name": name, "mariadb_version": version[1],
        "created_unixtime": int(now.timestamp()), "plaintext_sha256": file_sha256_and_size(tar)[0],
        "encrypted_sha256": sha, "encrypted_size_bytes": size,
    }, indent=2))
    backend.preflight()
    backend.publish(artifact)
    return expected


def prepare_restore(cfg):
    paths = cfg.paths
    paths.cluster_dir.mkdir(parents=True)
    shutil.copyfile(FIXTURE / "config.json", paths.cluster_dir / "config.json")
    shutil.copyfile(FIXTURE / "secrets.env", paths.cluster_dir / "secrets.env").chmod(0o600)
    if any(paths.datadir.iterdir()):
        raise RuntimeError("The restore fixture must start with an empty datadir")
    return (sys.executable, "/runner/galera-backup", "restore", cfg.cluster_name, "--confirm")


def restore(cfg, backend):
    paths = cfg.paths
    run(*prepare_restore(cfg), timeout=80)
    success = json.loads((paths.cluster_dir / "state.json").read_text())["last_success"]
    artifact = success["artifact"]
    if (success["command"], artifact["databases_verified"], artifact["tables_verified"], artifact["rows_verified"]) != (
        "restore", 1, 2, ROWS
    ):
        raise RuntimeError(f"Unexpected restore state: {success}")
    marker = backend.read_drill_marker()
    if not marker or marker["backup_name"] != artifact["backup_name"] or marker["rows_verified"] != ROWS:
        raise RuntimeError(f"S3 restore marker does not match the result: {marker}")
    with standalone(paths):
        version = sql(paths.socket, "SELECT VERSION()").decode().strip()
        if not version.startswith(cfg.mariadb_version + "-MariaDB"):
            raise RuntimeError(f"Restored server {version} does not match the lock")
        return sql(paths.socket, COMPARE)


def reject_corrupt_payload(cfg, backend):
    command = prepare_restore(cfg)
    marker = backend.read_drill_marker()
    if not marker:
        raise RuntimeError("Successful restore did not leave an S3 marker to compare")

    # Change only the encrypted object in the disposable bucket. Keep its
    # length, metadata and checksum sidecar so the SHA-256 guard must catch it.
    with TemporaryDirectory(dir=SCRATCH) as tmp:
        artifact = backend.fetch_latest(Path(tmp))
        payload = artifact.payload_path
        position = payload.stat().st_size // 2
        with payload.open("r+b") as stream:
            stream.seek(position)
            byte = stream.read(1)[0]
            stream.seek(position)
            stream.write(bytes([byte ^ 1]))
        backend.client.fput_object(
            backend.bucket, f"{artifact.backup_name}/{payload.name}", str(payload)
        )

    result = subprocess.run(command, capture_output=True, text=True, timeout=80)
    if result.returncode != 1 or "[E_INTEGRITY] Encrypted payload SHA-256 mismatch" not in result.stderr:
        raise RuntimeError(f"Expected encrypted SHA-256 refusal, got exit {result.returncode}: {result.stderr}")
    state = json.loads((cfg.paths.cluster_dir / "state.json").read_text())
    run_state = state["last_run"]
    if (run_state["command"], run_state["status"], run_state["error_code"]) != ("restore", "failed", "E_INTEGRITY"):
        raise RuntimeError(f"Corrupt restore recorded an unexpected result: {run_state}")
    if state["last_success"] is not None or backend.read_drill_marker() != marker:
        raise RuntimeError("Corrupt restore changed success state or the S3 drill marker")
    if any(cfg.paths.datadir.iterdir()):
        raise RuntimeError("Corrupt restore left files in the MariaDB datadir")


def main():
    role, cluster = sys.argv[1:]
    cfg = load_run_config(FIXTURE / "config.json", cluster)
    secrets = load_secrets(FIXTURE / "secrets.env", "s3")
    cfg.paths.datadir.mkdir()
    cfg.paths.socket.parent.mkdir()
    shutil.chown(cfg.paths.socket.parent, user="mysql", group="mysql")
    backend = get_storage_backend(cfg, secrets)
    if role == "source":
        sql_output = capture(cfg, backend, secrets["GALERA_BACKUP_ENCRYPTION_KEY"])
    elif role == "restore":
        sql_output = restore(cfg, backend)
    elif role == "reject-corrupt":
        reject_corrupt_payload(cfg, backend)
        return
    else:
        raise ValueError(f"Unknown fixture role: {role}")
    sys.stdout.buffer.write(sql_output)


if __name__ == "__main__":
    main()
