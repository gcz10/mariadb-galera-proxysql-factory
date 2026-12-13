#!/usr/bin/env python3
"""Exercise S3/TLS, replicate a physical MariaDB backup and restore the replica in isolation."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from jinja2 import Template
from yaml import YAMLError, safe_load

REPO = Path(__file__).resolve().parents[2]
ROLE = REPO / "roles/galera_backup"
FIXTURE = Path(__file__).with_name("_physical_restore_s3_fixture.py")
CLUSTER = "physical-restore-probe"
BUCKET = "physical-restore-probe"
REPLICA = "physical-restore-replica"
SYNTHETIC = "synthetic-probe"
DENIED = "control-probe"

DOCKERFILE = """\
ARG MARIADB_IMAGE=mariadb
FROM ${MARIADB_IMAGE}
ARG MINIO_SDK
ARG CRYPTOGRAPHY
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \\
    && rm -rf /var/lib/apt/lists/* \\
    && python3 -m venv /opt/probe-venv \\
    && /opt/probe-venv/bin/pip --disable-pip-version-check --no-cache-dir install \\
        "minio==${MINIO_SDK}" "cryptography==${CRYPTOGRAPHY}"
"""

PROVISION = """\
mc ready probe
for bucket in "$BUCKET" "$REPLICA" "$SYNTHETIC" "$DENIED"; do
    mc mb "probe/$bucket"
    mc pipe "probe/$bucket/galera-backup-owner.json" < /mc/owner.json
done
account() {
    mc admin user add probe "$2" "$3"
    mc admin policy create probe "$1" "/mc/$1.json"
    mc admin policy attach probe "$1" --user "$2"
}
account source "$SOURCE" "$SOURCE_SECRET"
account reader "$READER" "$READER_SECRET"
account replica "$DEST" "$DEST_SECRET"
account synthetic "$PROBE" "$PROBE_SECRET"
"""


class Docker:
    def __init__(self, context: str | None):
        self.env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        self.argv = ["docker"]
        self.secrets: tuple[str, ...] = ()
        context = context or self.run("context", "show").strip()
        endpoint = self.run(
            "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", context
        ).strip()
        if not endpoint.startswith("unix:///"):
            raise ValueError(f"Docker context {context!r} is not a local Unix socket")
        self.argv.extend(("--context", context))

    def run(self, *args: str, stdin: str | None = None, env: dict | None = None,
            timeout: int = 45, ignore: str = "") -> str:
        result = subprocess.run(
            [*self.argv, *args], input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=self.env | (env or {}),
        )
        if result.returncode and not (ignore and ignore in result.stderr):
            details = (result.stdout + result.stderr).strip()
            for secret in self.secrets:
                details = details.replace(secret, "[redacted]")
            raise RuntimeError(f"docker {' '.join(args[:2])}:\n{details}")
        return result.stdout

    def locked_image(self, image: str, digest: str) -> str:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Expected pinned SHA-256 digest for {image}")
        for row in self.run("image", "ls", "--digests", "--no-trunc", "--format", "{{.Digest}} {{.ID}}").splitlines():
            local_digest, image_id = row.split()
            if local_digest == digest:
                return image_id
        ref = f"{image}@{digest}"
        self.run("pull", ref, timeout=300)
        return ref


def create_pki(server: Path, client_ca: Path) -> None:
    now = datetime.now(timezone.utc)

    def name(common_name: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])

    def issue(subject, key, issuer, issuer_key, ca):
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
                .add_extension(x509.KeyUsage(True, False, not ca, False, False, ca, ca, False, False), critical=True))
        if not ca:
            cert = (cert.add_extension(x509.SubjectAlternativeName([x509.DNSName("store")]), critical=False)
                    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False))
        return cert.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    ca_key = rsa.generate_private_key(65537, 2048)
    server_key = rsa.generate_private_key(65537, 2048)
    ca_name = name("Temporary restore probe CA")
    client_ca.write_bytes(issue(ca_name, ca_key, ca_name, ca_key, ca=True))
    other_key = rsa.generate_private_key(65537, 2048)
    other_name = name("Unrelated probe CA")
    client_ca.with_name("untrusted.pem").write_bytes(issue(other_name, other_key, other_name, other_key, ca=True))
    (server / "public.crt").write_bytes(issue(name("store"), server_key, ca_name, ca_key, ca=False))
    fd = os.open(server / "private.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(server_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ))


def database_fixture(directory, version, bucket, access, secret, encryption):
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps({
        "format_version": 1, "cluster_name": CLUSTER, "local_role": "restore",
        "scheduler_system_hostname": "source", "mariadb_version": version,
        "backend": {"type": "s3", "secure": True, "endpoint": "store:9000", "bucket": bucket},
        "paths": {"install_root": "/opt/galera-backup", "cluster_dir": f"/opt/galera-backup/clusters/{CLUSTER}",
                  "staging_root": "/scratch/staging", "datadir": "/scratch/db",
                  "socket": "/scratch/run/db.sock", "metric_file": "/scratch/metrics/backup.prom"},
    }))
    fd = os.open(directory / "secrets.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        print(f"GALERA_BACKUP_S3_ACCESS_KEY={access}\nGALERA_BACKUP_S3_SECRET_KEY={secret}"
              f"\nGALERA_BACKUP_ENCRYPTION_KEY={encryption}", file=stream)


def run_probe(lock: dict, docker: Docker) -> str:
    version, minio = lock["mariadb"]["version"], lock["minio"]
    sdk = minio["sdk_version"]
    if not all(re.fullmatch(r"\d+\.\d+\.\d+", value) for value in (version, sdk)):
        raise ValueError("The lockfile must pin exact MariaDB and MinIO SDK versions")
    cryptography = next(
        line.split("==", 1)[1] for line in (REPO / "requirements-dev.txt").read_text().splitlines()
        if line.startswith("cryptography==")
    )
    network = f"isa-restore-probe-{secrets.token_hex(6)}"
    image = f"{network}:local"
    root_key, root_secret, encryption = (secrets.token_hex(20) for _ in range(3))
    accounts = {key: secrets.token_hex(20) for role in ("SOURCE", "READER", "DEST", "PROBE")
                for key in (role, f"{role}_SECRET")}
    docker.secrets = (root_key, root_secret, encryption, *accounts.values())
    with TemporaryDirectory(prefix="isa-restore-probe-") as tmp, ExitStack() as cleanup:
        work = Path(tmp)
        trust, certs, mc = (work / name for name in ("trust", "tls", "mc"))
        for directory in (trust, certs, mc / "certs/CAs"):
            directory.mkdir(parents=True)
        child_ca = trust / "ca.pem"
        create_pki(certs, child_ca)
        (mc / "certs/CAs/probe.crt").write_bytes(child_ca.read_bytes())
        (mc / "owner.json").write_text(json.dumps({"format_version": 1, "cluster_name": CLUSTER}))
        policy = Template((ROLE / "templates/minio-policy.json.j2").read_text())
        for role, bucket in (("source", BUCKET), ("replica", REPLICA), ("synthetic", SYNTHETIC), ("reader", BUCKET)):
            grants = json.loads(policy.render(backup={"s3": {"bucket": bucket}}, cluster={"name": CLUSTER}))
            if role == "reader":
                for statement in grants["Statement"]:
                    statement["Action"] = [action for action in statement["Action"]
                                           if action in {"s3:GetObject", "s3:GetBucketLocation", "s3:ListBucket"}]
            (mc / f"{role}.json").write_text(json.dumps(grants))
        database_fixture(work / "source", version, BUCKET, accounts["SOURCE"], accounts["SOURCE_SECRET"], encryption)
        database_fixture(work / "replica", version, REPLICA, accounts["DEST"], accounts["DEST_SECRET"], encryption)

        print(f"Preparing MariaDB {version} and locked S3 images", file=sys.stderr, flush=True)
        server_image = docker.locked_image(minio["image"], minio["image_digest"])
        mc_image = docker.locked_image(minio["mc_image"], minio["mc_image_digest"])
        cleanup.callback(docker.run, "image", "rm", image, ignore="No such image")
        docker.run("build", "--build-arg", f"MARIADB_IMAGE=mariadb:{version}",
                   "--build-arg", f"MINIO_SDK={sdk}", "--build-arg", f"CRYPTOGRAPHY={cryptography}",
                   "--tag", image, "-", stdin=DOCKERFILE, timeout=360)
        cleanup.callback(docker.run, "network", "rm", network, ignore=f"network {network} not found")
        docker.run("network", "create", "--internal", network)

        def container(role: str, *args: str, **kwargs) -> str:
            name = f"{network}-{role}"
            cleanup.callback(docker.run, "container", "rm", "-fv", name, ignore="No such container")
            return docker.run("run", "--rm", "--pull", "never", "--name", name, "--network", network, *args, **kwargs)

        container("s3", "--detach", "--network-alias", "store", "--tmpfs", "/data",
                  "--env", "MINIO_ROOT_USER", "--env", "MINIO_ROOT_PASSWORD",
                  "--volume", f"{certs}:/tls:ro", server_image, "server", "--certs-dir", "/tls", "/data",
                  env={"MINIO_ROOT_USER": root_key, "MINIO_ROOT_PASSWORD": root_secret})
        bootstrap = {"MC_HOST_probe": f"https://{root_key}:{root_secret}@store:9000", "MC_CONFIG_DIR": "/mc",
                     "BUCKET": BUCKET, "REPLICA": REPLICA, "SYNTHETIC": SYNTHETIC, "DENIED": DENIED, **accounts}
        container("provision", "--interactive", "--volume", f"{mc}:/mc", "--entrypoint", "/bin/sh",
                  *(arg for key in bootstrap for arg in ("--env", key)), mc_image, "-eu",
                  stdin=PROVISION, env=bootstrap, timeout=60)

        def cli(role, path, env, *args):
            # Neither client gets the database encryption key or the MinIO admin credentials.
            return container(role, "--volume", f"{trust}:/trust:ro",
                             "--volume", f"{ROLE / 'files'}:/workspace/roles/galera_backup/files:ro",
                             "--volume", f"{REPO / path}:/workspace/{path}:ro",
                             "--env", "SSL_CERT_FILE=/trust/ca.pem", "--env", "PYTHONDONTWRITEBYTECODE=1",
                             *(arg for key in env for arg in ("--env", key)),
                             "--entrypoint", "/opt/probe-venv/bin/python", image, f"/workspace/{path}",
                             *args, env=env, timeout=120)

        tls = cli("tls", "tests/live/probe-s3-backup-tls.py",
                  {"GALERA_BACKUP_S3_ACCESS_KEY": accounts["PROBE"],
                   "GALERA_BACKUP_S3_SECRET_KEY": accounts["PROBE_SECRET"]},
                  "--cluster", CLUSTER, "--endpoint", "store:9000", "--bucket", SYNTHETIC,
                  "--denied-bucket", DENIED, "--ca", "/trust/ca.pem", "--untrusted-ca", "/trust/untrusted.pem")
        print(tls.strip(), file=sys.stderr, flush=True)

        def database(role: str) -> str:
            print(f"Running {role} container", file=sys.stderr, flush=True)
            fixture = work / ("source" if role == "source" else "replica")
            return container(role, "--hostname", role, "--tmpfs", "/scratch:rw,size=768m,mode=0755",
                             "--tmpfs", "/var/lib/mysql", "--volume", f"{fixture}:/fixture:ro",
                             "--volume", f"{ROLE / 'files'}:/runner:ro", "--volume", f"{FIXTURE}:/probe.py:ro",
                             "--env", "PYTHONPATH=/runner", "--env", "PYTHONDONTWRITEBYTECODE=1",
                             "--volume", f"{trust}:/trust:ro", "--env", "SSL_CERT_FILE=/trust/ca.pem",
                             "--entrypoint", "/opt/probe-venv/bin/python",
                             image, "/probe.py", role, CLUSTER, timeout=120)

        source = database("source")
        replica_env = {
            "GALERA_REPLICA_SOURCE_ACCESS_KEY": accounts["READER"],
            "GALERA_REPLICA_SOURCE_SECRET_KEY": accounts["READER_SECRET"],
            "GALERA_REPLICA_DESTINATION_ACCESS_KEY": accounts["DEST"],
            "GALERA_REPLICA_DESTINATION_SECRET_KEY": accounts["DEST_SECRET"],
        }

        def replicate(role, *selection):
            return json.loads(cli(role, "tools/replicate-s3-backup.py", replica_env,
                                  "--cluster", CLUSTER, "--source-endpoint", "https://store:9000",
                                  "--source-bucket", BUCKET, "--destination-endpoint", "https://store:9000",
                                  "--destination-bucket", REPLICA, *selection))

        copied = replicate("copy")
        repeated = replicate("verify", "--backup-name", copied["backup_name"])
        if copied["status"] != "copied" or repeated != {**copied, "status": "already_verified"}:
            raise RuntimeError("The second replication did not verify the same generation")
        print("S3 replica: copied, already_verified", file=sys.stderr, flush=True)
        restored = database("restore")
        if not source or restored != source:
            raise RuntimeError("Restored table definitions or ordered SQL rows differ from the source")
        comparison_sha = sha256(restored.encode("utf-8")).hexdigest()
        database("reject-corrupt")
    return (
        f"MariaDB {version}; restored from replica; 1 database, 2 tables, 1005 rows; "
        f"SQL SHA-256 {comparison_sha}; drill marker verified; "
        "corrupt payload rejected with E_INTEGRITY (SHA-256 mismatch), datadir empty"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lockfile", required=True, type=Path, help="Version lock from the tested deployment")
    parser.add_argument("--docker-context", help="Local Unix-socket Docker context (default: active context)")
    args = parser.parse_args()
    try:
        lock = safe_load(args.lockfile.read_text())
        print(f"PASS physical restore over S3/TLS: {run_probe(lock, Docker(args.docker_context))}")
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, YAMLError, subprocess.TimeoutExpired) as exc:
        print(f"FAIL physical restore over S3/TLS: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
