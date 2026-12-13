#!/usr/bin/env python3
r"""cluster_upgrade_node.yml: wznowienie przerwanego upgrade'u jednego wezla.

DEFEKT, KTORY TO ZAMYKA (2026-12): ponowienie `make cluster-upgrade-node` po
przerwaniu w dowolnym miejscu bylo slepe na to, co juz zrobiono. Po wymianie
pakietow, a przed `mariadb-upgrade`, ponowienie probowalo usunac serwer drugi
raz; po starcie nowej wersji ponawialo `dnf install` na dzialajacym wezle.

KONTRAKT: decyduje DZIENNIK OPERACJI na wezle, nie sama wersja RPM.
`/root/isa-upgrade.json` wiaze operacje z wezlem, zrodlem, celem, kompletem
pinow i suma przygotowanej konfiguracji. Bez zgodnego dziennika wymagane sa
zrodlowy RPM i repo (`old_mariadb_version`). Faza `ready` NIE powtarza
operacji pakietowych; ponawia start, brame, migracje tabel i undrain.

Smoke NIE emuluje Ansibla: playbook wykonuje prawdziwy `ansible-playbook` na
hostach local, a straznik liczy fakty z prawdziwych plikow (stat + sha256,
slurp, replace, copy). Podmienione sa tylko elementy, ktore na macOS nie maja
odpowiednika albo siegaja poza maszyne:

* `ansible.builtin.package_facts` -> odczyt z `FAKE_INSTALLED`,
* `systemctl`, `mariadb`, `mariadb-upgrade` -> atrapy w PATH; stan klastra to
  liczba aktywnych jednostek w per-hostowym katalogu,
* `ansible.builtin.dnf` -> zapis nazwy zadania do logu (modul jest pythonowy,
  wiec nie da sie go podstawic binarka); dowodzi, CZY play osiagnal operacje
  pakietowe,
* include polityki SELinux -> zadanie puste (modul buduje polityke z pakietu;
  nie jest przedmiotem tego kontraktu).

Dziennik w tych testach NIE jest budowany recznie. Pierwszy przebieg jest
prawdziwym przebiegiem playbooka (faza `install` przez obciecie play po
przywroceniu konfiguracji, faza `ready` przez pelny play), wiec porownywana
tozsamosc operacji i suma kopii pochodza z kodu, ktory je zapisuje.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO / "playbooks" / "cluster_upgrade_node.yml"
ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")
TARGET_NODE = "gnode2"
TARGET_IP = "10.53.0.12"
GALERA_HOSTS = ("gnode1", TARGET_NODE, "gnode3")
LOCK_STAGE = "versions/versions-el9-118.lock.yml"
SOURCE_VERSION = "11.4.13"
TARGET_VERSION = "11.8.9"
CUT_AFTER = "Przywróć konfigurację najemcy po instalacji"

SERVER_CNF = """[mysqld]
datadir = /var/lib/mysql
wsrep_provider = /usr/lib64/galera-4/libgalera_smm.so
wsrep_provider_options = "gcache.size=512M;gcache.page_size=128M"
"""

# Sciezki sa PER HOST: w prawdziwym klastrze dziennik i kopia konfiguracji leza
# tylko na wezle docelowym. Jeden wspolny plik sprawialby, ze straznik widzi
# cudza operacje na kazdym wezle.
PATHS = {
    "/root/isa-upgrade.json": "${FIXTURE}/state/{{ inventory_hostname }}/checkpoint.json",
    "/root/server.cnf.preupgrade": "${FIXTURE}/state/{{ inventory_hostname }}/server.cnf.preupgrade",
    "/etc/my.cnf.d/server.cnf": "${FIXTURE}/state/{{ inventory_hostname }}/server.cnf",
    "/etc/yum.repos.d/mariadb.repo": "${FIXTURE}/state/{{ inventory_hostname }}/mariadb.repo",
}

FAKE_SYSTEMCTL = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
state = Path(os.environ["FAKE_UNIT_DIR"]) / os.environ["FAKE_MARIADB_HOST"]
flags = sys.argv[1:]
if "show" in flags:
    # Bramy zdrowia i weryfikacja korzystaja z `systemctl show`.
    print("LoadState=loaded")
    print("ActiveState=" + state.read_text().strip())
elif "is-active" in flags:
    current = state.read_text().strip()
    print(current)
    sys.exit(0 if current == "active" else 3)
elif "stop" in flags:
    state.write_text("inactive")
elif "start" in flags or "restart" in flags:
    state.write_text("active")
else:
    sys.exit("fixture: unexpected systemctl invocation " + " ".join(flags))
"""

FAKE_MARIADB = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
unit_dir = Path(os.environ["FAKE_UNIT_DIR"])
active = [p for p in unit_dir.iterdir() if p.read_text().strip() == "active"]
argv = sys.argv[1:]
sql = argv[argv.index("-e") + 1] if "-e" in argv else ""
if "wsrep_local_state_comment" in sql:
    if (unit_dir / os.environ["FAKE_MARIADB_HOST"]).read_text().strip() != "active":
        sys.exit(1)
    print("wsrep_local_state_comment\tSynced")
elif "wsrep_local_state" in sql:
    print("wsrep_local_state\t4")
    print("wsrep_cluster_status\tPrimary")
    print("wsrep_ready\tON")
    print("wsrep_cluster_size\t%d" % len(active))
elif "@@version" in sql:
    print(os.environ["FAKE_SERVER_VERSION"])
elif "innodb_fast_shutdown" in sql:
    Path(os.environ["FAKE_FLUSH_LOG"]).write_text(sql.strip())
else:
    sys.exit("fixture: unexpected SQL " + sql)
"""

FAKE_MARIADB_UPGRADE = """#!/usr/bin/env python3
import os, sys
from pathlib import Path
with Path(os.environ["FAKE_MUPGRADE_LOG"]).open("a") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
print("Phase 1 of 3: Checking and upgrading mysql database")
"""

FAKE_DNF = """#!/usr/bin/env python3
import sys
# `dnf makecache` jest wolane jako komenda; wystarczy rc=0.
sys.exit(0)
"""


def load_plays():
    return yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))


def play_named(plays, fragment):
    return next(play for play in plays if fragment in play.get("name", ""))


def scrub_ownership(node):
    """Usun `owner`/`group` z argumentow modulow (test nie biega jako root)."""
    if isinstance(node, dict):
        node.pop("owner", None)
        node.pop("group", None)
        for value in node.values():
            scrub_ownership(value)
    elif isinstance(node, list):
        for item in node:
            scrub_ownership(item)


class UpgradeResumeTests(unittest.TestCase):
    """Wznawianie po dzienniku operacji, na prawdziwym ansible-playbook."""

    @classmethod
    def setUpClass(cls):
        if ANSIBLE_PLAYBOOK is None:
            raise unittest.SkipTest("ansible-playbook niedostepny w PATH")
        cls._tmp = tempfile.TemporaryDirectory(prefix="upgrade-resume-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.base = Path(cls._tmp.name)
        cls.unit_dir = cls.base / "units"
        cls.unit_dir.mkdir()
        cls.bin = cls.base / "bin"
        cls.bin.mkdir()
        for name, script in {
            "systemctl": FAKE_SYSTEMCTL,
            "mariadb": FAKE_MARIADB,
            "mariadb-upgrade": FAKE_MARIADB_UPGRADE,
            "dnf": FAKE_DNF,
        }.items():
            path = cls.bin / name
            path.write_text(script, encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        cls.dnf_log = cls.base / "dnf.log"
        cls.mupgrade_log = cls.base / "mupgrade.log"
        cls.flush_log = cls.base / "flush.log"

        play_dir = cls.base / "playbooks"
        play_dir.mkdir()
        os.symlink(REPO / "playbooks" / "vars", play_dir / "vars")
        os.symlink(REPO / "playbooks" / "tasks", play_dir / "tasks")
        # Lockfile jest liczony wzgledem playbooks/ (`../versions/...`).
        os.symlink(REPO / "versions", cls.base / "versions")

        cls.inventory = cls.base / "inventory.yml"
        cls.inventory.write_text(
            yaml.safe_dump(
                {
                    "all": {
                        "vars": {
                            "ansible_connection": "local",
                            "ansible_become": False,
                            "ansible_python_interpreter": sys.executable,
                            "galera": {"nodes_expected": 3},
                            "cluster": {"name": "smoke-cluster"},
                        },
                        "children": {
                            "proxysql": {
                                "hosts": {
                                    "px1": {"upgrade_node_drained": TARGET_NODE},
                                    "px2": {"upgrade_node_drained": TARGET_NODE},
                                }
                            },
                            "galera": {
                                "hosts": {
                                    "gnode1": {"galera_node_address": "10.53.0.11"},
                                    TARGET_NODE: {"galera_node_address": TARGET_IP},
                                    "gnode3": {"galera_node_address": "10.53.0.13"},
                                }
                            },
                        },
                    }
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        cls.site = play_dir / "resume_site.yml"
        cls.install_site = play_dir / "install_only_site.yml"
        cls.build_sites()

    # --- fixture -----------------------------------------------------

    @classmethod
    def build_sites(cls):
        """Dwa warianty tego samego play: pelny i obciety po instalacji pakietow.

        Obciecie jest jedynym sposobem na WIERNE odtworzenie przerwania w fazie
        `install` bez recznego budowania dziennika: playbook sam zapisuje faze
        przed stopem, a konczy sie zaraz po przywroceniu konfiguracji.
        """
        source = load_plays()
        guard = play_named(source, "strażnik ścieżki")
        upgrade = play_named(source, "upgrade pakietów")

        for play in (guard, upgrade):
            # Atrapy potrzebuja nazwy hosta; `local` laczy sie z tej samej maszyny.
            play["environment"] = {"FAKE_MARIADB_HOST": "{{ inventory_hostname }}"}
            # Test biega jako zwykly uzytkownik (bez become): `owner: root` na
            # plikach w katalogu tymczasowym konczy sie chown EPERM. Wlasciciel
            # nie jest przedmiotem kontraktu wznowienia — kolejnosc i dowody sa.
            scrub_ownership(play)

        read_start = next(
            i for i, task in enumerate(guard["tasks"])
            if "ansible.builtin.package_facts" in task
        )
        guard["tasks"][read_start:read_start + 2] = [
            {
                "name": "SMOKE — wersja serwera z FAKE_INSTALLED zamiast RPM",
                "ansible.builtin.set_fact": {
                    "upgrade_installed_version": (
                        "{{ (lookup('ansible.builtin.env', 'FAKE_INSTALLED') | from_json)"
                        "[inventory_hostname] | default('brak') }}"
                    )
                },
            }
        ]

        tasks = []
        for task in upgrade["tasks"]:
            if task.get("ansible.builtin.dnf") is not None:
                replacement = {
                    "name": task["name"],
                    "ansible.builtin.copy": {
                        "dest": "${FIXTURE}/dnf.log",
                        "content": task["name"] + "\n",
                        "mode": "0644",
                    },
                }
                if "when" in task:
                    replacement["when"] = task["when"]
                task = replacement
            elif "ansible.builtin.include_tasks" in task and "selinux" in str(
                task.get("ansible.builtin.include_tasks")
            ):
                task = {
                    "name": task["name"],
                    "ansible.builtin.debug": {"msg": "SMOKE — polityka SELinux pominięta"},
                }
            tasks.append(task)
        upgrade["tasks"] = tasks

        cut = next(
            i for i, task in enumerate(upgrade["tasks"])
            if task.get("name") == CUT_AFTER
        ) + 1
        truncated = dict(upgrade, tasks=upgrade["tasks"][:cut])

        for path, plays in (
            (cls.site, [guard, upgrade]),
            (cls.install_site, [guard, truncated]),
        ):
            # Kolejnosc ma znaczenie: najpierw sciezki produkcyjne na nazwy
            # z placeholderem, dopiero potem placeholder na katalog testowy.
            text = yaml.safe_dump(plays, sort_keys=False)
            for original, name in PATHS.items():
                text = text.replace(original, name)
            path.write_text(
                text.replace("${FIXTURE}", str(cls.base)), encoding="utf-8"
            )

    def host_dir(self, host=TARGET_NODE):
        return self.base / "state" / host

    def reset(self, *, installed, repo_version, service):
        for name in ("dnf.log", "mupgrade.log", "flush.log"):
            (self.base / name).unlink(missing_ok=True)
        for host in GALERA_HOSTS:
            directory = self.host_dir(host)
            directory.mkdir(parents=True, exist_ok=True)
            for name in ("checkpoint.json", "server.cnf.preupgrade", "server.cnf"):
                (directory / name).unlink(missing_ok=True)
            (directory / "server.cnf").write_text(SERVER_CNF, encoding="utf-8")
            (directory / "mariadb.repo").write_text(
                "[mariadb-main]\nbaseurl = https://dlm.mariadb.com/repo/mariadb-server/"
                + repo_version
                + "/yum/rhel/9/x86_64\n",
                encoding="utf-8",
            )
            (self.unit_dir / host).write_text(
                service if host == TARGET_NODE else "active", encoding="utf-8"
            )
        self.installed = installed

    def run_play(self, *, site=None, version=TARGET_VERSION):
        env = os.environ.copy()
        env.update(
            {
                "PATH": str(self.bin) + os.pathsep + env.get("PATH", ""),
                "FAKE_UNIT_DIR": str(self.unit_dir),
                "FAKE_MUPGRADE_LOG": str(self.mupgrade_log),
                "FAKE_FLUSH_LOG": str(self.flush_log),
                "FAKE_SERVER_VERSION": version,
                "FAKE_INSTALLED": json.dumps(
                    {host: self.installed for host in GALERA_HOSTS}
                ),
                "ANSIBLE_CONFIG": str(self.base / "ansible.cfg"),
            }
        )
        return subprocess.run(
            [
                ANSIBLE_PLAYBOOK,
                "-i", str(self.inventory),
                str(site or self.site),
                "-e", "target_node=" + TARGET_NODE,
                "-e", "old_mariadb_version=" + SOURCE_VERSION,
                "-e", json.dumps({"versions": {"lock_file": LOCK_STAGE}}),
            ],
            capture_output=True, text=True, env=env,
            cwd=str(self.base / "playbooks"), timeout=240,
        )

    def checkpoint(self, host=TARGET_NODE):
        path = self.host_dir(host) / "checkpoint.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def tail(self, proc, lines=40):
        return "\n".join(proc.stdout.splitlines()[-lines:])

    def assert_blocked(self, proc, *, expect_service="inactive"):
        """Odmowa straznika przed drainem: zero operacji pakietowych i migracji.

        `expect_service` rozroznia dwa stany, oba poprawne: wezel zatrzymany
        przez przerwana operacje (`inactive`) oraz wezel nietkniety, ktory
        dzialal dalej, bo odmowa padla przed stopem (`active`).
        """
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("zablokowany przed drainem", proc.stdout, self.tail(proc))
        self.assertFalse(self.dnf_log.exists(), "operacja pakietowa bez dowodu")
        self.assertFalse(self.mupgrade_log.exists())
        self.assertFalse(self.flush_log.exists(), "flush przed stopem bez dowodu")
        self.assertEqual(
            (self.unit_dir / TARGET_NODE).read_text(), expect_service,
            "serwer nie moze zmienic stanu bez dowodu",
        )

    # --- przebiegi ----------------------------------------------------

    def test_fresh_run_writes_ready_checkpoint(self):
        """Punkt odniesienia: swiezy wezel zapisuje dziennik sam, w fazie ready."""
        self.reset(installed=SOURCE_VERSION, repo_version=SOURCE_VERSION, service="active")
        proc = self.run_play()
        self.assertEqual(proc.returncode, 0, self.tail(proc))
        saved = self.checkpoint()
        self.assertEqual(saved["phase"], "ready")
        self.assertTrue(self.dnf_log.exists())
        self.assertTrue(self.mupgrade_log.exists(), self.tail(proc))
        self.assertEqual((self.unit_dir / TARGET_NODE).read_text(), "active")
        operation = saved["operation"]
        self.assertEqual(operation["source"], SOURCE_VERSION)
        self.assertEqual(operation["target"], TARGET_VERSION)
        self.assertEqual(operation["node"], TARGET_NODE)
        self.assertEqual(operation["gcache"], "512M")
        # Suma w dzienniku opisuje kopie, ktora playbook sam przygotowal.
        import hashlib
        self.assertEqual(
            saved["sha256"],
            hashlib.sha256(
                (self.host_dir() / "server.cnf.preupgrade").read_bytes()
            ).hexdigest(),
        )

    def test_resume_after_ready_skips_package_operations(self):
        """Faza ready + nieuruchomiony serwer: zero dnf, dokonczona migracja."""
        self.reset(installed=SOURCE_VERSION, repo_version=SOURCE_VERSION, service="active")
        self.assertEqual(self.run_play().returncode, 0, "przebieg zalozycielski")
        # Przerwanie tuz po fazie `ready`, przed startem jednostki.
        (self.unit_dir / TARGET_NODE).write_text("inactive", encoding="utf-8")
        for stale in (self.dnf_log, self.mupgrade_log, self.flush_log):
            stale.unlink(missing_ok=True)
        self.installed = TARGET_VERSION
        (self.host_dir() / "mariadb.repo").write_text(
            "[mariadb-main]\nbaseurl = https://dlm.mariadb.com/repo/mariadb-server/"
            + TARGET_VERSION + "/yum/rhel/9/x86_64\n",
            encoding="utf-8",
        )

        proc = self.run_play()
        self.assertEqual(proc.returncode, 0, self.tail(proc))
        self.assertFalse(self.dnf_log.exists(), "faza ready nie moze wolac dnf")
        self.assertTrue(self.mupgrade_log.exists(), self.tail(proc))
        self.assertIn("--skip-write-binlog", self.mupgrade_log.read_text())
        self.assertEqual((self.unit_dir / TARGET_NODE).read_text(), "active")
        self.assertFalse(
            self.flush_log.exists(), "flush przed stopem po starcie nie ma sensu"
        )

    def test_resume_after_install_finishes_packages_then_migrates(self):
        """Faza install: pakiet juz wymieniony, serwer zatrzymany.

        Wznowienie musi dokonczyc instalacje, wystartowac, sprawdzic Synced
        i dopiero potem zmigrowac tabele.
        """
        self.reset(installed=SOURCE_VERSION, repo_version=SOURCE_VERSION, service="active")
        partial = self.run_play(site=self.install_site)
        self.assertEqual(partial.returncode, 0, self.tail(partial))
        saved = self.checkpoint()
        self.assertEqual(saved["phase"], "install")
        self.assertEqual((self.unit_dir / TARGET_NODE).read_text(), "inactive")

        (self.dnf_log).unlink(missing_ok=True)
        (self.mupgrade_log).unlink(missing_ok=True)
        self.installed = TARGET_VERSION
        (self.host_dir() / "mariadb.repo").write_text(
            "[mariadb-main]\nbaseurl = https://dlm.mariadb.com/repo/mariadb-server/"
            + TARGET_VERSION + "/yum/rhel/9/x86_64\n",
            encoding="utf-8",
        )

        proc = self.run_play()
        self.assertEqual(proc.returncode, 0, self.tail(proc))
        self.assertTrue(self.dnf_log.exists(), "wznowienie musi dokonczyc instalacje")
        self.assertIn("Instaluj pakiety docelowej serii", self.dnf_log.read_text())
        self.assertTrue(self.mupgrade_log.exists(), self.tail(proc))
        self.assertEqual((self.unit_dir / TARGET_NODE).read_text(), "active")
        self.assertLess(
            proc.stdout.index("Czekaj na powrót węzła do Synced"),
            proc.stdout.index("MariaDB-upgrade tabel systemowych"),
            "migracja tabel przed dowodem Synced",
        )
        self.assertLess(
            proc.stdout.index("Odśwież metadata repozytorium MariaDB"),
            proc.stdout.index("Instaluj pakiety docelowej serii"),
            "instalacja przed odswiezeniem metadanych repo",
        )

    def test_tampered_snapshot_blocks_before_any_package_operation(self):
        """Zmieniona kopia konfiguracji = utracony dowod, nie domyslenie."""
        self.reset(installed=SOURCE_VERSION, repo_version=SOURCE_VERSION, service="active")
        self.assertEqual(
            self.run_play(site=self.install_site).returncode, 0, "faza install"
        )
        for stale in (self.dnf_log, self.flush_log):
            stale.unlink(missing_ok=True)
        # Kopia zmieniona po zapisaniu dziennika (np. reczna edycja).
        (self.host_dir() / "server.cnf.preupgrade").write_text(
            SERVER_CNF.replace("gcache.size=512M", "gcache.size=4G"), encoding="utf-8"
        )
        self.assert_blocked(self.run_play())

    def test_foreign_checkpoint_blocks_before_any_package_operation(self):
        """Dziennik innej operacji (inny cel pinow) nie jest dowodem wznowienia."""
        self.reset(installed=SOURCE_VERSION, repo_version=SOURCE_VERSION, service="active")
        self.assertEqual(
            self.run_play(site=self.install_site).returncode, 0, "faza install"
        )
        for stale in (self.dnf_log, self.flush_log):
            stale.unlink(missing_ok=True)
        saved = self.checkpoint()
        saved["operation"]["target"] = "12.3.4"
        (self.host_dir() / "checkpoint.json").write_text(
            json.dumps(saved, sort_keys=True), encoding="utf-8"
        )
        self.assert_blocked(self.run_play())

    def test_fresh_node_without_checkpoint_still_requires_source_repo(self):
        """Bez dziennika licza sie RPM i repo na wersji podanej przez operatora."""
        self.reset(installed=TARGET_VERSION, repo_version=TARGET_VERSION, service="active")
        self.assert_blocked(self.run_play(), expect_service="active")


if __name__ == "__main__":
    unittest.main()
