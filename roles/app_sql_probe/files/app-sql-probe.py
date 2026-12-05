#!/usr/bin/env python3
"""Sample the tenant SQL path independently of scrapes; expose the last result."""

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

INTERVAL_SECONDS = 60
QUERY_TIMEOUT_SECONDS = 10
# server.cnf.j2 sets wsrep_cluster_name and wsrep_node_name from the tenant
# definition/inventory. Proxy-local constant queries cannot prove either.
# \s is a *client* command: its cipher refers to this frontend connection.
PROBE = "SELECT @@GLOBAL.wsrep_cluster_name, @@GLOBAL.wsrep_node_name;\n\\s"
SQL_FAILURES = {
    1044: "auth",
    1045: "auth",
    1047: "backend",
    1698: "auth",
    2002: "connect",
    2003: "connect",
    2005: "connect",
    2013: "connection_lost",
    2026: "frontend_tls",
}


def probe(config, credentials_dir):
    try:
        result = subprocess.run(
            [
                config["client"],
                f"--defaults-file={credentials_dir / 'client.cnf'}",
                "--protocol=TCP",
                f"--host={config['endpoint']}",
                f"--port={config['sql_port']}",
                "--ssl",
                f"--ssl-ca={credentials_dir / 'frontend-ca.pem'}",
                "--ssl-verify-server-cert",
                "--skip-reconnect",
                "--connect-timeout=5",
                "--batch",
                "--skip-column-names",
                "--execute=" + PROBE,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=QUERY_TIMEOUT_SECONDS,
            env={"LANG": "C", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "client_unavailable"

    if result.returncode:
        # Do not emit any raw client/server message: it is untrusted and may
        # contain secrets. Only known error classes and numeric codes leave here.
        match = re.search(rb"^ERROR (\d{4})\b", result.stderr, re.MULTILINE)
        if match:
            code = int(match[1])
            return f"{SQL_FAILURES.get(code, 'sql_error')}:{code}"
        return "client_error"

    if not re.search(rb"^SSL:[ \t]+Cipher in use is \S+", result.stdout, re.MULTILINE):
        return "frontend_tls"
    row = result.stdout.partition(b"\n")[0].split(b"\t")
    if (len(row) != 2 or row[0] != config["wsrep_cluster"].encode()
            or row[1] not in config["wsrep_nodes_bytes"]):
        return "wrong_backend"
    return "ok"


def metrics(labels, reason, attempted_at):
    return (
        "# HELP isa_app_sql_probe_success Last app-path SQL probe verified TLS and tenant backend identity.\n"
        "# TYPE isa_app_sql_probe_success gauge\n"
        f"isa_app_sql_probe_success{labels} {int(reason == 'ok')}\n"
        "# HELP isa_app_sql_probe_last_attempt_unixtime Completion time of last app-path SQL probe.\n"
        "# TYPE isa_app_sql_probe_last_attempt_unixtime gauge\n"
        f"isa_app_sql_probe_last_attempt_unixtime{labels} {attempted_at}\n"
    ).encode()


class MetricsHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        payload = self.server.payload
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (ConnectionError, TimeoutError):
            pass  # A disconnected scraper does not affect the SQL sample.


class MetricsServer(HTTPServer):
    def __init__(self, address, port, allowed_networks):
        self.address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self.allowed_networks = allowed_networks
        super().__init__((str(address), port), MetricsHandler)

    def verify_request(self, request, client_address):
        address = ipaddress.ip_address(client_address[0])
        return any(address in network for network in self.allowed_networks)


def sample_forever(server, config, credentials_dir, labels):
    previous = None
    while True:
        reason = probe(config, credentials_dir)
        server.payload = metrics(labels, reason, int(time.time()))
        if reason != previous:
            print(f"app_sql_probe cluster={config['cluster']} result={reason}", flush=True)
        previous = reason
        time.sleep(INTERVAL_SECONDS)


def main():
    with open(sys.argv[1], encoding="utf-8") as handle:
        config = json.load(handle)
    credentials_dir = Path(os.environ["CREDENTIALS_DIRECTORY"])
    config["wsrep_nodes_bytes"] = {node.encode() for node in config["wsrep_nodes"]}
    # Prometheus label strings use the same escaping for these inventory names.
    # The probe names its own tenant: PMM's target labels describe where it
    # scraped, so a port swapped between tenants would otherwise lend one
    # tenant's result to another.
    labels = ("{probe_host=" + json.dumps(config["probe_host"])
              + ",probe_cluster=" + json.dumps(config["cluster"]) + "}")
    address = ipaddress.ip_address(config["metrics_address"])
    networks = [ipaddress.ip_network(cidr, strict=False) for cidr in config["monitoring_cidrs"]]
    if address.is_unspecified or address.is_multicast or not networks:
        raise SystemExit("app_sql_probe: require a concrete metrics IP and monitoring CIDRs")
    with MetricsServer(address, config["metrics_port"], networks) as server:
        server.payload = metrics(labels, "pending", 0)
        threading.Thread(
            target=sample_forever,
            args=(server, config, credentials_dir, labels),
            daemon=True,
        ).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
