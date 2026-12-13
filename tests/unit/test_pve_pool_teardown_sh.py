"""Testy kontraktu skryptu tools/pve-pool-teardown.sh.

POWSTALY PO AUDYCIE 2026-09-07, ktory odtworzyl dwa realne defekty
(reprodukcje w sandboxie z atrapami terraform/curl — zero ruchu sieciowego):

  1. Nieczytelny `terraform output` (backend/lock/state) zostawial `managed`
     PUSTY, wiec zywa flota kwalifikowala sie jako "sieroty" — CONFIRM kasowal
     cala flote. Kontrakt: stan nieodczytalny = odmowa przed raportem.
  2. Odpowiedz DELETE (UPID) byla odrzucana i "skasowana" drukowano dla
     zadania, ktore moglo wlasnie padnac. Kontrakt: status zadania jest
     odpytywany i porazka taska konczy skrypt niezerem.
Testy uruchamiaja skrypt NAPRADE, z atrapami `terraform` i `curl` na PATH.
"""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tools" / "pve-pool-teardown.sh"

FAKE_TERRAFORM_OK = """#!/bin/sh
case "$*" in
  *output*) printf '{"zyska1":{"vmid":10040},"zyska2":{"vmid":10041}}' ;;
esac
exit 0
"""

FAKE_TERRAFORM_BROKEN = """#!/bin/sh
echo "state backend unavailable" >&2
exit 1
"""

FAKE_CURL = """#!/usr/bin/env python3
import json, os, sys

argv = sys.argv[1:]
with open(os.environ["CURL_LOG"], "a") as log:
    log.write(json.dumps(argv) + "\\n")

if any("/cluster/resources" in a for a in argv):
    # Odczyt #1 to RAPORT (widzi sierote), kolejne to REWALIDACJA przed akcja
    # destrukcyjna. Rozdzielenie licznikiem pozwala zasymulowac swiat, ktory
    # zmienil sie miedzy raportem a kasowaniem — inaczej atrapa zakladalaby
    # z gory, ze nic sie nie zmienilo, i nie mierzylaby tego kontraktu.
    counter = os.environ.get("RESOURCES_COUNTER")
    seen = 0
    if counter:
        if os.path.exists(counter):
            seen = int(open(counter).read().strip() or "0")
        with open(counter, "w") as fh:
            fh.write(str(seen + 1))

    if seen >= 1 and os.environ.get("RESOURCES_BROKEN_AFTER_REPORT") == "1":
        print("<html>500 Internal Server Error</html>")
        sys.exit(0)

    pool = os.environ.get("POOL_NAME", "claude-isa")
    orphan = {"vmid": 9999, "node": "pve", "name": "orphan", "status": "stopped",
              "pool": pool}
    if seen >= 1:
        mode = os.environ.get("DRIFT_MODE", "stable")
        if mode == "gone":
            orphan = None
        elif mode == "renamed":
            orphan = dict(orphan, name="nowa-maszyna")
        elif mode == "other-pool":
            orphan = dict(orphan, pool="inna-pula")
        elif mode == "other-node":
            orphan = dict(orphan, node="pve2")

    data = [{"vmid": 10040, "node": "pve", "name": "managed", "status": "stopped",
             "pool": pool}]
    if orphan is not None:
        data.append(orphan)
    print(json.dumps({"data": data}))
    sys.exit(0)

if any("/tasks/" in a and "/status" in a for a in argv):
    print(json.dumps({"data": {"status": os.environ.get("TASK_STATUS", "stopped"),
                               "exitstatus": os.environ.get("TASK_EXITSTATUS", "OK")}}))
    sys.exit(0)

if any("/qemu/9999" in a for a in argv):
    stop = os.environ["CURL_LOG"] + ".stop"
    if any(a.endswith("/status/current") for a in argv):
        key = "POWER_AFTER_STOP" if os.path.exists(stop) else "POWER_BEFORE_STOP"
        print(json.dumps({"data": {"status": os.environ.get(key, "stopped")}}))
    elif any(a.endswith("/status/stop") for a in argv):
        with open(stop, "w"):
            pass
        print(json.dumps({"data": os.environ.get("STOP_UPID", "UPID:pve:stop")}))
    elif "DELETE" in argv:
        print(json.dumps({"data": os.environ.get("DELETE_UPID", "UPID:pve:pending")}))
    else:
        sys.exit("unexpected VM request")
    sys.exit(0)

print(json.dumps({"data": "UPID:pve:other"}))
"""


def _write_executable(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class PoolTeardownHarness:
    def __init__(self, terraform_body):
        self.workdir = Path(tempfile.mkdtemp(prefix="pool-teardown-"))
        (self.workdir / "tools").mkdir()
        (self.workdir / "terraform" / "tenant").mkdir(parents=True)
        bin_dir = self.workdir / "bin"
        bin_dir.mkdir()
        (self.workdir / "terraform" / "tenant" / "main.tf").write_text("# atrapa\n")
        self.curl_log = self.workdir / "calls.jsonl"
        self.curl_log.write_text("", encoding="utf-8")
        _write_executable(bin_dir / "terraform", terraform_body)
        _write_executable(bin_dir / "curl", FAKE_CURL)
        (self.workdir / "tools" / "pve-pool-teardown.sh").write_bytes(
            (REPO / "tools" / "pve-pool-teardown.sh").read_bytes()
        )

    def run(self, env_extra=None):
        env = {
            "PATH": f"{self.workdir / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "PROXMOX_VE_ENDPOINT": "https://never.invalid:8006",
            "PROXMOX_VE_API_TOKEN": "root@pam!test=secret",
            "FLEET_POOL": "claude-isa",
            "CURL_LOG": str(self.curl_log),
            "RESOURCES_COUNTER": str(self.curl_log) + ".resources",
        }
        env.update(env_extra or {})
        proc = subprocess.run(
            ["bash", str(self.workdir / "tools" / "pve-pool-teardown.sh")],
            capture_output=True, text=True, env=env, timeout=30,
        )
        calls = [json.loads(line) for line in self.curl_log.read_text().splitlines()]
        return proc, calls

    def cleanup(self):
        import shutil
        shutil.rmtree(self.workdir, ignore_errors=True)


class PoolTeardownContractTests(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "harness", None) is not None:
            self.harness.cleanup()

    def test_missing_pool_refuses_before_network(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({"FLEET_POOL": "", "CONFIRM_POOL": "claude-isa"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FLEET_POOL", proc.stderr)
        self.assertEqual(calls, [])

    def test_alternative_pool_scopes_deletion(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "FLEET_POOL": "customer-west",
            "POOL_NAME": "customer-west",
            "CONFIRM_POOL": "customer-west",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len([c for c in calls if "DELETE" in c]), 1)

    def test_unreadable_terraform_output_aborts_before_any_delete(self):
        """Atrapa terraform rc=1: skrypt MUSI odmowic i NIE wolno mu wyslac DELETE."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_BROKEN)
        proc, calls = self.harness.run({"CONFIRM_POOL": "claude-isa"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nieczytelny", proc.stderr)
        deletes = [c for c in calls if "DELETE" in c]
        self.assertEqual(deletes, [], "DELETE przy nieodczytanym stanie = katastrofa floty")

    def test_delete_requires_exact_pool_confirmation(self):
        """CONFIRM=yes (stary odruch) NIE kasuje; wymagane powtorzenie nazwy puli."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({"CONFIRM": "yes"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CONFIRM_POOL='claude-isa'", proc.stderr)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_wrong_pool_confirmation_refuses(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({"CONFIRM_POOL": "inna-pula"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_failed_delete_task_fails_the_run(self):
        """UPID zwrocony, ale task konczy sie bledem: rc MUSI byc niezerowe
        i banner nie wolno oglosic sukcesu."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "DELETE_UPID": "UPID:pve:failing",
            "TASK_STATUS": "stopped",
            "TASK_EXITSTATUS": "ERR-delete-failed",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("zakonczone bledem", proc.stderr + proc.stdout)

    def test_orphan_that_vanished_before_deletion_is_skipped_not_killed(self):
        """Maszyna zniknela miedzy raportem a kasowaniem: nie ma czego usuwac,
        wiec przebieg konczy sie sukcesem, ale bez zadnego DELETE na ten VMID."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "DRIFT_MODE": "gone",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("juz nie istnieje", proc.stdout)
        deletes = [c for c in calls if "DELETE" in c]
        self.assertEqual(deletes, [], "DELETE na nieistniejaca maszyne")

    def test_vmid_reused_by_another_machine_is_never_deleted(self):
        """Vmid 9999 należy teraz do INNEJ maszyny. Kasowanie wolumenu pod tym
        numerem zabralo by dane obcej maszyny — skrypt MUSI odmowic."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "DRIFT_MODE": "renamed",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("NIE kasuje obcej maszyny", proc.stderr)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_machine_moved_out_of_the_pool_is_not_deleted(self):
        """Maszyna wypadla z puli (przejeta) — nie jest juz sierota tej puli."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "DRIFT_MODE": "other-pool",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("NIE kasuje obcej maszyny", proc.stderr)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_machine_migrated_to_another_node_is_not_deleted(self):
        """Ten sam VMID, inny wezel: DELETE celowalby w inny obiekt."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "DRIFT_MODE": "other-node",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("NIE kasuje obcej maszyny", proc.stderr)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_stable_orphan_is_still_deleted(self):
        """Kontrola pozytywna: bez zmiany tozsamosci kasowanie nadal dziala."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({"CONFIRM_POOL": "claude-isa"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("skasowana", proc.stdout)
        deletes = [c for c in calls if "DELETE" in c]
        self.assertEqual(len(deletes), 1, deletes)

    def test_orphan_started_after_report_is_stopped_and_verified_before_delete(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "POWER_BEFORE_STOP": "running",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        vm_calls = [c[-1].split("/nodes/pve/", 1)[1] for c in calls
                    if "/qemu/9999" in c[-1] or "/tasks/" in c[-1]]
        self.assertEqual(vm_calls, [
            "qemu/9999/status/current",
            "qemu/9999/status/stop",
            "tasks/UPID%3Apve%3Astop/status",
            "qemu/9999/status/current",
            "qemu/9999?purge=1&destroy-unreferenced-disks=1",
            "tasks/UPID%3Apve%3Apending/status",
        ])

    def test_stop_without_task_confirmation_forbids_delete(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa", "POWER_BEFORE_STOP": "running", "STOP_UPID": "",
        })
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_failed_stop_task_forbids_delete(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa", "POWER_BEFORE_STOP": "running",
            "TASK_EXITSTATUS": "ERR-stop-failed",
        })
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_orphan_running_after_stop_forbids_delete(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa", "POWER_BEFORE_STOP": "running",
            "POWER_AFTER_STOP": "running",
        })
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_unknown_power_state_forbids_stop_and_delete(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa", "POWER_BEFORE_STOP": "",
        })
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c for c in calls if "POST" in c or "DELETE" in c], [])

    def test_unreadable_revalidation_refuses_to_delete(self):
        """Nieparsowalna odpowiedz API przy rewalidacji: nie wiemy, co kasujemy
        — przebieg MUSI sie zatrzymac, zanim cokolwiek zniknie."""
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({
            "CONFIRM_POOL": "claude-isa",
            "RESOURCES_BROKEN_AFTER_REPORT": "1",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nie udalo sie ustalic tozsamosci", proc.stderr)
        self.assertEqual([c for c in calls if "DELETE" in c], [])

    def test_report_mode_never_deletes(self):
        self.harness = PoolTeardownHarness(FAKE_TERRAFORM_OK)
        proc, calls = self.harness.run({})
        self.assertNotEqual(proc.returncode, 0, "brak potwierdzenia = rc != 0")
        self.assertIn("9999", proc.stdout)
        self.assertEqual([c for c in calls if "DELETE" in c], [])


if __name__ == "__main__":
    unittest.main()
