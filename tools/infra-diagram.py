#!/usr/bin/env python3
"""Render the declared fleet from static YAML, without contacting its hosts."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

try:
    import yaml
except ModuleNotFoundError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = {"clusters": {"example-cluster", "schema"}, "platform": {"example", "schema"}}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,78}")
HOST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*|[a-fA-F0-9:]+")


def git(root, *args):
    return subprocess.run(["git", "-C", root, *args], capture_output=True, check=True).stdout


def token(value, pattern=NAME):
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


def authority(value):
    """Display only the address, never URL credentials, path, query or fragment."""
    if not isinstance(value, str):
        return ""
    try:
        url = urlsplit(value if value.startswith("//") or "://" in value else "//" + value)
        host = token(url.hostname, HOST)
        port = url.port
    except ValueError:
        return ""
    return with_port(host, port) if host else ""


def with_port(host, port):
    return f"{'[' + host + ']' if ':' in host else host}:{port}" if host and port else host


class Document:
    def __init__(self, root, path):
        self.path = path.relative_to(root).as_posix()
        self.raw = path.read_bytes()
        try:
            loader = yaml.SafeLoader(self.raw.decode("utf-8"))
            try:
                self.node = loader.get_single_node()
                self.data = loader.construct_document(self.node) if self.node else {}
            finally:
                loader.dispose()
        except (UnicodeError, yaml.YAMLError):
            # PyYAML diagnostics can echo input values, including credentials.
            raise ValueError(f"{self.path}: expected plain YAML") from None
        if not isinstance(self.data, dict):
            raise ValueError(f"{self.path}: expected a YAML mapping")

    def get(self, *keys):
        value = self.data
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value

    def cite(self, *keys):
        node = self.node
        key_node = None
        for key in keys:
            if not isinstance(node, yaml.MappingNode):
                return {"path": self.path, "line": 1}
            key_node, node = next(((name, value) for name, value in node.value
                                   if name.value == key), (None, None))
        if node is None:
            return {"path": self.path, "line": 1}
        start = (key_node or node).start_mark.line + 1
        end = node.end_mark.line + bool(node.end_mark.column)
        return {"path": self.path, "line": start, "end_line": max(start, end)}


@dataclass
class Definition:
    name: str
    cfg: Document
    inventory: Document

    def hosts(self, role):
        return self.inventory.get("all", "children", role, "hosts") or {}

    def group_source(self, role):
        return self.inventory.cite("all", "children", role)

    def endpoint(self):
        endpoint = self.cfg.get("proxysql", "endpoint") or {}
        port = endpoint.get("port")
        return (endpoint.get("type"), token(endpoint.get("address"), HOST),
                port if type(port) is int and 0 < port <= 65535 else None)

    def services(self):
        services = self.cfg.get("platform", "infra", "services")
        return services if isinstance(services, list) else []


def definitions(root, directory, declaration):
    for path in sorted((root / directory).glob("*/inventory.yml")):
        name = path.parent.name
        if name in TEMPLATES[directory]:
            continue
        declaration_path = path.with_name(f"{declaration}.yml")
        if not declaration_path.is_file():
            raise ValueError(f"{declaration_path.relative_to(root).as_posix()}: no declaration for this inventory")
        cfg = Document(root, declaration_path)
        if not token(name) or cfg.get(declaration, "name") != name:
            raise ValueError(f"{cfg.path}: declaration name must match its inventory directory")
        yield Definition(name, cfg, Document(root, path))


def host_signature(definition, role):
    def address_fields(fields):
        fields = fields or {}
        return fields.get("ansible_host"), fields.get(f"{role}_node_address")

    return {name: address_fields(fields) for name, fields in definition.hosts(role).items()}


def owner(cluster, platforms):
    """Attribute a tenant only on copied shared hosts, endpoint and declared app platform.

    Same endpoint address is not enough: several platforms can reuse a VIP range,
    so a match also needs the tenant's copied shared groups (probe-proxysql-tenancy)
    and, when both sides declare it, the same frontend CA.
    """
    endpoint = cluster.endpoint()
    if not all(endpoint) or not cluster.hosts("proxysql"):
        return None
    # Two definitions on one endpoint mean no unique provider: never merge them.
    if sum(platform.endpoint() == endpoint for platform in platforms) > 1:
        return None
    app_owners = {fields.get("app_platform") for fields in cluster.hosts("app").values()
                  if fields and fields.get("app_platform")}
    copies = {role: host_signature(cluster, role) for role in ("proxysql", "app", "infra")}
    tenant_ca = cluster.cfg.get("proxysql", "frontend_tls", "ca_reference")
    matches = []
    for platform in platforms:
        if platform.endpoint() != endpoint or app_owners - {platform.name}:
            continue
        roles = ("proxysql", "app", "infra") if platform.services() else ("proxysql", "app")
        if any(copies[role] != host_signature(platform, role) for role in roles):
            continue
        platform_ca = platform.cfg.get("proxysql", "frontend_tls", "ca_reference")
        if tenant_ca and platform_ca and tenant_ca != platform_ca:
            continue
        matches.append(platform)
    return matches[0] if len(matches) == 1 else None


def repository(root, revision):
    ci_url = os.environ.get("CI_PROJECT_URL") if os.environ.get("CI_COMMIT_SHA") == revision else None
    try:
        raw_url = ci_url or git(root, "remote", "get-url", "origin").decode().strip()
        # Archify accepts `git@host:path` and `ssh://git@host[:port]/path` verbatim;
        # the `git` user is part of the SSH identity, so never strip it.
        if re.fullmatch(r"git@[\w.-]+:[\w./~-]+", raw_url):
            return {"url": raw_url, "revision": revision, "link_mode": "local-only"}
        url = urlsplit(raw_url)
        if url.scheme in {"https", "ssh", "git+ssh"} and url.hostname:
            host = with_port(url.hostname, url.port)
            if ":" in url.hostname and url.port is None:
                host = f"[{host}]"
            user = "git@" if url.scheme != "https" else ""
            clean = urlunsplit((url.scheme, user + host, url.path, "", ""))
            provider = {"github.com": "github", "gitlab.com": "gitlab", "gitee.com": "gitee"}.get(url.hostname)
            if ci_url:
                provider = "gitlab"
            if url.scheme == "https" and provider:
                return {"url": clean, "revision": revision, "provider": provider, "link_mode": "web"}
            return {"url": clean, "revision": revision, "link_mode": "local-only"}
    except (subprocess.CalledProcessError, ValueError):
        return None
    return None


def topology_changes(root, revision, documents):
    def topology_path(path):
        parts = path.split("/")
        return (len(parts) == 3 and parts[0] in TEMPLATES and parts[1] not in TEMPLATES[parts[0]]
                and parts[2] in {"inventory.yml", "cluster.yml" if parts[0] == "clusters" else "platform.yml"})

    tracked = set(filter(topology_path, git(root, "ls-tree", "-r", "--name-only", "-z", revision,
                                          "--", "clusters", "platform").decode().split("\0")))
    paths = {doc.path for doc in documents}
    # Declaration-only directories are not deployed. A removed inventory (or a
    # removed declaration of an inventoried definition) changes the snapshot.
    removed = {path for path in tracked - paths if not (root / path).is_file()}
    return sorted(removed | {doc.path for doc in documents if doc.path not in tracked
                             or doc.raw != git(root, "show", f"{revision}:{doc.path}")})


def component(id_, kind, label, detail, x, y, *sources):
    return {"id": id_, "type": kind, "label": label, "sublabel": detail,
            "pos": [x, y], "size": [180, 62], "sources": list(sources)}


def connection(from_, to, label=None, **placement):
    edge = {"from": from_, "to": to, **placement}
    if label:
        edge["label"] = label
    return edge


def card(title, items):
    return {"dot": "slate", "title": title, "items": items}


def host_names(definition, role):
    return [name for name in sorted(definition.hosts(role)) if token(name)]


def endpoint_groups(platforms):
    """One visual entry per declared endpoint; a second definition cannot stay separate."""
    groups = []
    for platform in platforms:
        endpoint = platform.endpoint()
        if not all(endpoint):
            # Without a usable endpoint there is nothing to prove shared ownership.
            groups.append((endpoint, [platform]))
            continue
        for entry in groups:
            if all(entry[0]) and entry[0] == endpoint:
                entry[1].append(platform)
                break
        else:
            groups.append((endpoint, [platform]))
    return groups


def fleet_diagram(clusters, platforms, owners):
    nodes, edges, cards = [], [], []
    y = 40
    for i, (endpoint, defs) in enumerate(endpoint_groups(platforms)):
        declared = [cluster for cluster in clusters
                    if all(endpoint) and cluster.endpoint() == endpoint]
        tenants = [cluster for cluster in declared
                   if any(owners[cluster.name] is definition for definition in defs)]
        pid = f"endpoint-{i}"
        _, host, port = endpoint
        shared = len(defs) > 1
        label = "Shared endpoint" if shared else defs[0].name
        sources = [defs[0].cfg.cite("proxysql"), defs[0].cfg.cite("platform")]
        if shared:
            sources.append(defs[1].cfg.cite("platform"))
        detail = "Ownership unresolved" if shared else (f"SQL · {with_port(host, port)}" if host else "SQL")
        nodes.append(component(pid, "backend", label, detail,
                               40, y + 60 * max(0, len(tenants) - 1), *sources))
        if shared:
            names = ", ".join(definition.name for definition in defs)
            claimed = ", ".join(cluster.name for cluster in declared) or "none"
            cards.append(card("Shared endpoint", [
                f"{len(defs)} platform definitions claim this endpoint: {names}.",
                f"Declared endpoint: {with_port(host, port)}." if host else "No usable endpoint declared.",
                f"Tenants declaring it: {claimed}.",
                "Ownership is unresolved; they appear below as unattributed, and no shared failure domain is implied."]))
            tenants = []
        else:
            definition = defs[0]
            roles = [f"{role}: {', '.join(host_names(definition, role)) or 'none declared'}"
                     for role in ("app", "proxysql", "infra")]
            services = ", ".join(filter(None, map(token, definition.services())))
            cards.append(card(definition.name, roles +
                              [f"Managed infra services: {services or 'none declared'}"]))
        for j, cluster in enumerate(tenants):
            tid = f"tenant-{i}-{j}"
            nodes.append(tenant_component(tid, cluster, 412, y, "Galera"))
            edges.append(connection(pid, tid))
            y += 120
        if not tenants:
            y += 120
        y += 40
    for j, cluster in enumerate(cluster for cluster in clusters if owners[cluster.name] is None):
        nodes.append(tenant_component(f"unresolved-{j}", cluster, 412 if platforms else 40, y,
                                      "Platform unresolved"))
        y += 120
    if not nodes:
        nodes.append(component("empty", "external", "No deployed inventory", "Examples excluded", 40, 40))
    elif edges:
        cards.insert(0, card("Platform routing", ["Endpoint boxes group tenants by unique declared ownership.",
                                                 "Tenants without a unique owner stay unlinked and are named as unresolved."]))
    return nodes, edges, cards


def tenant_component(id_, cluster, x, y, detail):
    return component(id_, "database", cluster.name, f"{len(cluster.hosts('galera'))} declared Galera hosts · {detail}",
                     x, y, cluster.cfg.cite("cluster"), cluster.cfg.cite("proxysql"), cluster.group_source("galera"))


def cluster_diagram(cluster, platform):
    cfg = cluster.cfg
    nodes, edges = [], []
    declared = card("Declared hosts", [f"{role}: {', '.join(host_names(cluster, role)) or 'none declared'}"
                                       for role in ("app", "proxysql", "galera", "infra", "restore")])
    if platform:
        ownership = [f"Unique declared platform: {platform.name}.",
                     "Diagram only reads declarations; network or failure isolation is not inferred."]
    else:
        ownership = ["No unique platform matches this declaration and its shared host copies.",
                     "No shared ownership or shared failure domain is implied."]
    cards = [declared, card("Platform ownership", ownership)]
    kind, host, port = cluster.endpoint()
    tls = bool(cfg.get("proxysql", "frontend_tls", "ca_reference"))
    steps = [
        ("app", "frontend", "Application hosts", cluster.hosts("app"), "", cluster.group_source("app")),
        ("vip", "security", "Keepalived VIP" if kind == "keepalived_vip" else "SQL endpoint",
         host, with_port(host, port), cfg.cite("proxysql", "endpoint")),
        ("proxysql", "backend", "ProxySQL", cluster.hosts("proxysql"), "", cluster.group_source("proxysql")),
        ("galera", "database", "MariaDB Galera", cluster.hosts("galera"), "", cluster.group_source("galera")),
    ]
    for id_, type_, title, present, detail, source in steps:
        if present:
            detail = detail or f"{len(present)} declared host{'s' if len(present) != 1 else ''}"
            nodes.append(component(id_, type_, title, detail, 40 + 290 * len(nodes), 158, source))
    ids = {node["id"] for node in nodes}
    for from_, to, label in [("app", "vip", "SQL"), ("vip", "proxysql", "SQL"),
                             ("proxysql", "galera", "Tenant SQL")]:
        if {from_, to} <= ids:
            edges.append(connection(from_, to, label))
    if tls:
        cards.append(card("Frontend TLS", ["The tenant declares trust for the SQL endpoint's CA."]))
    x = nodes[-1]["pos"][0] if nodes else 40
    pmm = cfg.get("monitoring", "pmm", "server_url")
    if pmm and cfg.get("monitoring", "enabled") is not False:
        nodes.append(component("pmm", "cloud", "PMM monitoring", authority(pmm) or "URL declared",
                               x, 32, cfg.cite("monitoring")))
        if "galera" in ids:
            edges.append(connection("pmm", "galera", "DB monitoring", labelDy=24))
    if cfg.get("backup", "enabled") is True:
        storage = cfg.get("backup", "destination")
        title, detail = {
            "s3": ("S3 backup storage", authority(cfg.get("backup", "s3", "endpoint"))),
            "smb": ("SMB backup share", authority(cfg.get("backup", "smb", "source"))),
            "filesystem": ("Backup filesystem", "Mounted storage"),
        }.get(storage, ("Backup storage", "Destination unspecified"))
        nodes.append(component("backup", "cloud", title, detail or "Endpoint declared", x, 300,
                               cfg.cite("backup")))
        if "galera" in ids:
            edges.append(connection("galera", "backup", "Physical backup", labelDy=24))
        if cluster.hosts("restore"):
            # The host is declared regardless; `f10_restore.yml` refuses production drills.
            production = cfg.get("cluster", "environment") == "production"
            restore_x = x - 270 if x >= 310 else x + 270
            nodes.append(component("restore", "database", "Restore drill host",
                                   "Declared; production drills refused" if production else "Outside Galera path",
                                   restore_x, 300, cluster.group_source("restore")))
            if not production:
                edges.append(connection("backup", "restore", "Drill"))
    if not nodes:
        nodes.append(component("empty", "external", "No declared role hosts", "Inventory is present", 40, 40,
                               cluster.inventory.cite("all")))
    return nodes, edges, cards


def render(archify, workdir, root, output, relative, title, diagram, stamp, revision, repo, limitation):
    nodes, edges, cards = diagram
    meta = {"title": title, "output": relative, "quality_profile": "showcase"}
    if repo and all(node.get("sources") for node in nodes):
        meta["repository"] = repo
        evidence = ["Repository references pin the committed topology inputs."]
    else:
        for node in nodes:
            node.pop("sources", None)
        evidence = [limitation or "Committed-source pins unavailable for every element; native links omitted."]
    candidate = {"schema_version": 1, "diagram_type": "architecture", "meta": meta,
                 "components": nodes, "connections": edges,
                 "cards": cards + [card("Inventory snapshot", ["Declarations only; no live health or failover state.",
                                                               f"Generated at {stamp}", f"Checkout HEAD: {revision}", *evidence])]}
    destination = output / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    spec = destination.with_suffix(".json")
    spec.write_text(json.dumps(candidate, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    command = ["node", archify, "deliver", "architecture", spec, destination, "--quality", "showcase", "--json"]
    if "repository" in meta:
        command += ["--repo-root", root]
    result = subprocess.run(command, cwd=workdir, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"Archify failed for {relative}:\n{result.stdout}{result.stderr}")


def prune_retired(output, clusters):
    """Only retire intact Archify deliveries, never arbitrary files in --output-dir."""
    active = {cluster.name for cluster in clusters}
    for receipt in (output / "clusters").glob("*.delivery.json"):
        name = receipt.name.removesuffix(".delivery.json")
        if name in active or not token(name) or receipt.is_symlink() or not receipt.is_file():
            continue
        spec = receipt.with_name(f"{name}.json")
        page = receipt.with_name(f"{name}.html")
        if any(path.is_symlink() or not path.is_file() for path in (spec, page)):
            continue
        try:
            proof = json.loads(receipt.read_bytes())
            raw = spec.read_bytes()
            candidate = json.loads(raw)
            if (proof["status"] != "current" or proof["type"] != "architecture"
                    or candidate["meta"]["output"] != f"clusters/{name}.html"
                    or proof["specification"]["sha256"] != sha256(raw).hexdigest()
                    or proof["artifact"]["sha256"] != sha256(page.read_bytes()).hexdigest()):
                continue
        except (ValueError, KeyError, TypeError):
            continue
        for path in (page, spec, receipt):
            path.unlink()


def write_index(output, clusters, stamp, revision, limitation):
    links = "".join(
        f'<li><a href="clusters/{escape(cluster.name)}.html">{escape(cluster.name)}</a>'
        f'<a href="clusters/{escape(cluster.name)}.json" aria-label="JSON: {escape(cluster.name)}">JSON</a></li>\n'
        for cluster in clusters)
    listing = f"<ul>\n{links}</ul>" if links else "<p>Brak inwentarzy klastrów.</p>"
    evidence = f"<p>{escape(limitation)}</p>" if limitation else ""
    output.mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(f"""<!doctype html>
<html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mapa floty · MariaDB Galera</title>
<style>
body {{margin:0; background:#f6f5ee; color:#192e30; font:1.05rem/1.5 system-ui,sans-serif}}
main {{max-width:45rem; margin:9vh auto; padding:0 6vw; overflow-wrap:anywhere}}
h1 {{font:normal clamp(2.6rem,8vw,4.6rem)/1 Georgia,serif; margin:.3em 0}}
h2,small,footer,li a+a {{font: .85rem/1.6 monospace}}
h2,small {{text-transform:uppercase; letter-spacing:.12em}}
ul {{list-style:none; padding:0; border-top:2px solid}}
li {{display:flex; align-items:center; border-bottom:1px solid #aeb8b3}}
a {{color:#075953; font-weight:600; padding:.85rem 0; text-underline-offset:.25em}}
li a:first-child {{flex:1}}
li a+a {{padding-inline:1rem}}
a:hover,a:focus-visible {{color:#a0390f}}
h2,footer {{margin-top:2.5rem}}
</style></head>
<body><main><small>MariaDB Galera / ProxySQL</small><h1>Mapa floty</h1>
<p>Stan zadeklarowany w repozytorium. Mapa nie sprawdza dostępności hostów ani aktywnego właściciela VIP.</p>
{evidence}<ul><li><a href="fleet.html">Platformy i klastry</a>
<a href="fleet.json" aria-label="JSON: mapa floty">JSON</a></li></ul>
<h2>Klastry</h2>{listing}
<footer>Wygenerowano: <time>{escape(stamp)}</time><br>HEAD: <code>{escape(revision)}</code></footer>
</main></body></html>
""", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archify", default=shutil.which("archify") or shutil.which("archify.mjs"),
                        type=Path, help="path to the installed Archify bin/archify.mjs (default: PATH)")
    parser.add_argument("--output-dir", type=Path, default=Path(".archify/fleet"), help="artifact directory")
    args = parser.parse_args()
    if yaml is None:
        parser.error("install PyYAML (listed in requirements-dev.txt) before generating diagrams")
    if args.archify is None or not args.archify.is_file() or not shutil.which("node"):
        parser.error("install Node.js and pass --archify /path/to/bin/archify.mjs")
    try:
        clusters = list(definitions(ROOT, "clusters", "cluster"))
        platforms = list(definitions(ROOT, "platform", "platform"))
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            revision = git(ROOT, "rev-parse", "HEAD").decode().strip()
            changes = topology_changes(ROOT, revision, [doc for item in clusters + platforms
                                                          for doc in (item.cfg, item.inventory)])
            repo = repository(ROOT, revision)
        except (OSError, subprocess.CalledProcessError):
            revision, changes, repo = "unavailable", [], None
        limitation = ""
        if changes:
            repo = None
            limitation = "Working-tree topology differs from HEAD; native source pins omitted: " + ", ".join(changes)
        elif not repo:
            limitation = "No usable repository history or origin; native source pins omitted."
        if limitation:
            print(limitation)
        owners = {cluster.name: owner(cluster, platforms) for cluster in clusters}
        output, archify = args.output_dir.resolve(), args.archify.resolve()
        if (output / "clusters").is_symlink():
            raise ValueError("refusing a symlinked clusters output directory")
        for stem in ["fleet", *(f"clusters/{cluster.name}" for cluster in clusters)]:
            for suffix in (".html", ".json", ".delivery.json"):
                if (output / (stem + suffix)).is_symlink():
                    raise ValueError(f"refusing symlinked output: {stem}{suffix}")
        if (output / "index.html").is_symlink():
            raise ValueError("refusing symlinked output: index.html")
        # Archify repository evidence is opt-in and can only cite committed bytes.
        # Use a neutral working directory for unpinned snapshots (including CI).
        with TemporaryDirectory(prefix="infra-diagram-") as workdir:
            render(archify, workdir, ROOT, output, "fleet.html", "Declared fleet topology",
                   fleet_diagram(clusters, platforms, owners), stamp, revision, repo, limitation)
            for cluster in clusters:
                render(archify, workdir, ROOT, output, f"clusters/{cluster.name}.html", cluster.name,
                       cluster_diagram(cluster, owners[cluster.name]), stamp, revision, repo, limitation)
        write_index(output, clusters, stamp, revision, limitation)
        prune_retired(output, clusters)
        print(output / "index.html")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"infra-diagram: {exc}\n")


if __name__ == "__main__":
    main()
