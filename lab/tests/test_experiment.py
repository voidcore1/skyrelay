import tempfile
import unittest
from pathlib import Path

import yaml

from skyrelay_lab.experiment import ExperimentError, load_experiment

EXPERIMENTS = Path(__file__).resolve().parents[1] / "experiments"

GOOD = """\
name: lost-link-return-home
question: Does the drone come home by itself when the ground link dies?
fleet:
  - id: 1
    px4_params: { NAV_DLL_ACT: 2 }
flight:
  takeoff_m: 10
  started_by: lab
trigger:
  vehicle: 1
  true_height_above_m: 8
  give_up_after_s: 60
fault:
  kind: link_loss
  vehicle: 1
watch_for_s: 70
rules:
  - lands_safely_after_fault: { within_s: 60, within_m: 5, max_descent_mps: 3 }
expected: { verdict: pass }
"""
LIMITS = "rules[0].lands_safely_after_fault"
RULE_LINE = "  - lands_safely_after_fault: { within_s: 60, within_m: 5, max_descent_mps: 3 }\n"


def changed(old, new):
    """GOOD with one piece replaced. A piece that is not there once would test nothing."""
    if GOOD.count(old) != 1:
        raise AssertionError(f"{old!r} is in the example {GOOD.count(old)} times, not once")
    return GOOD.replace(old, new)


class LoadExperiment(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "flight.yaml"

    def load(self, content):
        self.path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return load_experiment(self.path)

    def refused(self, content, start, *words):
        """The file is refused, and the message starts with `start` and holds `words`."""
        with self.assertRaises(ExperimentError) as caught:
            self.load(content)
        message = str(caught.exception)
        self.assertTrue(message.startswith(start + ": "), f"{message!r} does not start with {start!r}")
        for word in words:
            self.assertIn(word, message)
        self.assertNotIn("\n", message)
        self.assertLess(len(message), 300)

    def refused_table(self, rows):
        for old, new, start, *words in rows:
            with self.subTest(new=new[:60], start=start):
                self.refused(changed(old, new), start, *words)

    def test_every_value_arrives(self):
        e = self.load(GOOD)
        self.assertEqual(e.name, "lost-link-return-home")
        self.assertEqual(e.question, "Does the drone come home by itself when the ground link dies?")
        self.assertEqual([(v.id, v.px4_params) for v in e.fleet], [(1, {"NAV_DLL_ACT": 2})])
        self.assertEqual((e.takeoff_m, e.started_by), (10, "lab"))
        self.assertEqual((e.trigger.vehicle, e.trigger.true_height_above_m, e.trigger.give_up_after_s), (1, 8, 60))
        self.assertEqual((e.fault.kind, e.fault.vehicle, e.fault.for_s), ("link_loss", 1, None))
        self.assertEqual(e.watch_for_s, 70)
        self.assertEqual(e.rules, {"lands_safely_after_fault": {"within_s": 60, "within_m": 5, "max_descent_mps": 3}})
        self.assertEqual((e.expected.verdict, e.expected.rule, e.expected.reason), ("pass", None, None))
        numbers = [e.takeoff_m, e.trigger.true_height_above_m, e.trigger.give_up_after_s, e.watch_for_s]
        numbers += e.rules["lands_safely_after_fault"].values()
        self.assertEqual([type(number) for number in numbers], [float] * 7)

    def test_both_experiments_load_and_differ_only_in_the_setting(self):
        home = load_experiment(EXPERIMENTS / "lost-link-return-home.yaml")
        default = load_experiment(EXPERIMENTS / "lost-link-px4-default.yaml")
        self.assertEqual(home.fleet[0].px4_params, {"NAV_DLL_ACT": 2})
        self.assertEqual(default.fleet[0].px4_params, {"NAV_DLL_ACT": 0})
        for same in ("takeoff_m", "started_by", "trigger", "fault", "watch_for_s", "rules"):
            self.assertEqual(getattr(home, same), getattr(default, same), same)
        for experiment, stem in ((home, "lost-link-return-home"), (default, "lost-link-px4-default")):
            self.assertEqual(experiment.name, stem)
        self.assertNotEqual(home.question, default.question)
        self.assertEqual(home.expected.verdict, "pass")
        self.assertEqual(
            (default.expected.verdict, default.expected.rule, default.expected.reason),
            ("fail", "lands_safely_after_fault", "never_landed"),
        )

    def test_errors_name_the_key(self):
        self.refused_table([
            ("watch_for_s: 70", "watch_for_s: 70\nwind: 3", "wind", "unknown key", "watch_for_s"),
            ("give_up_after_s", "give_up_after", "trigger.give_up_after", "unknown key", "give_up_after_s"),
            ("within_m", "within_meters", f"{LIMITS}.within_meters", "unknown key", "within_m"),
            ("lands_safely_after_fault", "stays_up", "rules[0].stays_up", "lands_safely_after_fault"),
            ("lost-link-return-home", "../x", "name", "a-z"),
            ("NAV_DLL_ACT", '"A;rm"', "fleet[0].px4_params.'A;rm'", "A-Z"),
            ("takeoff_m: 10", "takeoff_m: 5", "flight.takeoff_m", "trigger.true_height_above_m", "8"),
            ("watch_for_s: 70", "watch_for_s: 60", "watch_for_s", "65"),
            ("flight:", "  - id: 2\nflight:", "fleet", "one"),
            ("verdict: pass", "verdict: fail", "expected.rule"),
            ("started_by: lab", "started_by: operator", "flight.started_by", "the station has no takeoff button yet"),
            ("NAV_DLL_ACT: 2", "MIS_TAKEOFF_ALT: 5", "fleet[0].px4_params.MIS_TAKEOFF_ALT", "flight.takeoff_m"),
        ])
        self.refused("just words", "flight.yaml", "key")
        self.refused("- a\n- b", "flight.yaml", "key")

    def test_every_key_but_px4_params_is_required(self):
        def paths(value, path=()):
            items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
            for key, child in items:
                if isinstance(value, dict):
                    yield (*path, key)
                yield from paths(child, (*path, key))

        optional = [("fleet", 0, "px4_params"), ("fleet", 0, "px4_params", "NAV_DLL_ACT")]
        tried = 0
        for path in paths(yaml.safe_load(GOOD)):
            data = yaml.safe_load(GOOD)
            parent = data
            for step in path[:-1]:
                parent = parent[step]
            del parent[path[-1]]
            with self.subTest(path=path):
                if path in optional:
                    self.assertEqual(self.load(yaml.safe_dump(data)).fleet[0].px4_params, {})
                elif path[-1] == "lands_safely_after_fault":
                    self.refused(yaml.safe_dump(data), "rules[0]")
                else:
                    name = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)[1:]
                    self.refused(yaml.safe_dump(data), name, "missing")
                tried += 1
        self.assertEqual(tried, 24)

    def test_wrong_kinds_of_value(self):
        self.refused_table([
            ("name: lost-link-return-home", "name: 12", "name", "text", "number"),
            ("name: lost-link-return-home", "name:", "name", "text", "nothing"),
            ("name: lost-link-return-home", "name: 2027-01-01", "name", "text", "date"),
            ("Does the drone come home by itself when the ground link dies?", "[why]", "question", "text", "list"),
            ("{ NAV_DLL_ACT: 2 }", "[NAV_DLL_ACT]", "fleet[0].px4_params", "list"),
            ("{ NAV_DLL_ACT: 2 }", "", "fleet[0].px4_params", "nothing"),
            ("  - id: 1\n    px4_params: { NAV_DLL_ACT: 2 }", "  id: 1", "fleet", "list"),
            ("  - id: 1\n    px4_params: { NAV_DLL_ACT: 2 }", "  []", "fleet", "one"),
            ("  - id: 1\n    px4_params: { NAV_DLL_ACT: 2 }", "  - 1", "fleet[0]", "number"),
            ("  kind: link_loss\n  vehicle: 1", "  - link_loss", "fault", "list"),
            ("{ verdict: pass }", "pass", "expected", "text"),
            (RULE_LINE, "  lands_safely_after_fault: 1\n", "rules", "list"),
            (RULE_LINE, "  - lands_safely_after_fault\n", "rules[0]"),
            (RULE_LINE, "  - lands_safely_after_fault: 60\n", LIMITS, "number"),
            (RULE_LINE, "  - {}\n", "rules[0]"),
            ("lab\n", "[lab]\n", "flight.started_by", "list"),
            ("link_loss", "{ link_loss: 1 }", "fault.kind"),
        ])

    def test_a_number_is_a_finite_number(self):
        numbers = {
            "NAV_DLL_ACT: 2": "fleet[0].px4_params.NAV_DLL_ACT",
            "takeoff_m: 10": "flight.takeoff_m",
            "true_height_above_m: 8": "trigger.true_height_above_m",
            "give_up_after_s: 60": "trigger.give_up_after_s",
            "watch_for_s: 70": "watch_for_s",
            "within_s: 60": f"{LIMITS}.within_s",
            "within_m: 5": f"{LIMITS}.within_m",
            "max_descent_mps: 3": f"{LIMITS}.max_descent_mps",
        }
        huge = ("9" * 400, "9" * 5000, "0x" + "f" * 5000)
        for old, path in numbers.items():
            key = old.split(":")[0]
            for value in ("true", "no", ".nan", ".inf", "-.inf", '"10"', "ten", "1e1", "", "[1]", "2027-01-01", *huge):
                with self.subTest(key=key, value=value[:20]):
                    self.refused(changed(old, f"{key}: {value}"), path)

    def test_numbers_are_plain_digits(self):
        setting = "fleet[0].px4_params.NAV_DLL_ACT"
        # YAML would take most of these without a word: 012 as 10, 1:30 as 90.
        for value in ("012", "1:30", "0x1f", "0b10", "1_0", "010.5", "1:30.5", "1.0e+1", "-012", "00", "!!int '0xa'"):
            with self.subTest(value=value):
                self.refused(changed("takeoff_m: 10", f"takeoff_m: {value}"), "flight.takeoff_m", "plain digits")
                self.refused(changed("NAV_DLL_ACT: 2", f"NAV_DLL_ACT: {value}"), setting, "plain digits")
        for number in (10, -1, 5.0, 0, 0.5, -10.25):
            value = str(number)
            with self.subTest(value=value):
                params = self.load(changed("NAV_DLL_ACT: 2", f"NAV_DLL_ACT: {value}")).fleet[0].px4_params
                self.assertEqual(params, {"NAV_DLL_ACT": number})
                self.assertIs(type(params["NAV_DLL_ACT"]), type(number))
        self.assertEqual(self.load(changed("takeoff_m: 10", "takeoff_m: +12")).takeoff_m, 12)

    def test_px4_settings_stay_whole_or_decimal_as_written(self):
        params = self.load(changed("NAV_DLL_ACT: 2", "NAV_DLL_ACT: -1, MPC_XY_CRUISE: 5.0")).fleet[0].px4_params
        self.assertEqual(params, {"NAV_DLL_ACT": -1, "MPC_XY_CRUISE": 5.0})
        self.assertEqual([type(v) for v in params.values()], [int, float])

    def test_limits_are_exact(self):
        within = f"{LIMITS}.within_s"
        self.refused_table([
            ("takeoff_m: 10", "takeoff_m: 1.99", "flight.takeoff_m", "2", "100"),
            ("takeoff_m: 10", "takeoff_m: 100.1", "flight.takeoff_m", "2", "100"),
            ("takeoff_m: 10", "takeoff_m: 8", "flight.takeoff_m", "above"),
            ("height_above_m: 8", "height_above_m: 0.5", "trigger.true_height_above_m", "0.5"),
            ("height_above_m: 8", "height_above_m: 0", "trigger.true_height_above_m", "0.5"),
            ("height_above_m: 8", "height_above_m: -1", "trigger.true_height_above_m", "0.5"),
            ("give_up_after_s: 60", "give_up_after_s: 0", "trigger.give_up_after_s", "above 0"),
            ("give_up_after_s: 60", "give_up_after_s: -1", "trigger.give_up_after_s", "above 0"),
            ("watch_for_s: 70", "watch_for_s: 64.9", "watch_for_s", "65"),
            ("watch_for_s: 70", "watch_for_s: 300.1", "watch_for_s", "300"),
            ("within_s: 60", "within_s: 0", within, "above 0"),
            ("within_s: 60", "within_s: 296", within, "295"),
            ("within_m: 5", "within_m: 0", f"{LIMITS}.within_m", "above 0"),
            ("max_descent_mps: 3", "max_descent_mps: 0", f"{LIMITS}.max_descent_mps", "above 0"),
            ("max_descent_mps: 3", "max_descent_mps: -3", f"{LIMITS}.max_descent_mps", "above 0"),
        ])
        for old, new in [
            ("takeoff_m: 10", "takeoff_m: 100"),
            ("takeoff_m: 10", "takeoff_m: 8.1"),
            ("watch_for_s: 70", "watch_for_s: 65"),
            ("watch_for_s: 70", "watch_for_s: 300"),
            ("height_above_m: 8", "height_above_m: 0.51"),
        ]:
            with self.subTest(new=new):
                self.load(changed(old, new))
        self.load(changed("takeoff_m: 10", "takeoff_m: 2").replace("height_above_m: 8", "height_above_m: 1"))
        self.load(changed("watch_for_s: 70", "watch_for_s: 300").replace("within_s: 60", "within_s: 295"))

    def test_names_are_safe_whole_strings(self):
        for name in ("a b", "Lost", "lost_link", "a/b", "é", "a" * 65, ""):
            with self.subTest(name=name):
                self.refused(changed("name: lost-link-return-home", f'name: "{name}"'), "name", "a-z")
        self.refused(changed("name: lost-link-return-home", r'name: "lost\n"'), "name", "a-z")
        self.load(changed("name: lost-link-return-home", "name: " + "a" * 64))
        for setting in (r"NAV_DLL_ACT\n", "nav_dll_act", "A" * 17, "", "$(id)", "A B"):
            with self.subTest(setting=setting), self.assertRaises(ExperimentError) as caught:
                self.load(changed("NAV_DLL_ACT", f'"{setting}"'))
            self.assertRegex(str(caught.exception), r"^fleet\[0\]\.px4_params\.\S.*: .*A-Z")
        self.load(changed("NAV_DLL_ACT", "A" * 16))

    def test_question_is_one_readable_line(self):
        question = "Does the drone come home by itself when the ground link dies?"
        for text in ('""', '"  "', r'"a\nb"', r'"\e[2J"', r'"\ud800"'):
            with self.subTest(text=text):
                self.refused(changed(question, text), "question", "one line")

    def test_only_link_loss_to_the_end_of_the_run(self):
        self.refused_table([
            ("link_loss", "link_delay", "fault.kind", "link_loss"),
            ("kind: link_loss", "kind: link_loss\n  for_s: 10", "fault.for_s", "not supported yet"),
            ("kind: link_loss", "kind: link_loss\n  for_s:", "fault.for_s", "not supported yet"),
        ])

    def test_vehicles_come_from_the_fleet(self):
        for value in ("2", "0", "true", "1.0", '"1"', "[1]", "9" * 400):
            with self.subTest(value=value[:20]):
                self.refused(changed("- id: 1", f"- id: {value}"), "fleet[0].id", "1")
                for part, before in (("trigger", "trigger:\n"), ("fault", "link_loss\n")):
                    content = changed(f"{before}  vehicle: 1", f"{before}  vehicle: {value}")
                    self.refused(content, f"{part}.vehicle", "fleet")

    def test_expected(self):
        rule = "lands_safely_after_fault"
        self.refused_table([
            ("verdict: pass", "verdict: invalid", "expected.verdict", "pass", "fail"),
            ("verdict: pass", "verdict: PASS", "expected.verdict", "pass", "fail"),
            ("verdict: pass", f"verdict: fail, rule: {rule}", "expected.reason"),
            ("verdict: pass", "verdict: fail, reason: never_landed", "expected.rule"),
            ("verdict: pass", "verdict: fail, rule: stays_up, reason: never_landed", "expected.rule", rule),
            ("verdict: pass", f"verdict: fail, rule: {rule}, reason: It crashed", "expected.reason", "a-z"),
            ("verdict: pass", f"verdict: fail, rule: {rule}, reason:", "expected.reason", "nothing"),
            ("verdict: pass", f"verdict: pass, rule: {rule}", "expected.rule", "fail"),
            ("verdict: pass", "verdict: pass, reason: never_landed", "expected.reason", "fail"),
            ("verdict: pass", "verdict: pass, reason:", "expected.reason", "fail"),
        ])

    def test_rules_are_listed_once_and_not_empty(self):
        self.refused_table([
            (RULE_LINE, "  []\n", "rules", "at least one"),
            (RULE_LINE, RULE_LINE * 2, "rules[1].lands_safely_after_fault", "twice"),
            (RULE_LINE, "  - { lands_safely_after_fault: {}, stays_up: {} }\n", "rules[0]", "one rule"),
        ])

    def test_a_repeated_key_is_an_error(self):
        self.refused_table([
            ("NAV_DLL_ACT: 2", "NAV_DLL_ACT: 2, NAV_DLL_ACT: 0", "fleet[0].px4_params.NAV_DLL_ACT", "twice"),
            ("NAV_DLL_ACT: 2", 'NAV_DLL_ACT: 2, "NAV_DLL_ACT": 2', "fleet[0].px4_params.NAV_DLL_ACT", "twice"),
            ("watch_for_s: 70", "watch_for_s: 70\nwatch_for_s: 80", "watch_for_s", "twice"),
            ("within_m: 5", "within_m: 5, within_m: 5", f"{LIMITS}.within_m", "twice"),
        ])

    def test_keys_are_plain_text(self):
        for key in ("? [a, b]\n", "? {a: b}\n", "1", "true", "~", "2027-01-01"):
            with self.subTest(key=key):
                self.refused(GOOD + f"{key}: 1\n", "flight.yaml", "line 20", "key")
        self.refused(changed("  vehicle: 1\n  true", "  2: 1\n  true"), "trigger", "line 10", "key")

    def test_aliases_and_merge_keys_are_refused(self):
        self.refused_table([
            ("expected: { verdict: pass }", "expected: &e { verdict: *e }", "expected.verdict", "alias"),
            ("expected: { verdict: pass }", "expected: { <<: { verdict: pass } }", "expected", "line 19", "<<"),
            ("fault:\n  kind", "fault:\n  <<: *nobody\n  kind", "flight.yaml", "line 14"),
        ])
        laughs = "a0: &a0 [x, x]\n" + "".join(
            f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]\n" for i in range(1, 6)
        )
        self.refused(laughs, "a1[0]", "alias")

    def test_python_tags_are_refused(self):
        marker = self.path.with_name("ran")
        command = f"touch {marker}"
        self.refused_table([
            ("name: lost-link-return-home", f'name: !!python/object/apply:os.system ["{command}"]', "name", "tag"),
            ("name: lost-link-return-home", "name: !!python/name:os.system", "name", "!!python/name:os.system"),
            ("name: lost-link-return-home", "name: !!python/object:os.system {}", "name", "tag"),
            ("name: lost-link-return-home", "name: !mine x", "name"),
            ("{ verdict: pass }", "!!set { verdict }", "expected", "tag"),
        ])
        self.refused(f'!!python/object/apply:os.system ["{command}"]', "flight.yaml")
        self.assertFalse(marker.exists())

    def test_values_yaml_itself_stumbles_over(self):
        self.refused_table([
            ("watch_for_s: 70", "watch_for_s: 2027-13-45", "watch_for_s"),
            ("watch_for_s: 70", "watch_for_s: !!int ''", "watch_for_s"),
            ("watch_for_s: 70", "watch_for_s: !!int seventy", "watch_for_s"),
            ("watch_for_s: 70", "watch_for_s: !!bool seventy", "watch_for_s"),
            ("watch_for_s: 70", "watch_for_s: !!timestamp seventy", "watch_for_s"),
            ("watch_for_s: 70", "watch_for_s: !!binary é", "watch_for_s"),
        ])

    def test_files_that_cannot_be_read(self):
        for content, *words in [
            ("", "empty"),
            ("# only a comment\n", "empty"),
            (b"name: \xff\xfe\n", "UTF-8"),
            (r'name: "\UFFFFFFFF"', "YAML"),
            ("name: a\x00b\n", "line 1"),
            ("name: [a\n", "line 2"),
            ("name: a\nfleet: {{\n", "line 3"),
            ("name: a\n\tfleet: 1\n", "line 2"),
            (GOOD + "---\n" + GOOD, "line 20"),
            ("[" * 100_000, "deep"),
            ("a: " + "{a: " * 5_000, "deep"),
        ]:
            with self.subTest(content=content[:20]):
                self.refused(content, "flight.yaml", *words)

    def test_any_depth_is_refused_cleanly(self):
        for depth in range(1, 1000, 50):
            with self.subTest(depth=depth), self.assertRaises(ExperimentError):
                self.load(f"name: {'[' * depth}{']' * depth}")

    def test_paths_that_are_not_files(self):
        folder = self.path.parent
        for path, name in [
            (folder / "missing.yaml", "missing.yaml"),
            (folder, folder.name),
            (folder / "a\0b", "a"),
            (folder / "flight.yaml" / "x", "x"),
        ]:
            with self.subTest(path=path), self.assertRaises(ExperimentError) as caught:
                load_experiment(path)
            self.assertTrue(str(caught.exception).startswith(name), caught.exception)

    def test_odd_keys_do_not_spill_into_the_message(self):
        self.refused(GOOD + r'"a\nb\e[2J": 1' + "\n", r"'a\nb\x1b[2J'", "unknown key")
        self.refused(GOOD + f'? {"k" * 500}\n: 1\n', "'" + "k" * 40 + "...'")


if __name__ == "__main__":
    unittest.main()
