"""Zawieszony SST ma wlasciciela deadline'u, a nie wisi w nieskonczonosc.

DEFEKT, KTORY TO ZAMYKA. `f5_join.yml` instalowal drop-in
`TimeoutStartSec=infinity`, a nastepnie startowal jednostke BLOKUJACO
(`ansible.builtin.systemd: state=started`). Wlasny bounded wait
(`until wsrep_local_state == 4`, retries/delay) stal ZA tym zadaniem, wiec przy
zawieszonym SST nigdy do niego nie docieral: `systemctl start` nie wracal,
bo dla `Type=notify` start konczy sie dopiero na `READY=1`, a `infinity`
wylacza logike timeoutu. Playbook wisial bez limitu i bez diagnostyki.

USTALENIA Z DOKUMENTACJI (nie z pomiaru):
* systemd, man 5 systemd.service, `TimeoutStartSec=`: "Configures the time to
  wait for start-up. (...) Pass 'infinity' to disable the timeout logic."
  Dla `Type=notify` start jest ukonczony, gdy uslugowy proces wysle "READY=1".
* Ansible, `ansible.builtin.systemd_service`, parametr `no_block`: "Do not
  synchronously wait for the requested operation to finish. Enqueued job will
  continue without Ansible blocking on its completion."
* Ansible, playbooks_loops, `until`: "The normal use case for `until` has to do
  with tasks that are likely to fail" — zadanie jest ponawiane mimo bledu
  i zglasza porazke dopiero po wyczerpaniu `retries`. Dlatego po odblokowaniu
  startu pierwsze proby (brak socketu) sa poprawnym stanem przejsciowym.

DLACZEGO `infinity` ZOSTAJE. MariaDB dokumentuje, ze od systemd 236 dziala
`EXTEND_TIMEOUT_USEC=` i "manual override of TimeoutStartSec is often
unnecessary" (starting-and-stopping-mariadb/systemd). Flota spelnia ten prog
(systemd 252, mariadbd 11.4.12). Mimo to zostawiamy `infinity`: skonczony
timeout oznaczalby, ze systemd ubija mariadbd w trakcie transferu danych, gdyby
przedluzanie z jakiegokolwiek powodu nie zadzialalo. Deadline nalezy do
playbooka, ktory potrafi zebrac diagnostyke; systemd ma nie zabijac SST.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.unit.test_cluster_upgrade_node import (
    ANSIBLE_PLAYBOOK,
    INVENTORY,
    REPO,
    deep_replace,
    play_named,
    tail,
)

JOIN = REPO / "playbooks" / "f5_join.yml"


def _flatten(tasks):
    """Zadania z blokow block/rescue/always, w kolejnosci wystepowania."""
    out = []
    for task in tasks or []:
        out.append(task)
        for key in ("block", "rescue", "always"):
            if isinstance(task.get(key), list):
                out.extend(_flatten(task[key]))
    return out


class JoinDeadlineOwnershipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plays = yaml.safe_load(JOIN.read_text(encoding="utf-8"))
        cls.tasks = []
        for play in plays:
            cls.tasks.extend(_flatten(play.get("tasks")))
        cls.text = JOIN.read_text(encoding="utf-8")

    def _systemd_start_tasks(self):
        found = []
        for task in self.tasks:
            for key in ("ansible.builtin.systemd", "ansible.builtin.systemd_service", "systemd"):
                spec = task.get(key)
                if isinstance(spec, dict) and spec.get("state") == "started":
                    found.append((task, spec))
        return found

    def test_start_of_joining_node_does_not_block(self):
        starts = self._systemd_start_tasks()
        self.assertTrue(starts, "brak zadania startujacego mariadb w f5_join.yml")
        for task, spec in starts:
            self.assertTrue(
                spec.get("no_block"),
                f"zadanie {task.get('name')!r} startuje jednostke blokujaco; "
                "przy TimeoutStartSec=infinity zawieszony SST nigdy nie oddaje sterowania "
                "do bounded waita ponizej",
            )

    def test_bounded_wait_runs_after_start_and_has_finite_deadline(self):
        names = [t.get("name", "") for t in self.tasks]
        start_idx = next(
            i for i, t in enumerate(self.tasks)
            if any(
                isinstance(t.get(k), dict) and t[k].get("state") == "started"
                for k in ("ansible.builtin.systemd", "ansible.builtin.systemd_service", "systemd")
            )
        )
        wait = [(i, t) for i, t in enumerate(self.tasks) if t.get("until")]
        self.assertTrue(wait, "brak bounded waita na stan Synced")
        wait_idx, wait_task = wait[0]
        self.assertGreater(
            wait_idx, start_idx,
            f"bounded wait musi stac PO starcie; kolejnosc zadan: {names}",
        )
        retries = wait_task.get("retries")
        self.assertIsNotNone(retries, "bounded wait bez `retries` to brak deadline'u")
        self.assertNotIn(
            str(retries).lower(), ("infinity", "-1", "0"),
            "deadline musi byc skonczony",
        )

    def test_exceeded_deadline_produces_diagnostics(self):
        """Sam blad 'until nie spelnione' nie mowi, CZY i CZEMU SST utknal."""
        rescue_tasks = []
        for play in yaml.safe_load(self.text):
            for task in play.get("tasks") or []:
                if isinstance(task.get("rescue"), list):
                    rescue_tasks.extend(_flatten(task["rescue"]))
        self.assertTrue(
            rescue_tasks,
            "przekroczony deadline musi zebrac diagnostyke, nie tylko zwrocic blad",
        )
        blob = yaml.safe_dump(rescue_tasks)
        for probe in ("systemctl", "journalctl", "wsrep_local_state"):
            self.assertIn(
                probe, blob,
                f"diagnostyka po przekroczeniu okna SST nie zbiera {probe!r}",
            )


class SystemdMustNotKillTransferTests(unittest.TestCase):
    def test_dropin_keeps_timeout_disabled_for_systemd(self):
        """Skonczony TimeoutStartSec = systemd ubija mariadbd w polowie transferu."""
        text = JOIN.read_text(encoding="utf-8")
        self.assertIn(
            "TimeoutStartSec=infinity", text,
            "deadline nalezy do playbooka; systemd nie moze przerywac SST w trakcie",
        )


# Real Ansible modules against a local systemctl shim. A queued restart can
# leave the old instance answering; a queued start after a completed stop
# stays activating here forever, to exercise the playbook's finite wait.
FAKE_SYSTEMCTL = """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_UNIT_STATE"])
flags = sys.argv[1:]
if "show" in flags:
    print("LoadState=loaded")
    print("ActiveState=" + state.read_text())
elif "stop" in flags and "--no-block" not in flags:
    state.write_text("inactive")
elif "start" in flags and "--no-block" in flags:
    state.write_text("activating")
elif "restart" in flags and "--no-block" in flags:
    pass
else:
    sys.exit("fixture: start/restart must be nonblocking and stop must be synchronous")
"""

FAKE_MARIADB = r"""#!/usr/bin/env python3
import os
import sys
from pathlib import Path

if Path(os.environ["FAKE_UNIT_STATE"]).read_text() != "active":
    sys.exit("fixture: MariaDB not ready")
if sys.argv[-1].endswith("Variable_name='wsrep_local_state'"):
    print("wsrep_local_state\t4")
else:
    print(os.environ["FAKE_WSREP"])
"""


@unittest.skipIf(ANSIBLE_PLAYBOOK is None, "ansible-playbook not on PATH")
class MariaDBStartupPlayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="galera-start-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for command, script in {
            "systemctl": FAKE_SYSTEMCTL,
            "mariadb": FAKE_MARIADB,
            "mariadbd": "#!/bin/sh\nprintf '%s\\n' fake-version\n",
            "mariadb-upgrade": '#!/bin/sh\ntouch "$FAKE_UNIT_STATE.migrated"\n',
        }.items():
            # Shell and Python shims share a per-host state path.
            executable = self.root / command
            executable.write_text(script)
            executable.chmod(0o755)
        for host in ("gnode1", "gnode2", "gnode3"):
            (self.root / host).write_text("active")
        (self.root / "tasks").symlink_to(REPO / "playbooks/tasks")
        (self.root / "f12_apply_patch.yml").symlink_to(REPO / "playbooks/f12_apply_patch.yml")
        (self.root / "inventory.yml").write_text(yaml.safe_dump(INVENTORY, sort_keys=False))

    def run_plays(self, plays, *args, **wsrep):
        for play in plays:
            play["environment"] = {"FAKE_UNIT_STATE": str(self.root / "{{ inventory_hostname }}")}
            play["gather_facts"] = False
        path = self.root / "site.yml"
        path.write_text(yaml.safe_dump(plays))
        stdout_vars = {
            "wsrep_local_state": "4",
            "wsrep_cluster_status": "Primary",
            "wsrep_ready": "ON",
            "wsrep_cluster_size": "3",
        }
        stdout_vars.update(wsrep)
        return subprocess.run(
            [ANSIBLE_PLAYBOOK, "-i", str(self.root / "inventory.yml"), str(path), *args],
            cwd=self.root, capture_output=True, text=True, timeout=20,
            env={
                **os.environ,
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "FAKE_WSREP": "\n".join(f"{name}\t{value}" for name, value in stdout_vars.items()),
            },
        )

    def test_already_synced_still_requires_primary_ready_and_progressive_size(self):
        play = play_named(yaml.safe_load(JOIN.read_text()), "dołącz węzły do Primary Component")
        # A regression that rewrites the drop-in must stay inside the fixture.
        play = deep_replace(
            play, "/etc/systemd/system/mariadb.service.d", str(self.root / "mariadb.service.d")
        )
        args = ("--limit", "gnode2", "-e", "galera_node_idx=2")
        good = self.run_plays([play], *args, wsrep_cluster_size="2")
        self.assertEqual(good.returncode, 0, tail(good.stdout + good.stderr))
        for bad in (
            {"wsrep_cluster_status": "Non-Primary"},
            {"wsrep_ready": "OFF"},
            {"wsrep_cluster_size": "1"},
            {"wsrep_local_state": "3"},
        ):
            with self.subTest(bad=bad):
                proc = self.run_plays([play], *args, **bad)
                self.assertNotEqual(proc.returncode, 0, tail(proc.stdout + proc.stderr))
                self.assertIn("nie osiągnął stanu Synced/Primary/ready", proc.stdout)
        self.assertFalse((self.root / "mariadb.service.d").exists(), "healthy startup was reconfigured")

    def test_rolling_restart_and_patch_do_not_accept_the_old_process(self):
        # A stale socket path does not prove a new MariaDB process is ready.
        socket = self.root / "mysql.sock"
        socket.touch()
        for filename, title in (
            ("f12_rolling_restart.yml", "rolling restart non-writer"),
            ("f12_patch.yml", "canary patch (non-writer"),
        ):
            with self.subTest(play=filename):
                (self.root / "gnode2").write_text("active")
                play = play_named(yaml.safe_load((REPO / "playbooks" / filename).read_text()), title)
                play = deep_replace(play, "/var/lib/mysql/mysql.sock", str(socket))
                proc = self.run_plays(
                    [play], "-e", "f12_writer_host=gnode1", "-e", "f12_patch_canary=gnode2",
                    "-e", "f12_galera_patch_command=/usr/bin/true", "-e", "health_retries=1",
                    "-e", "health_delay=0",
                )
                logs = tail(proc.stdout + proc.stderr)
                self.assertNotEqual(proc.returncode, 0, logs)
                self.assertIn("fixture: MariaDB not ready", proc.stdout, logs)
                self.assertEqual((self.root / "gnode2").read_text(), "activating", logs)
                self.assertEqual((self.root / "gnode3").read_text(), "active", logs)

    def test_major_upgrade_start_reaches_deadline_and_does_not_undrain(self):
        (self.root / "gnode2").write_text("inactive")
        source = yaml.safe_load((REPO / "playbooks/cluster_upgrade_node.yml").read_text())
        play = play_named(source, "upgrade pakietów")
        play.pop("vars_files")
        start = next(
            i for i, task in enumerate(play["tasks"]) if any(
                task.get(module, {}).get("state") == "started"
                for module in ("ansible.builtin.systemd", "ansible.builtin.systemd_service")
            )
        )
        # Package operations are outside the deadline regression.
        play["tasks"] = play["tasks"][start:]
        next(task for task in play["tasks"] if "until" in task).update(retries=1, delay=0)
        undrain_marker = {"hosts": "proxysql", "tasks": [{"ansible.builtin.debug": {"msg": "MAY UNDRAIN"}}]}
        proc = self.run_plays([play, undrain_marker], "-e", "target_node=gnode2")
        logs = tail(proc.stdout + proc.stderr)
        self.assertNotEqual(proc.returncode, 0, logs)
        self.assertIn("fixture: MariaDB not ready", proc.stdout, logs)
        self.assertEqual((self.root / "gnode2").read_text(), "activating", logs)
        self.assertFalse((self.root / "gnode2.migrated").exists())
        self.assertNotIn("MAY UNDRAIN", proc.stdout)


if __name__ == "__main__":
    unittest.main()
