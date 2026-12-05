"""Behavioral guards for the managed PMM backup bucket and restart obligation."""
import fcntl
import json
import os
import shlex
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

import jinja2
from jinja2.nativetypes import NativeEnvironment
import yaml


REPO = Path(__file__).resolve().parents[2]
PLAY = yaml.safe_load((REPO / "playbooks/platform_pmm_backup.yml").read_text())[0]
BACKUP_SCRIPT = REPO / "roles/infra_services/files/isa-pmm-backup.sh"
TASKS = {task["name"]: task for task in PLAY["tasks"][1]["block"]}
JINJA = NativeEnvironment(undefined=jinja2.StrictUndefined)
JINJA.filters["from_json"] = json.loads
JINJA.filters["bool"] = bool


def evaluate(expression, **context):
    return JINJA.from_string("{{ " + expression + " }}").render(**context)


class TestPmmBackupBucketOwnership(unittest.TestCase):
    def test_existing_unmarked_bucket_requires_explicit_adoption(self):
        guard = TASKS["Odmow pracy na istniejacym buckecie bez znacznika"]
        condition = guard["ansible.builtin.assert"]["that"][0]
        self.assertFalse(evaluate(condition, pmm_backup_bucket_stat={"rc": 0}))
        self.assertTrue(evaluate(condition, pmm_backup_bucket_stat={"rc": 1}))
        self.assertTrue(evaluate(condition, pmm_backup_bucket_stat={"rc": 0},
                                 pmm_backup_adopt_existing_bucket=True))

    def test_foreign_or_invalid_owner_never_passes_validation(self):
        conditions = TASKS["Potwierdz wlasciciela istniejacego bucketa PMM"]["ansible.builtin.assert"]["that"]
        for owner, expected in [
            ({"format_version": 1, "platform_name": "xenonv17"}, True),
            ({"format_version": 1, "platform_name": "foreign"}, False),
            ({"format_version": 2, "platform_name": "xenonv17"}, False),
        ]:
            with self.subTest(owner=owner):
                context = {"pmm_backup_owner_initial": {"stdout": json.dumps(owner)},
                           "platform": {"name": "xenonv17"}}
                self.assertEqual(all(evaluate(condition, **context) for condition in conditions), expected)

    def test_owner_marker_survives_backup_expiration_and_remains_readable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "objects.json"
            docker = root / "docker"
            docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "state_path = pathlib.Path(os.environ['FAKE_STORE'])\n"
                "state = json.loads(state_path.read_text()) if state_path.exists() else {'objects': {}}\n"
                "args = sys.argv[sys.argv.index('fake-mc') + 1:]\n"
                "if args[0] == 'pipe':\n"
                "    state['objects'][args[1]] = sys.stdin.read()\n"
                "elif args[0] == 'cat':\n"
                "    print(state['objects'][args[1]])\n"
                "elif args[:3] == ['ilm', 'rule', 'add']:\n"
                "    state['prefix'] = args[args.index('--prefix') + 1]\n"
                "else:\n"
                "    sys.exit(2)\n"
                "state_path.write_text(json.dumps(state))\n",
                encoding="utf-8",
            )
            docker.chmod(0o700)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", FAKE_STORE=str(store))
            context = {"pmm_backup_ws": {"path": td}, "pmm_backup_mc": "fake-mc",
                       "pmm_backup_bucket": "example", "pmm_backup_ilm_rules": [],
                       "pmm_backup": {"retention_days": 35}}

            def command(name):
                argv = TASKS[name]["ansible.builtin.command"]["argv"]
                return [str(JINJA.from_string(str(arg)).render(**context)) for arg in argv]

            marker = TASKS["Oznacz bucket PMM (nowy albo jawnie przejety)"]
            payload_template = jinja2.Environment(undefined=jinja2.StrictUndefined)
            payload_template.filters["to_json"] = json.dumps
            payload = payload_template.from_string(marker["ansible.builtin.command"]["stdin"]).render(
                platform={"name": "example"})
            written = subprocess.run(command(marker["name"]), input=payload,
                                     capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(written.returncode, 0, written.stderr)

            backup_key = "myminio/example/pmm-example-archive.tar.gz"
            state = json.loads(store.read_text(encoding="utf-8"))
            state["objects"][backup_key] = "backup"
            store.write_text(json.dumps(state), encoding="utf-8")

            rule = TASKS["Ustaw regule retencji (jedna regula, wygasanie po N dniach)"]
            shell = JINJA.from_string(rule["ansible.builtin.shell"]).render(**context)
            configured = subprocess.run(
                ["/bin/bash", "-ceu", 'PATH="$1:$PATH"\n' + shell, "--", str(root)],
                capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(configured.returncode, 0, configured.stderr)
            state = json.loads(store.read_text(encoding="utf-8"))
            marker_key = next(key for key in state["objects"] if key != backup_key)
            state["objects"] = {key: value for key, value in state["objects"].items()
                                if not key.split("/", 2)[-1].startswith(state["prefix"])}
            self.assertNotIn(backup_key, state["objects"], "backup must expire")
            self.assertIn(marker_key, state["objects"], "owner marker must not expire")
            store.write_text(json.dumps(state), encoding="utf-8")

            read_back = subprocess.run(
                command("Sprawdz zapis znacznika PMM przed zmianami ILM"),
                capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(read_back.returncode, 0, read_back.stderr)
            guard = TASKS["Wymagaj zgodnego znacznika PMM"]["ansible.builtin.assert"]["that"]
            self.assertTrue(all(evaluate(condition,
                                         pmm_backup_owner_final={"stdout": read_back.stdout},
                                         platform={"name": "example"}) for condition in guard))


class TestPmmBackupLifecycle(unittest.TestCase):
    def test_only_exact_enabled_prefix_and_days_converges(self):
        extract = TASKS["Wylicz obecne reguly retencji"]["ansible.builtin.set_fact"]["pmm_backup_ilm_rules"]
        change = TASKS["Ustaw regule retencji (jedna regula, wygasanie po N dniach)"]["when"]
        base = {"ID": "random", "Status": "Enabled", "Filter": {"Prefix": "pmm-"},
                "Expiration": {"Days": 35}}
        cases = [(base, False),
                 ({**base, "Status": "Disabled"}, True),
                 ({**base, "Filter": {"Prefix": "other-"}}, True),
                 ({**base, "Expiration": {"Days": 7}}, True)]
        for rule, needs_change in cases:
            with self.subTest(rule=rule):
                response = {"status": "success", "config": {"Rules": [rule]}}
                rules = JINJA.from_string(extract).render(
                    pmm_backup_ilm={"rc": 0}, pmm_backup_ilm_response=response)
                self.assertEqual(evaluate(change, pmm_backup_ilm_rules=rules,
                                          pmm_backup={"retention_days": 35}), needs_change)
        self.assertTrue(evaluate(change, pmm_backup_ilm_rules=[],
                                 pmm_backup={"retention_days": 35}))
        self.assertTrue(evaluate(change, pmm_backup_ilm_rules=[base, base],
                                 pmm_backup={"retention_days": 35}))

    def test_ilm_read_distinguishes_empty_configuration_from_failures(self):
        parse = TASKS["Rozpoznaj odpowiedz odczytu ILM"]["ansible.builtin.set_fact"]["pmm_backup_ilm_response"]
        guard = TASKS["Odmow zmiany ILM przy bledzie odczytu"]["ansible.builtin.assert"]["that"]
        extract = TASKS["Wylicz obecne reguly retencji"]["ansible.builtin.set_fact"]["pmm_backup_ilm_rules"]
        change = TASKS["Ustaw regule retencji (jedna regula, wygasanie po N dniach)"]["when"]
        rule = {"Status": "Enabled", "Filter": {"Prefix": "pmm-"},
                "Expiration": {"Days": 35}}
        absent = {"status": "error", "error": {
            "message": "Unable to get lifecycle",
            "cause": {"message": "The lifecycle configuration does not exist"}}}
        empty = {"status": "error", "error": {
            "message": "Unable to ls lifecycle configuration",
            "cause": {"message": "lifecycle configuration not set"}}}
        cases = [
            ("absent", 1, absent, True, True),
            ("empty", 1, empty, True, True),
            ("denied", 1, {"status": "error", "error": {
                "message": "Unable to get lifecycle", "cause": {"message": "Access Denied"}}}, False, False),
            ("transient", 1, {"status": "error", "error": {
                "message": "Unable to ls lifecycle configuration", "cause": {"message": "timed out"}}}, False, False),
            ("inconsistent", 0, absent, False, False),
            ("converged", 0, {"status": "success", "config": {"Rules": [rule]}}, True, False),
            ("drifted", 0, {"status": "success", "config": {"Rules": []}}, True, True),
        ]
        for label, rc, payload, permitted, mutate in cases:
            with self.subTest(label=label):
                read = {"rc": rc, "stdout": json.dumps(payload)}
                response = JINJA.from_string(parse).render(pmm_backup_ilm=read)
                allowed = all(evaluate(condition, pmm_backup_ilm=read,
                                       pmm_backup_ilm_response=response) for condition in guard)
                self.assertEqual(allowed, permitted)
                if allowed:
                    rules = JINJA.from_string(extract).render(
                        pmm_backup_ilm=read, pmm_backup_ilm_response=response)
                    self.assertEqual(evaluate(change, pmm_backup_ilm_rules=rules,
                                              pmm_backup={"retention_days": 35}), mutate)
        with self.assertRaises(ValueError):
            JINJA.from_string(parse).render(pmm_backup_ilm={"rc": 1, "stdout": "not JSON"})


class TestPmmBackupRestart(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.config = self.root / "config"
        self.config.mkdir(mode=0o700)
        self.config.joinpath("backup.env").write_text(
            "PMM_BACKUP_BUCKET=example\nPMM_BACKUP_PLATFORM=example\nPMM_BACKUP_MC_IMAGE=fake-mc\n",
            encoding="utf-8")
        self.metrics = self.root / "metrics"
        self.metrics.mkdir()
        self.lock = self.root / "lock"
        self.marker = self.config / Path(PLAY["vars"]["pmm_backup_restart_marker"]).name
        self.state = self.root / "state"
        self.state.write_text("running", encoding="utf-8")
        self.events = self.root / "events"
        self.events.touch()
        self.script = self.root / "backup.sh"
        script = BACKUP_SCRIPT.read_text(encoding="utf-8")
        for original, path in {
            str(Path(PLAY["vars"]["pmm_backup_restart_marker"]).parent): self.config,
            "/var/lib/isa-pmm-backup": self.root / "staging",
            "/usr/local/percona/pmm/collectors/textfile-collector/low-resolution": self.metrics,
            "/run/lock/isa-pmm-backup.lock": self.lock,
        }.items():
            self.assertIn(original, script)
            script = script.replace(original, shlex.quote(str(path)))
        self.script.write_text(script, encoding="utf-8")

        # No Docker daemon, GNU sync, or util-linux flock needed on the test runner.
        tool = self.root / "fake-tool"
        tool.write_text("#!/usr/bin/env python3\n" + textwrap.dedent("""\
            import fcntl
            import os
            import stat
            import sys
            import time
            from pathlib import Path

            root = Path(os.environ["PMM_FIXTURE"])
            marker = root / "config" / "restart-pending"
            state = root / "state"
            events = root / "events"
            tool = Path(sys.argv[0]).name
            args = sys.argv[1:]

            def record(event):
                with events.open("a", encoding="utf-8") as log:
                    log.write(event + "\\n")

            if tool == "flock":
                root.joinpath("lock-entered").touch()
                mode = fcntl.LOCK_NB if "-n" in args else 0
                fcntl.flock(int(args[-1]), fcntl.LOCK_EX | mode)
            elif tool == "sync":
                assert args == ["-f", str(marker.parent)], args
                record("sync:pending" if marker.exists() else "sync:clear")
                if marker.exists() and os.environ.get("FAIL_SYNC"):
                    sys.exit(29)
            elif args[:3] == ["inspect", "pmm-server", "--format"]:
                if args[3] == "{{.Config.Image}}":
                    print("fake-pmm")
                elif args[3] == "{{.State.Status}}":
                    print(state.read_text())
                else:
                    raise AssertionError(args)
            elif args == ["stop", "pmm-server"]:
                meta = marker.stat()
                assert meta.st_uid == os.geteuid() and stat.S_IMODE(meta.st_mode) == 0o600
                assert events.read_text().splitlines()[-1] == "sync:pending"
                record("stop")
                if os.environ.get("PAUSE_STOP"):
                    root.joinpath("stop-entered").touch()
                    deadline = time.monotonic() + 10
                    while not root.joinpath("stop-release").exists():
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                state.write_text("exited")
            elif args == ["start", "pmm-server"]:
                assert marker.exists()
                record("start")
                if os.environ.get("START_RESULT") == "error":
                    sys.exit(33)
                if os.environ.get("START_RESULT") != "not-running":
                    state.write_text("running")
            elif args == ["rm", "-f", "isa-pmm-backup-archive"]:
                running = root / "archive-running"
                if running.exists():
                    running.unlink()
                    record("cancel-archive")
            elif args[0] == "run" and "--entrypoint" in args:
                assert state.read_text() == "exited"
                record("archive")
                if os.environ.get("PAUSE_ARCHIVE"):
                    root.joinpath("archive-running").touch()
                    root.joinpath("archive-entered").touch()
                    time.sleep(10)
                sys.exit(27)
            else:
                raise AssertionError((tool, args))
            """), encoding="utf-8")
        tool.chmod(0o700)
        for name in ("docker", "flock", "sync"):
            self.root.joinpath(name).symlink_to(tool)
        self.env = dict(os.environ, PMM_FIXTURE=str(self.root), PATH=f"{self.root}:{os.environ['PATH']}")

    def run_backup(self, *args, **settings):
        return subprocess.run(["/bin/bash", str(self.script), *args], env={**self.env, **settings},
                              capture_output=True, text=True, timeout=10)

    def events_seen(self):
        return self.events.read_text(encoding="utf-8").splitlines()

    def wait_for(self, filename, process):
        deadline = time.monotonic() + 5
        while not (self.root / filename).exists():
            self.assertIsNone(process.poll(), f"backup exited before reaching {filename}")
            self.assertLess(time.monotonic(), deadline, f"backup never reached {filename}")
            time.sleep(0.01)

    def interrupt_during_stop(self, sig):
        with subprocess.Popen(
            ["/bin/bash", str(self.script)], env={**self.env, "PAUSE_STOP": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as backup:
            try:
                self.wait_for("stop-entered", backup)
                backup.send_signal(sig)
            finally:
                self.root.joinpath("stop-release").touch()
            _, stderr = backup.communicate(timeout=10)
        return backup.returncode, stderr

    def test_failed_archive_restores_pmm_and_clears_marker(self):
        result = self.run_backup()
        self.assertEqual(result.returncode, 27, result.stderr)
        self.assertEqual(self.state.read_text(), "running")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events_seen(), ["sync:pending", "stop", "archive", "start", "sync:clear"])

    def test_stop_is_not_attempted_when_sync_fails(self):
        result = self.run_backup(FAIL_SYNC="1")
        self.assertEqual(result.returncode, 29, result.stderr)
        self.assertEqual(self.state.read_text(), "running")
        self.assertEqual(self.events_seen(), ["sync:pending", "sync:clear"])

    def test_term_during_stop_restores_pmm_before_exiting(self):
        code, stderr = self.interrupt_during_stop(signal.SIGTERM)
        self.assertEqual(code, 143, stderr)
        self.assertEqual(self.state.read_text(), "running")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events_seen(), ["sync:pending", "stop", "start", "sync:clear"])

    def test_uncatchable_interruption_leaves_obligation_until_docker_confirms_running(self):
        code, stderr = self.interrupt_during_stop(signal.SIGKILL)
        self.assertEqual(code, -signal.SIGKILL, stderr)
        self.assertEqual(self.state.read_text(), "exited")
        self.assertTrue(self.marker.exists())
        self.config.joinpath("backup.env").unlink()  # Boot recovery is independent of backup configuration.

        for failure in ("error", "not-running"):
            with self.subTest(failure=failure):
                result = self.run_backup("--recover", START_RESULT=failure)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.marker.exists())
        result = self.run_backup("--recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state.read_text(), "running")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events_seen(), ["sync:pending", "stop", "start", "start", "start", "sync:clear"])

    def test_previously_stopped_pmm_is_not_started_without_an_obligation(self):
        self.state.write_text("exited")
        result = self.run_backup("--recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events_seen(), [])
        result = self.run_backup()
        self.assertEqual(result.returncode, 27, result.stderr)
        self.assertEqual(self.events_seen(), ["archive"])
        self.assertEqual(self.state.read_text(), "exited")
        self.assertFalse(self.marker.exists())

    def test_killed_archive_is_cancelled_before_post_stop_recovery_restarts_pmm(self):
        # systemd's final SIGKILL reaches the whole unit; the archive container keeps running.
        with subprocess.Popen(
            ["/bin/bash", str(self.script)], env={**self.env, "PAUSE_ARCHIVE": "1"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        ) as backup:
            self.wait_for("archive-entered", backup)
            os.killpg(backup.pid, signal.SIGKILL)
            backup.wait(timeout=10)
        self.assertTrue(self.marker.exists())

        result = self.run_backup("--recover")  # ExecStopPost
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state.read_text(), "running")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events_seen(),
                         ["sync:pending", "stop", "archive", "cancel-archive", "start", "sync:clear"])

    def test_recovery_rechecks_marker_after_waiting_for_live_backup_lock(self):
        self.marker.touch()
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with subprocess.Popen(
                ["/bin/bash", str(self.script), "--recover"], env=self.env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as recovery:
                try:
                    self.wait_for("lock-entered", recovery)
                    self.marker.unlink()
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                _, stderr = recovery.communicate(timeout=10)
        self.assertEqual(recovery.returncode, 0, stderr)
        self.assertEqual(self.events_seen(), [])


class TestPmmBackupUnitWiring(unittest.TestCase):
    def test_recovery_is_enabled_before_the_new_backup_script_and_timer(self):
        unit = TASKS["Jednostka wznowienia PMM po przerwaniu kopii"]["ansible.builtin.copy"]["content"]
        for setting in ("Requires=docker.service", "After=docker.service", "WantedBy=docker.service",
                        "ConditionPathExists={{ pmm_backup_restart_marker }}",
                        "ExecStart=/usr/local/sbin/isa-pmm-backup --recover"):
            self.assertIn(setting, unit.splitlines())
        enable = TASKS["Wlacz jednostke wznowienia PMM"]["ansible.builtin.systemd"]
        self.assertTrue(enable["enabled"])
        steps = list(TASKS)
        self.assertLess(steps.index("Wlacz jednostke wznowienia PMM"), steps.index("Skrypt kopii"))
        self.assertLess(steps.index("Skrypt kopii"), steps.index("Wlacz timer"))
        self.assertIn("Persistent=false", TASKS["Timer kopii"]["ansible.builtin.copy"]["content"].splitlines())
        service = TASKS["Jednostka uslugi kopii"]["ansible.builtin.copy"]["content"]
        self.assertIn("KillMode=mixed", service.splitlines())
        self.assertIn("ExecStopPost=/usr/local/sbin/isa-pmm-backup --recover", service.splitlines())

    def test_disable_stops_timer_then_service_but_preserves_recovery(self):
        steps = PLAY["tasks"][0]["block"]
        self.assertEqual(steps[0]["loop"], ["isa-pmm-backup.timer", "isa-pmm-backup.service"])
        self.assertEqual(steps[1]["ansible.builtin.systemd"]["state"], "stopped")
        self.assertEqual(set(steps[2]["loop"]), {"isa-pmm-backup.timer", "isa-pmm-backup.service"})
        self.assertEqual(steps[-1]["ansible.builtin.systemd"],
                         {"name": "isa-pmm-backup-recover.service", "state": "started"})
        self.assertEqual(steps[-1]["when"], "pmm_backup_restart_pending.stat.exists")


if __name__ == "__main__":
    unittest.main()
