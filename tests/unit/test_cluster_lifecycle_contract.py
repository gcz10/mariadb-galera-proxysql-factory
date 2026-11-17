"""Cold-recovery selection and refusal behavior, plus existing lifecycle guards."""

import base64
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[2]
JOIN_PLAYBOOK = REPO / "playbooks" / "f5_join.yml"



def makefile_text():
    return (REPO / "Makefile").read_text(encoding="utf-8")


def phony_blob(text):
    """Calosc deklaracji .PHONY (wielolinijkowej, z kontynuacjami \\)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(".PHONY:"):
            blob = []
            current = line
            while True:
                blob.append(current.rstrip("\\").strip())
                if not current.endswith("\\"):
                    break
                current = lines[index + len(blob)]
            return " ".join(blob)
    return None


def parse_makefile(text):
    """Zwroc (targety_zdefiniowane, recepty: target -> logiczne linie recepty).

    Logiczna linia = kontynuacje (konczace sie backslashem) sklejone w jedna,
    tak jak widzi je shell. Zmienne (`x = ...`, `x ?= ...`) nie sa targetami.
    """
    defined = set()
    recipes = {}
    current = None
    pending = None
    for raw in text.splitlines():
        if raw.startswith("\t"):
            line = raw[1:]
            if pending is not None:
                pending += " " + line.rstrip("\\").strip()
            else:
                pending = line.rstrip("\\").strip()
            if not raw.endswith("\\"):
                if current is not None and pending:
                    recipes[current].append(pending)
                pending = None
            continue
        pending = None
        # target: tylko gdy po nazwie nastepuje ':' i to nie jest przypisanie.
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*):(?!=)\s*", raw)
        if match and not re.match(r"^[^:=]+[:?+]?=", raw):
            current = match.group(1)
            defined.add(current)
            recipes.setdefault(current, [])
    return defined, recipes


def sub_make_targets(lines):
    """Kolejnosc celow wywolywanych przez $(MAKE) w receptach."""
    invoked = []
    for line in lines:
        for match in re.finditer(r"\$\(MAKE\)\s+([A-Za-z0-9_.-]+)", line):
            invoked.append(match.group(1))
    return invoked




class ClusterRecoverMakefileContractTests(unittest.TestCase):
    def setUp(self):
        self.text = makefile_text()
        _, recipes = parse_makefile(self.text)
        self.lines = recipes.get("cluster-recover", [])
        self.joined = "\n".join(self.lines)

    def test_target_exists_and_is_phony(self):
        self.assertTrue(self.lines, "cluster-recover musi istniec z niepusta recepta")
        phony = phony_blob(self.text)
        self.assertIn("cluster-recover", phony, "cluster-recover musi byc w .PHONY")
        self.assertNotIn(
            "cluster-restart",
            parse_makefile(self.text)[0],
            "mylaca nazwa cluster-restart nie moze zostac jako alias",
        )

    def test_is_cluster_and_confirm_gated(self):
        self.assertIn("$(cluster_guard)", self.joined)
        self.assertIn(
            'test "$(CONFIRM)" = "yes"',
            self.joined,
            "cold recovery jest destrukcyjne — wymaga CONFIRM=yes",
        )

    def test_uses_dedicated_stop_and_selection_playbook(self):
        self.assertIn("playbooks/cluster_recover.yml", self.joined)

    def test_passes_state_file_run_id_and_bootstrap_override(self):
        self.assertIn(
            'recover_state_file="$(RECOVER_STATE_FILE)"',
            self.joined,
            "playbook zapisuje wybor do jawnej sciezki odczytywanej przez verifier",
        )
        self.assertIn(
            'recover_run_id="$(RECOVER_RUN_ID)"',
            self.joined,
            "playbook i verifier musza dzielic identyfikator biezacego przebiegu",
        )
        self.assertIn(
            "-e recover_bootstrap_node=$(BOOTSTRAP_NODE)",
            self.joined,
            "BOOTSTRAP_NODE operatora musi trafic do playbooka jako jawny override",
        )

    def test_bootstrap_node_is_verified_after_selection_playbook(self):
        active_make = "\n".join(
            line
            for line in self.text.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotRegex(
            active_make,
            r"\$\(\s*shell\s+cat\b",
            "$(shell cat ...) jest rozwijane przed powstaniem pliku stanu",
        )
        self.assertIn("verify-recovery-state.py", self.joined)
        self.assertIn("$(RECOVER_NODE_FILE)", self.joined)
        self.assertNotIn('cat "$(RECOVER_STATE_FILE)"', self.joined)
        self.assertIn(
            'bootstrap_node=$$(cat "$(RECOVER_NODE_FILE)")',
            self.joined,
            "bootstrap dostaje dopiero zweryfikowany wybor biezacego przebiegu",
        )
        self.assertIn(
            'join_bootstrap_node=$$(cat "$(RECOVER_NODE_FILE)")',
            self.joined,
            "join reuse'uje ten sam zweryfikowany wybor",
        )

    def test_reuses_canonical_bootstrap_playbook(self):
        invoked = sub_make_targets(self.lines)
        self.assertIn(
            "cluster-bootstrap",
            invoked,
            "recovery reuse'uje istniejacy cel cluster-bootstrap (kanoniczny bootstrap.yml)",
        )
        self.assertIn("bootstrap_node=", self.joined, "wybrany wezel idzie do bootstrap.yml jako bootstrap_node")
        self.assertIn(
            "bootstrap_confirm_all_down=true",
            self.joined,
            "po potwierdzeniu awarii bootstrap dostaje bootstrap_confirm_all_down=true",
        )
        self.assertNotIn("--wsrep-new-cluster", self.joined)
        self.assertNotIn("galera_new_cluster", self.joined)

    def test_join_and_health_after_bootstrap(self):
        invoked = sub_make_targets(self.lines)
        self.assertIn("cluster-join", invoked)
        self.assertLess(
            invoked.index("cluster-bootstrap"),
            invoked.index("cluster-join"),
            "join nastepuje po bootstrap",
        )
        self.assertEqual(invoked[-1], "cluster-health", "recovery konczy sie kontrola zdrowia")


class ClusterRecoverPlaybookContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = REPO / "playbooks" / "cluster_recover.yml"
        cls.raw = cls.path.read_text(encoding="utf-8")
        cls.plays = yaml.safe_load(cls.raw)

    def play_text(self, play):
        return yaml.safe_dump(play)

    def find_play(self, needle):
        for index, play in enumerate(self.plays):
            if needle in self.play_text(play):
                return index
        return None

    # Play zatrzymania szukamy po STRUKTURZE zadania, nie po komendzie. Dawna
    # kotwica brzmiala `pkill -x mariadbd`, czyli komenda sciezki kontenerowej;
    # gdy ta sciezka znikla, kontrakt przestal cokolwiek sprawdzac, zamiast
    # upasc na braku serial:1. Pytamy wiec o modul uslugi i docelowy stan.
    def find_stop_play(self):
        modules = (
            "ansible.builtin.systemd",
            "ansible.builtin.systemd_service",
            "ansible.builtin.service",
        )
        for index, play in enumerate(self.plays):
            for task in play.get("tasks") or []:
                for module in modules:
                    spec = task.get(module)
                    if not isinstance(spec, dict):
                        continue
                    if "mariadb" in str(spec.get("name", "")) and str(spec.get("state", "")) == "stopped":
                        return index
        return None

    def test_playbook_exists_and_parses(self):
        self.assertTrue(self.plays, "cluster_recover.yml musi byc poprawnym playbookiem")

    def test_no_duplicated_bootstrap_logic(self):
        self.assertNotIn("--wsrep-new-cluster", self.raw)
        self.assertNotIn("galera_new_cluster", self.raw)

    def test_playbook_has_confirm_guard_before_any_probe(self):
        probe_index = self.find_play("galera_state_probe.yml")
        probe_play = self.plays[probe_index]
        self.assertIn("pre_tasks", probe_play)
        self.assertIn("confirm is defined", self.play_text(probe_play))
        self.assertIn("confirm | bool", self.play_text(probe_play))

    def test_live_primary_guard_precedes_stop(self):
        probe_index = self.find_play("galera_state_probe.yml")
        stop_index = self.find_stop_play()
        self.assertIsNotNone(probe_index, "playbook musi sondowac stan wszystkich wezlow")
        self.assertIsNotNone(stop_index, "playbook musi zatrzymywac mariadbd")
        self.assertLess(
            probe_index,
            stop_index,
            "zywy Primary jest sprawdzany PRZED zatrzymaniem wezlow",
        )
        probe_play = self.play_text(self.plays[probe_index])
        self.assertIn("rolling-restart", probe_play, "przy zywym Primary operator odsylany do rolling-restart")

        # Klasyfikator jest wspolny z bootstrapem — jedna definicja, dwie
        # operacje destrukcyjne. Sprawdzamy wyrazenie w jego zrodle.
        shared = yaml.safe_load(
            (REPO / "playbooks" / "tasks" / "galera_state_probe.yml").read_text(
                encoding="utf-8"
            )
        )
        classify = next(
            task
            for task in shared
            if "galera_state_primary" in (task.get("ansible.builtin.set_fact") or {})
        )
        expression = str(
            classify["ansible.builtin.set_fact"]["galera_state_primary"]
        )
        self.assertIn(
            "map(attribute='item')",
            expression,
            "blad live Primary musi wskazac nazwy wezlow, nie powtorzyc stdout",
        )
        self.assertNotIn("map(attribute='stdout')", expression)


    def test_stop_play_is_serial_and_fail_closed(self):
        stop_index = self.find_stop_play()
        self.assertIsNotNone(stop_index)
        stop_play = self.plays[stop_index]
        self.assertEqual(str(stop_play.get("serial")), "1", "stop Galery jest serialny (serial:1)")
        self.assertEqual(
            stop_play.get("max_fail_percentage"),
            0,
            "porazka zatrzymania wezla konczy procedure (max_fail_percentage:0)",
        )
        self.assertIn(
            "grastate",
            self.play_text(stop_play),
            "stop ma byc czysty (grastate zapisywany przy zamknieciu)",
        )

    def test_no_parallel_restart_anywhere(self):
        self.assertNotIn("systemctl restart", self.raw)
        self.assertNotIn("restarted", self.raw)

    def test_selection_reads_grastate_after_stop(self):
        stop_index = self.find_stop_play()
        select_index = self.find_play("safe_to_bootstrap")
        self.assertIsNotNone(select_index, "wybor wezla czyta grastate.dat (safe_to_bootstrap)")
        self.assertIn("seqno", self.raw, "wybor wezla bierze pod uwage seqno")
        self.assertIn("grastate.dat", self.raw)
        self.assertIsNotNone(stop_index)
        self.assertLess(
            stop_index,
            select_index,
            "grastate czytany PO stopie — seqno jest ostateczny dopiero po czystym zamknieciu",
        )

    def test_selection_requires_explicit_node_on_tie(self):
        select_play = self.play_text(self.plays[self.find_play("safe_to_bootstrap")])
        self.assertIn("recover_bootstrap_node", select_play, "jawny override wezla bootstrap")
        self.assertIn(
            "BOOTSTRAP_NODE",
            select_play,
            "przy remisie (wiele safe_to_bootstrap / remis seqno) wymagaj jawnego BOOTSTRAP_NODE",
        )

    def test_state_file_contract_with_makefile(self):
        select_play = self.play_text(self.plays[self.find_play("safe_to_bootstrap")])
        self.assertIn(
            "recover_state_file",
            select_play,
            "playbook zapisuje wybor pod recover_state_file",
        )
        self.assertIn("recover_run_id", select_play)
        _, recipes = parse_makefile(makefile_text())
        recover_recipe = "\n".join(recipes.get("cluster-recover", []))
        self.assertIn(
            'recover_state_file="$(RECOVER_STATE_FILE)"',
            recover_recipe,
            "Makefile przekazuje ta sama sciezke stanu, ktora zapisuje playbook",
        )
        self.assertIn('recover_run_id="$(RECOVER_RUN_ID)"', recover_recipe)


class ClusterJoinBootstrapContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plays = yaml.safe_load(JOIN_PLAYBOOK.read_text(encoding="utf-8"))

    def find_play(self, fragment):
        return next(
            play
            for play in self.plays
            if fragment in play.get("name", "")
        )

    def test_sst_account_is_created_on_actual_bootstrap_node(self):
        account_play = self.find_play("zapewnij konto SST")
        hosts = str(account_play.get("hosts", ""))
        self.assertIn("join_bootstrap_node", hosts)
        self.assertIn("default('galera[0]')", hosts)
        self.assertNotIn("groups[", hosts)

    def test_join_skips_actual_bootstrap_node(self):
        join_play = self.find_play("dołącz węzły do Primary Component")
        skip = next(
            task
            for task in join_play.get("tasks", [])
            if task.get("ansible.builtin.meta") == "end_host"
            and "Primary" in task.get("name", "")
        )
        condition = str(skip.get("when", ""))
        self.assertNotIn("galera_node_idx", condition)
        evaluate = jinja2.Environment().compile_expression(condition)
        groups = {"galera": ["gnode1", "gnode2", "gnode3"]}

        for host in groups["galera"]:
            self.assertEqual(
                bool(
                    evaluate(
                        inventory_hostname=host,
                        join_bootstrap_node="gnode3",
                        groups=groups,
                    )
                ),
                host == "gnode3",
                f"override: skip ma objac wylacznie gnode3, nie {host}",
            )

        for host in groups["galera"]:
            self.assertEqual(
                bool(evaluate(inventory_hostname=host, groups=groups)),
                host == "gnode1",
                f"domyslnie skip ma objac wylacznie galera[0], nie {host}",
            )


class ClusterRecoverSelectionLogicTests(unittest.TestCase):
    """Wykonuje wyrazenia selekcji z playbooka na macierzy stanow."""

    HISTORY_UUID = "9acf4d34-acdb-11e6-bcc3-d3e36276629f"
    OTHER_UUID = "37bb872a-ad73-11e6-819f-f3b71d9c5ada"
    NIL_UUID = "00000000-0000-0000-0000-000000000000"

    @classmethod
    def setUpClass(cls):
        cls.plays = yaml.safe_load(
            (REPO / "playbooks" / "cluster_recover.yml").read_text(encoding="utf-8")
        )
        cls.selection_tasks = cls.plays[2]["tasks"]
        cls.env = jinja2.Environment()
        cls.env.filters["b64decode"] = lambda value: base64.b64decode(value).decode()
        cls.env.filters["regex_findall"] = (
            lambda value, pattern: re.findall(pattern, value)
        )

    @classmethod
    def eval_expr(cls, expression, context):
        return cls.env.compile_expression(expression.strip())(**context)

    @classmethod
    def eval_value(cls, value, context):
        expression = value.strip()
        if expression.startswith("{{") and expression.endswith("}}"):
            expression = expression[2:-2]
        return cls.eval_expr(expression, context)

    @classmethod
    def when_matches(cls, condition, context):
        if condition is None:
            return True
        conditions = condition if isinstance(condition, list) else [condition]
        return all(bool(cls.eval_expr(item, context)) for item in conditions)

    @classmethod
    def grastate(cls, seqno, safe_to_bootstrap, uuid=None):
        return (
            "# GALERA saved state\n"
            "version: 2.1\n"
            f"uuid:    {cls.HISTORY_UUID if uuid is None else uuid}\n"
            f"seqno:   {seqno}\n"
            f"safe_to_bootstrap: {safe_to_bootstrap}\n"
        )

    @classmethod
    def state_results(cls, states):
        results = []
        for index, state in enumerate(states, start=1):
            result = {"item": f"gnode{index}"}
            if state is not None:
                content = state if isinstance(state, str) else cls.grastate(*state)
                result["content"] = base64.b64encode(content.encode()).decode()
            results.append(result)
        return results

    @classmethod
    def run_selection(cls, states, override=None):
        results = cls.state_results(states)
        context = {
            **cls.plays[2].get("vars", {}),
            "groups": {"galera": [item["item"] for item in results]},
            "recover_grastate": {"results": results},
            "recover_state_file": "clusters/test/recover-bootstrap-node",
            "recover_run_id": "unit-test-run",
        }
        if override is not None:
            context["recover_bootstrap_node"] = override

        actions = {
            "ansible.builtin.set_fact": "set_fact",
            "ansible.builtin.assert": "assert",
            "ansible.builtin.lineinfile": "flip",
            "ansible.builtin.copy": "publish",
        }
        effects = []
        for task in cls.selection_tasks:
            module = next((key for key in actions if key in task), None)
            if module is None:
                continue
            action = actions[module]
            loop = task.get("loop")
            items = cls.eval_value(loop, context) if loop is not None else [None]
            for item in items:
                local_context = dict(context)
                if loop is not None:
                    local_context["item"] = item
                for key, value in task.get("vars", {}).items():
                    local_context[key] = (
                        cls.eval_value(value, local_context)
                        if isinstance(value, str) and value.startswith("{{")
                        else value
                    )
                if not cls.when_matches(task.get("when"), local_context):
                    continue
                spec = task[module]
                if action == "set_fact":
                    context.update(
                        (key, cls.eval_value(value, local_context))
                        for key, value in spec.items()
                    )
                elif action == "assert":
                    if not cls.when_matches(spec["that"], local_context):
                        message = cls.env.from_string(spec["fail_msg"]).render(local_context)
                        return context, effects, f"{task['name']}: {message}"
                else:
                    effects.append(action)
        return context, effects, None

    def assert_selected(self, states, node, *, flipped, override=None):
        facts, effects, failed = self.run_selection(states, override)
        self.assertIsNone(failed)
        self.assertEqual(facts["recover_bootstrap_choice"], node)
        self.assertEqual(effects, ["flip", "publish"] if flipped else ["publish"])

    def assert_refused(self, states, diagnostic, *, override=None):
        facts, effects, failed = self.run_selection(states, override)
        self.assertIsNotNone(failed)
        self.assertIn(diagnostic, failed)
        self.assertNotIn("recover_bootstrap_choice", facts)
        self.assertEqual(effects, [])
        return facts, failed

    def assert_history_refused(self, states, diagnostic, *, override=None):
        facts, failed = self.assert_refused(states, diagnostic, override=override)
        self.assertNotIn("recover_stb_nodes", facts)
        self.assertNotIn("recover_max_seqno", facts)
        self.assertNotIn("recover_top_nodes", facts)
        return failed

    def test_unique_safe_to_bootstrap_wins_over_seqno(self):
        self.assert_selected([(99, 0), (7, 1), (99, 0)], "gnode2", flipped=False)

    def test_unique_highest_seqno_is_selected_and_marked_safe(self):
        self.assert_selected([(5, 0), (8, 0), (7, 0)], "gnode2", flipped=True)

    def test_same_uuid_with_uppercase_hex_and_crlf_is_the_same_history(self):
        state = self.grastate(8, 0, self.HISTORY_UUID.upper()).replace("\n", "\r\n")
        self.assert_selected([(5, 0), state, (7, 0)], "gnode2", flipped=True)

    def test_seqno_tie_fails_closed_and_requires_override(self):
        self.assert_refused([(8, 0), (8, 0), (7, 0)], "Remis")

    def test_multiple_safe_nodes_fails_closed(self):
        self.assert_refused([(8, 1), (8, 1), (7, 0)], "Remis")

    def test_explicit_override_wins_and_is_validated(self):
        self.assert_selected(
            [(8, 0), (8, 0), (7, 0)], "gnode2", flipped=True, override="gnode2"
        )

    def test_unreadable_grastate_fails_closed(self):
        _, failed = self.assert_refused([(5, 1), None, (7, 0)], "nie mozna odczytac")
        self.assertIn("gnode2", failed)

    def test_mixed_known_histories_fail_before_candidates_even_with_override(self):
        states = [(3, 1), (8, 0), (90, 0, self.OTHER_UUID)]
        for override in (None, "gnode1", "gnode3", "outside-inventory"):
            with self.subTest(override=override):
                failed = self.assert_history_refused(
                    states, "Rozne UUID historii", override=override
                )
                self.assertIn(f"gnode1={self.HISTORY_UUID}", failed)
                self.assertIn(f"gnode2={self.HISTORY_UUID}", failed)
                self.assertIn(f"gnode3={self.OTHER_UUID}", failed)

    def test_negative_seqno_in_different_known_history_cannot_be_overridden(self):
        self.assert_history_refused(
            [(-1, 0, self.OTHER_UUID), (8, 0), (7, 0)],
            "Rozne UUID historii",
            override="gnode1",
        )

    def test_nil_uuid_is_unknown_not_a_separate_history(self):
        for states in (
            [(-1, 0, self.NIL_UUID), (8, 0), (7, 0)],
            [(90, 1, self.NIL_UUID), (8, 0), (7, 0)],
            [(-1, 0, self.NIL_UUID)] * 3,
        ):
            for override in (None, "gnode1", "gnode2"):
                with self.subTest(states=states, override=override):
                    failed = self.assert_history_refused(
                        states, "Nieznany UUID (nil)", override=override
                    )
                    self.assertIn(self.NIL_UUID, failed)
                    self.assertIn("gnode1", failed)

    def test_nil_does_not_hide_divergent_known_histories(self):
        self.assert_history_refused(
            [(-1, 0, self.NIL_UUID), (8, 0), (7, 0, self.OTHER_UUID)],
            "Rozne UUID historii",
            override="gnode1",
        )

    def test_absent_malformed_or_duplicate_uuid_is_not_accepted(self):
        base = self.grastate(9, 1)
        row = f"uuid:    {self.HISTORY_UUID}\n"
        for replacement in (
            "",
            "uuid:\n",
            "uuid: abc\n",
            f"uuid: {self.HISTORY_UUID[:-1]}z\n",
            f"uuid: {self.HISTORY_UUID}suffix\n",
            f"uuid: {self.HISTORY_UUID} extra\n",
            row + row,
            row + "  uuid: malformed\n",
        ):
            with self.subTest(replacement=replacement):
                failed = self.assert_history_refused(
                    [base.replace(row, replacement), (8, 0), (7, 0)],
                    "brak pojedynczego, poprawnego UUID",
                    override="gnode1",
                )
                self.assertIn("gnode1", failed)
                if replacement.strip():
                    self.assertIn(replacement.strip().splitlines()[-1].strip(), failed)

    def test_malformed_or_out_of_range_seqno_fails_closed(self):
        for seqno in (None, "8junk", "8.5", "-2", "9223372036854775808", "9" * 20):
            with self.subTest(seqno=seqno):
                _, failed = self.assert_refused(
                    [(seqno, 1), (8, 0), (7, 0)],
                    "niepoprawny seqno",
                    override="gnode1",
                )
                self.assertIn(f"gnode1 (UUID {self.HISTORY_UUID})", failed)

    def test_malformed_safe_flag_and_duplicate_fields_fail_closed(self):
        base = self.grastate(9, 1)
        for state in (
            self.grastate(9, 10),
            self.grastate(9, "1 junk"),
            base + "seqno: invalid\n",
            base + "safe_to_bootstrap: 0\n",
            base.rstrip("\n"),
        ):
            with self.subTest(state=state):
                self.assert_refused(
                    [state, (8, 0), (7, 0)],
                    "niepoprawny seqno lub safe_to_bootstrap",
                    override="gnode1",
                )

    def test_negative_seqno_requires_wsrep_recover_without_override(self):
        self.assert_refused([(-1, 0), (8, 0), (7, 0)], "wsrep-recover")

    def test_negative_seqno_accepts_explicit_recovered_node_of_same_history(self):
        for states in ([(-1, 0), (8, 0), (7, 0)], [(-1, 0)] * 3):
            with self.subTest(states=states):
                self.assert_selected(states, "gnode1", flipped=True, override="gnode1")

    def test_explicit_lower_seqno_override_fails_closed(self):
        self.assert_refused([(5, 0), (8, 0), (7, 0)], "Jawny override", override="gnode3")




@unittest.skipIf(shutil.which("make") is None, "make niedostepny")
class MakefileDryRunGraphTests(unittest.TestCase):
    """make -n: graf bez wykonania (zadne polecenie mutujace nie startuje)."""

    def run_make(self, target, *extra):
        return subprocess.run(
            ["make", "-n", target, "CLUSTER=dry-run-probe", "CONFIRM=yes", *extra],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=120,
        )



    def test_cluster_recover_graph_dry_run(self):
        proc = self.run_make("cluster-recover")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("playbooks/cluster_recover.yml", proc.stdout)
        self.assertIn("bootstrap_confirm_all_down=true", proc.stdout)
        self.assertIn("cluster-join", proc.stdout)

    def test_cluster_recover_bootstrap_node_override_dry_run(self):
        proc = self.run_make("cluster-recover", "BOOTSTRAP_NODE=dry-node-2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("-e recover_bootstrap_node=dry-node-2", proc.stdout)

    def test_empty_ansible_opts_keep_monitoring_commands_separate(self):
        proc = self.run_make("cluster-monitoring", "ANSIBLE_OPTS=")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(r"\;", proc.stdout)
        self.assertNotIn(r"\$(ANSIBLE_OPTS)", proc.stdout)
        self.assertEqual(
            proc.stdout.count("ansible-playbook playbooks/f11_"),
            5,
        )

    def test_nonempty_ansible_opts_are_not_escaped(self):
        proc = self.run_make("cluster-drift", "ANSIBLE_OPTS=-e x=1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "playbooks/f13_drift.yml -i clusters/dry-run-probe/inventory.yml "
            "-e @clusters/dry-run-probe/cluster.yml -e x=1",
            proc.stdout,
        )
        self.assertNotIn(r"\-e", proc.stdout)

if __name__ == "__main__":
    unittest.main()
