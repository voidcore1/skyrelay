"""The judge, on small folders made to pass, to fail, or to fool it."""
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest import mock

from skyrelay_lab.judge import CannotJudge, judge
from skyrelay_lab.rules import RULES, RuleResult
from skyrelay_lab.ulog import read_topics

from .make_evidence import (
    CAME_HOME,
    DRIFT,
    EXPECT_HOVER,
    GROUND,
    HOME,
    HOVER,
    HOVERED,
    START_Z,
    host_ns,
    make,
    position,
    us,
)

LAB = Path(__file__).resolve().parents[1]
RULE = "lands_safely_after_fault"
FILES = ["experiment.yaml", "flight.ulg", "truth.csv", "station.jsonl", "relay.csv", "events.jsonl", "setup.txt"]
T_IN, _, DIRECTION, ACTION = range(4)
WATCH_END = 70 * 0.98  # on the drone's clock
BY_ITSELF = {"process": "bridge", "code": -11, "planned": False}


def event(t, name, **more):
    return {"t_ns": host_ns(t), "event": name, **more}


def with_event(new, before="run_complete"):
    """The usual events, with one more in front of another."""

    def change(events):
        at = [e["event"] for e in events].index(before)
        return [*events[:at], new, *events[at:]]

    return change


def without(*names):
    return lambda events: [e for e in events if e["event"] not in names]


def changed(name, **more):
    """The usual events, with something different in the one of that name, or in the exit of that process."""

    def change(events):
        found = [e for e in events if name in (e["event"], e.get("process"))]
        if len(found) != 1:
            raise AssertionError(f"{len(found)} events fit {name}")
        return [{**e, **more} if e is found[0] else e for e in events]

    return change


def rows_between(start, end, **more):
    """Flight log rows with something different from start to end, or none there without `more`."""

    def change(rows):
        inside = [us(start) <= row["timestamp"] <= us(end) for row in rows]
        if not any(inside):
            raise AssertionError("no row was changed")
        return [{**row, **more} if hit else row for row, hit in zip(rows, inside) if more or not hit]

    return change


def falling_at(t, vz):
    """One position 6 cm lower than the path, which is a fall at 1.2 m/s from a hover, and its vz."""
    return lambda rows: [
        {**row, "z": row["z"] + 0.06, "vz": vz} if row["timestamp"] == us(t) else row for row in rows
    ]


def frozen_clock(seconds):
    """From 10 s on, the drone's clock stands still for so long in truth.csv, and then goes on."""

    def change(rows):
        at = next(n for n, row in enumerate(rows) if row[2] >= us(10))
        extra = round((seconds - 0.2 / 0.98) * 1e9)  # the next reading would come after 0.2 s anyway

        def later(row, ns):
            return [row[0] + ns, row[1] + ns, *row[2:]]

        copies = [later(rows[at], n * 100_000_000) for n in range(1, int(seconds * 10)) if n * 0.1 < seconds - 0.1]
        return rows[: at + 1] + copies + [later(row, extra) for row in rows[at + 1 :]]

    return change


class JudgeCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.made = 0
        # Each test below changes one thing. That only means something if it is good without the change.
        self.decided("PASS", None)

    def folder(self, **changes):
        self.made += 1
        return make(self.tmp / str(self.made), **changes)

    def decided(self, verdict, reason, *words, edit=None, **changes):
        """Makes a folder, judges it, and compares the verdict, its reason and words of its detail."""
        folder = self.folder(**changes)
        if edit:
            edit(folder)
        found = judge(folder)
        self.assertEqual((found.verdict, found.reason), (verdict, reason), found.detail)
        for word in words:
            self.assertIn(word, found.detail)
        self.assertTrue(found.detail.isprintable(), found.detail)
        if verdict == "INVALID":
            self.assertEqual((found.rules, found.as_expected), ([], False))
        self.assertEqual(json.loads((folder / "verdict.json").read_text())["verdict"], verdict)
        self.assertIn(verdict, (folder / "report.md").read_text())
        self.last = folder
        return found

    def invalid(self, reason, *words, **changes):
        self.assertTrue(words, "without a word of the detail, a broken folder would do as well")
        return self.decided("INVALID", reason, *words, **changes)

    def report(self):
        return (self.last / "report.md").read_text()


class LandsSafelyAfterFault(JudgeCase):
    def test_good_landing_passes(self):
        found = self.decided("PASS", None, "30 s", "0.7 m", "1 m/s")
        self.assertTrue(found.as_expected)
        [result] = found.rules
        self.assertEqual((result.rule, result.held, result.reason), (RULE, True, None))
        self.assertAlmostEqual(result.tested_s, 30)
        self.assertEqual(list(result.numbers), ["landed_after_s", "distance_m", "max_descent_mps"])
        self.assertAlmostEqual(result.numbers["distance_m"], 0.7, places=5)

    def test_hover_never_landed(self):
        found = self.decided("FAIL", "never_landed", "9.75 m", "60 s", path=HOVER, states=HOVERED)
        self.assertNotIn("noticed", found.detail)
        self.assertFalse(found.as_expected)
        [result] = found.rules
        self.assertFalse(result.held)
        self.assertEqual(result.tested_s, 60)
        self.assertEqual(list(result.numbers), ["distance_m", "max_descent_mps", "height_at_limit_m"])
        self.assertAlmostEqual(result.numbers["height_at_limit_m"], 9.75, places=5)

    def test_hover_because_px4_never_noticed(self):
        found = self.decided(
            "FAIL", "never_landed", "never noticed", path=HOVER, states=GROUND, replace=[EXPECT_HOVER]
        )
        self.assertTrue(found.as_expected)

    def test_lands_by_itself_before_px4_noticed(self):
        down = [(-6, 0), (0, 8.4), (6, 0)]
        for name, states in [
            ("lands and stays unnoticed", [*GROUND, (2, 5, 2, False), (9, 4, 1, False)]),
            ("notices on the ground", [*GROUND, (2, 5, 2, False), (7, 5, 2, True), (9, 4, 1, True)]),
            ("changes its mode again after noticing", [*GROUND, (2, 5, 2, False), (4, 6, 2, True), (9, 4, 1, True)]),
        ]:
            with self.subTest(name):
                self.invalid("other_cause", "before it noticed", "nav_state 5", "2 s", path=down, states=states)

    def test_lands_without_leaving_hover(self):
        states = [*GROUND, (11.5, 4, 2, True), (30, 4, 1, True)]
        self.invalid("other_cause", "never left", states=states)
        # A mode that it only takes on the ground did not bring it down.
        states = [*GROUND, (11.5, 4, 2, True), (26, 5, 2, True), (30, 4, 1, True)]
        self.invalid("other_cause", "never left", states=states)

    def test_low_hover_does_not_count_as_landed(self):
        low = [*HOME[:4], (25.5, 0.3)]
        self.decided("FAIL", "never_landed", "0.3 m", path=low, states=CAME_HOME[:-1])

    def test_falling_from_the_sky_is_too_fast(self):
        falls = [*HOVER, (2, 9.75), (2 + 9.75 / 9, 0)]
        noticed = [*GROUND, (1.5, 5, 2, True), (6, 4, 1, True)]
        for name, states in [("went home", noticed), ("stayed in hover", [*GROUND, (6, 4, 1, False)])]:
            with self.subTest(name):
                found = self.decided("FAIL", "too_fast", "9 m/s", "3 m/s", path=falls, states=states)
                self.assertEqual(found.rules[0].reason, "too_fast")
                self.assertNotIn("the log ended", found.detail)
        # The log ends in the air, so the number in it is not how fast the drone hit the ground.
        broken_off = {"path": [*HOVER, (16, 9.75), (16.5, 8.5), (17.6, 0.25)], "states": [*GROUND, (16, 4, 1, False)]}
        words = ["7.5 m/s", "the fastest in the flight log", "ended 17 s after the cut", "4.75 m up"]
        found = self.decided("FAIL", "too_fast", *words, **broken_off)
        self.assertNotIn("truth.csv", found.detail)
        faster = lambda rows: [[*row[:6], 9.0] if row[2] == us(17.4) else row for row in rows]
        self.decided("FAIL", "too_fast", *words, "truth.csv has 9 m/s", readings=faster, **broken_off)
        for words in [
            "- fastest descent in the flight log: 7.5 m/s (allowed: 3 m/s)",
            "- the log ended 17 s after the cut with the drone still 4.75 m up; truth.csv has 9 m/s",
            "- not seen in the flight log, which ends 17 s after the cut: landed",
        ]:
            self.assertIn(words, self.report())
        # Never disarmed, so it did not land either. A fall must not hide behind that.
        found = self.decided("FAIL", "too_fast", "9 m/s", "not seen", path=falls, states=HOVERED)
        self.assertNotIn("landed_after_s", found.rules[0].numbers)
        # A wild number in the same flight is not the speed it fell at.
        self.decided("FAIL", "too_fast", "down at 9 m/s", path=falls, truth=rows_between(5.05, 5.05, vz=50.0))
        # Disarmed on the ground, but the log ended too soon to see it stay there.
        states = [*GROUND, (11.5, 4, 2, True), (3.5, 4, 1, True)]
        self.decided("FAIL", "too_fast", "not seen", path=falls, states=sorted(states), log_end=4.5)

        def hits_the_ground(rows):
            """Down 9.75 m within 0.25 s. vz is over the limit, but says far less than that."""
            calm = rows_between(2, 99, vz=0.0)(rows)
            return rows_between(2.25, 2.25, vz=4.0)(calm)

        drops = [*HOVER, (2, 9.75), (2.25, 0)]
        self.decided("FAIL", "too_fast", "4 m/s", path=drops, states=noticed, truth=hits_the_ground)

    def test_landing_far_away(self):
        far = [(-6, 0), (20, 6)]
        self.decided("FAIL", "too_far", "6 m", "5 m", drift=far)
        # With more than one broken limit, the worst is the reason, and every number is there.
        found = self.decided("FAIL", "too_fast", drift=far, truth=falling_at(20, 3.5))
        self.assertAlmostEqual(found.rules[0].numbers["distance_m"], 6, places=5)
        found = self.decided("FAIL", "never_landed", drift=far, path=HOVER, states=HOVERED)
        self.assertAlmostEqual(found.rules[0].numbers["distance_m"], 6, places=5)
        # Where it landed counts, not where it slid to in the last second of the log.
        self.decided("PASS", None, "0.7 m", drift=[*DRIFT, (30, 0.7), (30.9, 5.7)])

    def test_limits_are_exact(self):
        late = [*HOVER, (48, 9.75), (57.75, 0)]
        for disarmed, verdict, reason in [(59.9, "PASS", None), (60, "PASS", None), (60.1, "FAIL", "never_landed")]:
            with self.subTest(disarmed=disarmed):
                states = [*GROUND, (11.5, 4, 2, True), (48, 5, 2, True), (disarmed, 4, 1, True)]
                found = self.decided(verdict, reason, path=late, states=states)
                self.assertAlmostEqual(found.rules[0].numbers["landed_after_s"], disarmed, places=6)
        for metres, verdict, reason in [(5, "PASS", None), (5.01, "FAIL", "too_far")]:
            with self.subTest(metres=metres):
                self.decided(verdict, reason, drift=[(-6, 0), (20, metres)])
        for t, vz, verdict, reason in [
            (5.05, 3.0, "PASS", None),
            (5.05, 3.01, "FAIL", "too_fast"),  # still in hover
            (20, 3.01, "FAIL", "too_fast"),
            (29, 3.01, "FAIL", "too_fast"),  # on the ground, not yet disarmed
            (-0.05, 3.01, "PASS", None),
            (30.5, 3.01, "PASS", None),
        ]:
            with self.subTest(t=t, vz=vz):
                self.decided(verdict, reason, truth=falling_at(t, vz))
        # It was already falling in the last position before the cut, and never as fast again.
        falls = [(-6, 0), (-3, 12), (-2, 12), (0, 8.4), (1, 8.3), (16, 8.3), (24.3, 0)]
        quick = lambda rows: rows_between(-0.05, -0.05, vz=3.01)(rows_between(0, 0)(rows))
        self.decided("FAIL", "too_fast", path=falls, truth=quick)
        # A landing that came too late does not end the search for a fall.
        states = [*GROUND, (11.5, 4, 2, True), (48, 5, 2, True), (60.1, 4, 1, True)]
        self.decided("FAIL", "never_landed", path=late, states=states)
        self.decided("FAIL", "too_fast", path=late, states=states, truth=falling_at(60.5, 3.01))

    def test_a_bounce_counts_from_its_last_touchdown(self):
        # Under 0.5 m from 25.3 s on, and above it once more 1.9 s later.
        bounces = [*HOME, (26.7, 0), (27.2, 0.55), (27.7, 0)]
        states = [*CAME_HOME[:-1], (27.25, 4, 1, True)]
        found = self.decided("PASS", None, "29.25 s", path=bounces, states=states, log_end=31)
        self.assertAlmostEqual(found.rules[0].numbers["landed_after_s"], 29.25)
        # It left hover only after the first touchdown, which still is before the last one.
        states = [*GROUND, (11.5, 4, 2, True), (26, 5, 2, True), (29, 4, 1, True)]
        self.decided("PASS", None, path=bounces, states=states)

        def hits_hard_again(rows):
            return [{**row, "vz": 3.2} if row["timestamp"] == us(27.6) else row for row in rows]

        self.decided("FAIL", "too_fast", "3.2 m/s", path=bounces, truth=hits_hard_again)

    def test_up_again_after_a_landing(self):
        """Landed after 30 s, and the log shows it in the air once more."""
        back = [*CAME_HOME, (31.5, 4, 2, True)]
        falls = [*HOME, (32, 0), (34, 6), (34.75, 0)]
        found = self.decided("FAIL", "too_fast", "8 m/s", "after 30 s", "up again", path=falls, states=back)
        self.assertNotIn("landed_after_s", found.rules[0].numbers)
        hovers = [*HOME, (32, 0), (34, 6)]
        self.decided("FAIL", "never_landed", "after 30 s", "up again", "6 m up", path=hovers, states=back)
        self.assertIn("- 30 s: landed for the first time", self.report())
        # Down for good the second time, so that is the landing that counts.
        lands = [*hovers, (40, 0)]
        found = self.decided("PASS", None, path=lands, states=[*back, (45, 4, 1, True)], log_end=46)
        self.assertAlmostEqual(found.rules[0].numbers["landed_after_s"], 45)

    def test_below_the_start_is_also_down(self):
        valley = [*HOME[:4], (28.75, -3)]
        self.decided("PASS", None, path=valley)

    def test_disarmed_in_the_air(self):
        states = [*CAME_HOME[:-1], (20, 4, 1, True)]
        self.invalid("truth_gap", "21 s", "limit of 60 s", states=states)
        # It came down softly and the log goes on, but without motors a drone only falls.
        self.invalid("truth_gap", "disarmed", "5.75 m", states=states, log_end=31)
        states = [*CAME_HOME[:-1], (20, 4, 1, True), (20.3, 5, 2, True), (30, 4, 1, True)]
        self.invalid("truth_gap", "disarmed", states=states)
        # It was already seen to fall, and nothing later can take that back.
        falls = [*HOVER, (16, 9.75), (17, 0.75), (18, 0)]
        states = [*CAME_HOME[:-1], (16.5, 4, 1, True)]
        self.decided("FAIL", "too_fast", "9 m/s", path=falls, states=states)

    def test_log_too_short_for_the_limit(self):
        # Disarmed 0.5 s after touchdown, and the log ends 1 s later: no 2 s on the ground were seen.
        states = [*CAME_HOME[:-1], (25.8, 4, 1, True)]
        self.invalid("truth_gap", "26.8 s", states=states)
        # 110 s of watching are only 104.6 s for a drone with a slow clock.
        long = (("watch_for_s: 70", "watch_for_s: 110"), ("within_s: 60", "within_s: 105"))
        slow = {"path": HOVER, "states": HOVERED, "watch_s": 110, "replace": long}
        self.decided("FAIL", "never_landed", **slow)
        self.invalid("truth_gap", "limit of 105 s", rate=0.951, log_end=104.7, **slow)

    def test_other_cause_never_hides_a_fail(self):
        in_hover = [*GROUND, (11.5, 4, 2, True), (30, 4, 1, True)]
        self.invalid("other_cause", "never left", states=in_hover)
        self.decided("FAIL", "too_fast", states=in_hover, truth=falling_at(20, 3.5))
        self.decided("FAIL", "too_far", states=in_hover, drift=[(-6, 0), (20, 6)])
        # The link came back while it flew home, so it was not cut.
        again = [*CAME_HOME[:-1], (18, 5, 2, False), (30, 4, 1, False)]
        self.invalid("other_cause", "heard", "18 s", states=again)
        again = [*CAME_HOME[:-1], (18, 5, 2, False), (18.3, 5, 2, True), (30, 4, 1, True)]
        self.invalid("other_cause", "heard", states=again)
        self.decided("PASS", None, states=[*CAME_HOME[:-1], (27, 5, 2, False), (30, 4, 1, False)])  # on the ground
        self.decided("FAIL", "too_far", states=again, drift=[(-6, 0), (20, 6)])
        # It went home before the cut, which did not make it do that.
        early = [*GROUND[:3], (-3, 5, 2, False), (30, 4, 1, True)]
        self.invalid("other_cause", "already", "nav_state 5", states=early)
        self.assertIn("- −3 s: left hover", self.report())
        # Lost before the cut, so the cut is not what brought it home.
        lost = [*GROUND[:3], (-1, 17, 2, True), (5, 5, 2, True), (30, 4, 1, True)]
        self.invalid("other_cause", "already", states=lost)
        self.assertIn("- −1 s: PX4 called the link lost", self.report())
        # Before it first hears from the ground, PX4 calls the link lost as well. That is over at the cut.
        for heard in (-3, -0.2):
            with self.subTest(heard=heard):
                states = [(-9, 4, 1, True), (-6.5, 17, 2, True), (heard, 17, 2, False)]
                self.decided("PASS", None, states=[*states, *CAME_HOME[3:]])


class SoundEvidence(JudgeCase):
    def test_each_invalid_reason(self):
        def nothing_dropped(rows):
            return [row for row in rows if row[ACTION] == "passed"]

        def not_set(lines):
            return [line.replace("read 2", "read 0") for line in lines]

        rows = [
            ("recording_incomplete", "setup.txt", {"edit": lambda folder: (folder / "setup.txt").unlink()}),
            ("recording_incomplete", "'exit'", {"events": without("run_complete")}),
            ("setting_not_applied", "NAV_DLL_ACT", {"setup": not_set}),
            ("no_trigger", "8 m", {"events": without("trigger", "fault_requested", "fault_active")}),
            ("fault_not_active", "never said", {"events": without("fault_active")}),
            ("fault_not_active", "to_ground", {"relay": nothing_dropped}),
            ("truth_gap", "0.6 s", {"truth": rows_between(5.05, 5.55)}),
            ("clock_rate", "6", {"rate": 0.94}),
            ("other_cause", "never left", {"states": [*HOVERED, (30, 4, 1, True)]}),
        ]
        for name in ("relay", "recorder", "px4", "something new"):
            died = with_event(event(3, "exit", process=name, code=1, planned=False))
            rest = [(name, died), ("before its end", lambda e, died=died: died(without("exit")(e)))]
            rows += [("lab_process_died", name, {"events": change}) for _, change in rest]
        for reason, word, changes in rows:
            with self.subTest(reason=reason, word=word):
                if reason == "fault_not_active" and "relay" in changes:
                    # Without the relay's last row, the record would only be too short.
                    with mock.patch("skyrelay_lab.judge.check_recordings_reach_the_end"):
                        self.invalid(reason, word, **changes)
                else:
                    self.invalid(reason, word, **changes)
        for tested_s in (0.0, math.nan, math.inf):
            stand_in = {RULE: lambda evidence, limits: RuleResult(RULE, True, None, tested_s, {})}
            with self.subTest(tested_s=tested_s), mock.patch.dict(RULES, stand_in):
                self.invalid("rule_not_tested", RULE)

    def test_the_first_check_decides(self):
        """Each run breaks two neighbours in the order of the checks, and the earlier one is the reason."""

        def both(*changes):
            def change(rows):
                for one in changes:
                    rows = one(rows)
                return rows

            return change

        died = with_event(event(3, "exit", process="relay", code=1, planned=False))
        early = changed("gateway", t_ns=host_ns(WATCH_END - 0.1))
        airborne = both(
            without("takeoff_sent", "takeoff_accepted"), with_event(event(-3, "takeoff_sent"), before="trigger")
        )
        untriggered = without("trigger", "fault_requested", "fault_active")
        passed = lambda rows: sorted([*rows, [host_ns(5), host_ns(5) + 1, "to_drone", "passed", 56, 1, ""]])
        silent = lambda rows: [row for row in rows if not host_ns(20) < row[T_IN] < host_ns(23)]
        short = lambda rows: [row for row in rows if row[T_IN] <= host_ns(60)]
        moved = lambda rows: [{**row, "x": row["x"] + 1} for row in rows]
        gap = rows_between(5.05, 6)
        low = [(-6, 0), (0, 5), (16, 5), (21, 0)]
        unset = lambda lines: [line.replace("read 2", "read 0") for line in lines]
        for reason, word, changes in [
            ("recording_incomplete", "fault_requested", {"events": both(died, without("fault_requested"))}),
            ("lab_process_died", "relay", {"events": died, "setup": unset}),
            ("setting_not_applied", "NAV_DLL_ACT", {"setup": unset, "events": untriggered}),
            ("fault_not_active", "passed", {"relay": passed, "events": early}),
            ("recording_incomplete", "relay.csv", {"relay": both(silent, short)}),
            ("fault_not_active", "nothing was dropped", {"relay": silent, "truth": moved}),
            ("recording_incomplete", "another flight", {"truth": both(moved, gap), "events": airborne}),
            ("recording_incomplete", "armed", {"truth": gap, "events": airborne}),
            ("truth_gap", "5", {"truth": gap, "path": low}),
            ("no_trigger", "5 m", {"path": low, "rate": 0.94}),
            ("clock_rate", "6 %", {"rate": 0.94, "path": HOVER, "states": HOVERED}),
        ]:
            with self.subTest(reason=reason, word=word):
                self.invalid(reason, word, **changes)

    def test_crash_beats_everything_but_an_interrupt(self):
        def damage(name, change):
            return lambda folder: (folder / name).write_bytes(change((folder / name).read_bytes()))

        def only_events(folder):
            for name in FILES:
                if name != "events.jsonl":
                    (folder / name).unlink()

        def line(process="bridge", code=-11, planned=False):
            return json.dumps(event(5, "exit", process=process, code=code, planned=planned)).encode()

        for name, edit in [
            ("nothing else is wrong", damage("events.jsonl", lambda text: line() + b"\n" + text)),
            ("the gateway", damage("events.jsonl", lambda text: line("gateway") + b"\n" + text)),
            ("exit code 0", damage("events.jsonl", lambda text: line(code=0) + b"\n" + text)),
            ("after run_complete", damage("events.jsonl", lambda text: text + line() + b"\n")),
            ("no line end", damage("events.jsonl", lambda text: text + line())),
            ("a broken line before", damage("events.jsonl", lambda text: b'{"t_ns": 12\n' + line() + b"\n" + text)),
            ("a bad byte after", damage("events.jsonl", lambda text: line() + b"\n\xff\n" + text)),
            ("nothing but the crash", damage("events.jsonl", lambda text: line())),
            ("no time", damage("events.jsonl", lambda text: line().replace(b'"t_ns"', b'"t"') + b"\n" + text)),
        ]:
            with self.subTest(name):
                found = self.decided("FAIL", "skyrelay_crashed", "by itself", "code", edit=edit)
                self.assertEqual((found.rules, found.as_expected), ([], False))
        crash = with_event(event(5, "exit", **BY_ITSELF))
        self.decided("FAIL", "skyrelay_crashed", "bridge", "-11", events=crash, edit=only_events)
        self.decided("FAIL", "skyrelay_crashed", events=lambda rows: without("trigger")(crash(rows)))

        for planned in ("false", 0, None):
            with self.subTest(planned=planned):
                unsure = with_event(event(5, "exit", process="bridge", code=1, planned=planned))
                self.invalid("recording_incomplete", "planned", events=unsure)
        for stopped, verdict, reason in [
            (4, "INVALID", "recording_incomplete"),
            (5, "INVALID", "recording_incomplete"),
            (5.1, "FAIL", "skyrelay_crashed"),
        ]:
            with self.subTest(interrupted=stopped):
                events = lambda rows, t=stopped: with_event(event(t, "interrupted"))(crash(rows))
                self.decided(verdict, reason, events=events)
                self.assertIn("bridge ended with code -11", self.report())

    def test_bridge_crash_is_a_failure(self):
        crash = with_event(event(5, "exit", **BY_ITSELF))
        self.decided("FAIL", "skyrelay_crashed", "bridge", "-11", events=crash)
        self.assertIn("landed, after 2 s", self.report())  # the rest of the flight is still worth reading
        incomplete = lambda rows: without("run_complete")(crash(rows))
        self.decided("FAIL", "skyrelay_crashed", events=incomplete)

    def test_contradicting_events(self):
        def swapped(first, second):
            def change(events):
                names = [e["event"] for e in events]
                a, b = names.index(first), names.index(second)
                events[a], events[b] = events[b], events[a]
                return events

            return change

        exit = {"process": "bridge", "code": 0, "planned": True}
        for words, change in [
            (["'exti'"], with_event(event(5, "exti", **BY_ITSELF))),
            (["no name"], with_event({"t_ns": 5})),
            (["process"], with_event(event(5, "exit", **{**exit, "process": 3}))),
            (["code"], with_event(event(5, "exit", **{**exit, "code": "0"}))),
            (["code"], with_event(event(5, "exit", **{**exit, "code": True}))),
            (["planned"], with_event(event(5, "exit", **{**exit, "planned": "true"}))),
            (["t_ns"], changed("takeoff_accepted", t_ns=True)),
            (["t_ns"], changed("takeoff_accepted", t_ns=1.5)),
            (["t_ns"], changed("takeoff_accepted", t_ns="7")),
            (["t_ns"], changed("takeoff_accepted", t_ns=-7)),
            (["t_ns"], changed("takeoff_accepted", t_ns=10**4000)),
            (["interrupted"], with_event(event(5, "interrupted"))),
            (["no exit", "bridge"], lambda events: [e for e in events if e.get("process") != "bridge"]),
            (["no exit", "px4"], lambda events: [e for e in events if e.get("process") != "px4"]),
            (["2 exits", "relay"], with_event(event(69.5, "exit", process="relay", code=0, planned=True))),
            (["2 times", "trigger"], with_event(event(-0.1, "trigger"), before="trigger")),
            (["2 times", "fault_requested"], with_event(event(-0.01, "fault_requested"), before="fault_requested")),
            (["2 times", "fault_active"], with_event(event(0, "fault_active"), before="fault_active")),
            (["2 times", "run_complete"], with_event(event(69, "run_complete"))),
            (["trigger", "takeoff_sent"], without("takeoff_sent")),
            (["fault_active", "fault_requested"], without("fault_requested")),
            (["fault_requested", "trigger"], without("trigger")),
            (["fault_requested", "before"], swapped("trigger", "fault_requested")),
            (["fault_active", "before"], swapped("fault_requested", "fault_active")),
            (["trigger", "before"], changed("trigger", t_ns=host_ns(-7.1))),
            (["fault_requested", "before"], changed("fault_requested", t_ns=host_ns(-0.2))),
            (["fault_active", "before"], changed("fault_active", t_ns=host_ns(-0.02))),
            (["run_complete", "before"], changed("run_complete", t_ns=host_ns(-0.5))),
            (["gateway", "after run_complete"], changed("gateway", t_ns=host_ns(99))),
        ]:
            with self.subTest(words=words):
                self.invalid("recording_incomplete", *words, events=change)

        def late_exit(events):  # the thread that saw it end was slower than the next one
            return [*events[:-3], events[-2], events[-3], events[-1]]

        self.decided("PASS", None, events=late_exit)

    def test_settings_as_px4_prints_them(self):
        def asked_and_read(asked, read, name="NAV_DLL_ACT"):
            new = f"param {name}: asked {asked}, read {read}"
            return lambda lines: [new if line.startswith(f"param {name}:") else line for line in lines]

        def setting(value):
            return [("NAV_DLL_ACT: 2", f"NAV_DLL_ACT: {value}")]

        for value, asked, read in [
            ("2", "2.0", "2.0000"),
            ("0.35", "0.35", "0.3500"),
            ("0.12345", "0.12345", "0.1235"),
            ("12345.678", "12345.678", "12345.6777"),
            ("-1.5", "-1.5", "-1.5000"),
            ("0", "0", "0"),
        ]:
            with self.subTest(good=value, read=read):
                self.decided("PASS", None, replace=setting(value), setup=asked_and_read(asked, read))
        for value, asked, read in [
            ("2", "2", "0"),
            ("2", "0", "0"),
            ("2", "2", "2.0001"),
            ("2000000", "2000000", "2000001.0000"),
            ("0.35", "0.35", "0.3502"),
            ("0.00004", "0.00004", "0.0000"),
            ("2.00001", "2.00001", "2"),
            ("2", "2", "nan"),
            ("2", "2", ""),
            ("2", "0x2", "2"),
        ]:
            with self.subTest(bad=value, asked=asked, read=read):
                changes = {"replace": setting(value), "setup": asked_and_read(asked, read)}
                self.invalid("setting_not_applied", "NAV_DLL_ACT", **changes)
        height = asked_and_read("10.0", "2.5000", "MIS_TAKEOFF_ALT")
        self.invalid("setting_not_applied", "MIS_TAKEOFF_ALT", "2.5", setup=height)
        for name in ("NAV_DLL_ACT", "MIS_TAKEOFF_ALT"):
            with self.subTest(missing=name):
                gone = lambda lines: [s for s in lines if name not in s]
                self.invalid("setting_not_applied", name, "never", setup=gone)
            with self.subTest(twice=name):
                twice = lambda lines: [*lines, *(s for s in lines if name in s)]
                self.invalid("setting_not_applied", name, "2 times", setup=twice)

    def test_cut_is_proven_both_ways(self):
        for name in ("to_ground", "to_drone"):

            def only_the_other(rows):
                return [row for row in rows if row[DIRECTION] != name or row[T_IN] < host_ns(0)]

            def only_before(rows):  # a send that failed is called dropped as well
                before = [[host_ns(-0.2), "", name, "dropped", 56, 1, ""]]
                return sorted(only_the_other(rows) + before)

            def pause(rows, start=20.05, length=2.1):
                ours = [host_ns(start), host_ns(start + length)]
                kept = [row for row in rows if row[DIRECTION] != name or not ours[0] < row[T_IN] < ours[1]]
                return sorted(kept + [[t, "", name, "dropped", 56, 1, ""] for t in ours])

            def passed(rows, t_in, t_out):
                return sorted([*rows, [t_in, t_out, name, "passed", 56, 1, ""]])

            def dead_before(rows):
                return [row for row in rows if row[DIRECTION] != name or not host_ns(-2.1) < row[T_IN] < host_ns(0)]

            with self.subTest(name):
                self.invalid("fault_not_active", name, "for 70 s", relay=only_the_other)
                self.invalid("fault_not_active", name, "for 70 s", relay=only_before)
                self.invalid("fault_not_active", name, "2.1", relay=pause)
                self.decided("PASS", None, relay=lambda rows: pause(rows, length=1.9))
                # Nothing at the start or at the end is a pause as well.
                self.invalid("fault_not_active", name, relay=lambda rows: pause(rows, start=-0.0001))
                cut = host_ns(0)
                self.decided("PASS", None, relay=lambda rows: passed(rows, cut - 5000, cut))
                self.invalid("fault_not_active", name, "passed", relay=lambda rows: passed(rows, cut - 5000, cut + 1))
                self.invalid("fault_not_active", name, "passed", relay=lambda rows: passed(rows, cut + 1, cut + 2))
                half_a_second = host_ns(0.5)
                late = lambda rows: passed(rows, half_a_second, half_a_second + 1)
                self.invalid("fault_not_active", name, "passed", relay=late)
                self.invalid("fault_not_active", name, "before the cut", relay=dead_before)

    def test_each_recording_reaches_the_end(self):
        def until(t, column=0):
            return lambda rows: [row for row in rows if row[column] <= host_ns(t)]

        end = WATCH_END

        def complete_too_early(events):  # and the exits with it
            return [{**e, "t_ns": host_ns(end - 0.1)} if e["event"] in ("exit", "run_complete") else e for e in events]

        for word, good, bad in [
            ("truth.csv", {"readings": until(end - 0.2)}, {"readings": until(end - 0.7)}),
            ("relay.csv", {"relay": until(end - 1)}, {"relay": until(end - 2.1)}),
            (
                "station.jsonl",
                {"station": lambda rows: rows[:-3]},
                {"station": lambda rows: rows[:-4]},
            ),
            ("before the watch was over", {}, {"events": complete_too_early}),
            ("gateway", {}, {"events": changed("gateway", t_ns=host_ns(end - 0.1))}),
            ("empty", {}, {"station": lambda rows: []}),
            ("empty", {}, {"relay": lambda rows: []}),
            ("empty", {}, {"readings": lambda rows: []}),
            ("before takeoff", {}, {"readings": lambda rows: [r for r in rows if r[1] > host_ns(-7)]}),
        ]:
            with self.subTest(word):
                self.decided("PASS", None, **good)
                self.invalid("recording_incomplete", word, **bad)

    def test_log_of_another_flight(self):
        def log_from(**changes):
            other = self.folder(**changes)
            return lambda folder: (other / "flight.ulg").replace(folder / "flight.ulg")

        for axis in "xyz":
            with self.subTest(axis):
                moved = lambda rows: [{**row, axis: row[axis] + 0.12} for row in rows]
                self.invalid("recording_incomplete", "another flight", axis, edit=log_from(truth=moved))
                close = lambda rows: [{**row, axis: row[axis] + 0.08} for row in rows]
                self.decided("PASS", None, edit=log_from(truth=close))
        self.invalid("recording_incomplete", "another flight", edit=log_from(path=HOVER, states=HOVERED))
        # Broken off before the cut, or begun after it.
        self.invalid("recording_incomplete", "cut", edit=log_from(log_end=-1))
        self.invalid("recording_incomplete", "cut", truth=rows_between(-9, 1))
        self.invalid("recording_incomplete", "takeoff", truth=rows_between(-9, -5))
        self.invalid("recording_incomplete", "takeoff", status=rows_between(-9, -5))
        self.invalid("recording_incomplete", "vehicle_status", status=lambda rows: [])
        self.invalid("recording_incomplete", "true position", truth=lambda rows: [])

    def test_trigger_really_happened(self):
        low = [(-6, 0), (0, 5), (16, 5), (21, 0)]
        self.invalid("no_trigger", "5 m", "8 m", path=low)
        # One wild position is not a flight above 8 m.
        spike = lambda rows: [{**row, "z": START_Z - 8.5} if row["timestamp"] == us(-0.3) else row for row in rows]
        self.invalid("truth_gap", "one position to the next", path=low, truth=spike)
        # High enough half a second later is close enough, because the reading and the cut take time.
        for height, verdict, reason in [(7.6, "PASS", None), (7.3, "INVALID", "no_trigger")]:
            with self.subTest(height=height):
                climbs = [(-6, 0), (0, height), (1, height + 1), (16, 9), (25, 0)]
                self.decided(verdict, reason, path=climbs)

    def test_start_in_the_air(self):
        # Two takeoffs were sent and the first line was lost.
        airborne = with_event(event(-3, "takeoff_sent"), before="trigger")
        lost = without("takeoff_sent", "takeoff_accepted")
        self.invalid("recording_incomplete", "armed", events=lambda e: airborne(lost(e)))
        self.invalid("recording_incomplete", "0.6 s", truth=rows_between(-7.55, -6.95))
        self.decided("PASS", None, truth=rows_between(-7.45, -6.95))

    def test_flew_on_after_the_log(self):
        def up_again(rows, height=0.5):
            return [[*row[:5], START_Z - height, 0.0] if row[2] > us(60) else row for row in rows]

        self.invalid("truth_gap", "after the log", "0.6 m", readings=lambda rows: up_again(rows, 0.6))
        self.decided("PASS", None, readings=lambda rows: up_again(rows, 0.4))

    def test_frozen_truth(self):
        self.invalid("truth_gap", "truth.csv", "1 s", readings=frozen_clock(1))
        # Nothing was read for a while, or the last readings all say the same.
        gone = lambda rows: [row for row in rows if not us(12) < row[2] < us(12.5)]
        self.invalid("truth_gap", "truth.csv", "0.6", readings=gone)
        end = lambda rows: [*rows[:-4], *([*row[:2], *rows[-4][2:]] for row in rows[-4:])]
        self.invalid("truth_gap", "truth.csv", "0.6", readings=end)
        slow = lambda rows: [[row[0], row[1] + 2_000_000_000, *row[2:]] if row is rows[-1] else row for row in rows]
        self.invalid("truth_gap", "truth.csv", readings=slow)
        back = lambda rows: [[*row[:2], row[2] - 300_000, *row[3:]] if row is rows[60] else row for row in rows]
        self.invalid("truth_gap", "back", path=HOVER, states=HOVERED, readings=back)

    def test_stuck_or_jumping_truth(self):
        here = position(5, HOME, DRIFT)
        same = {axis: here[axis] for axis in "xyz"}
        self.decided("PASS", None, truth=rows_between(5, 5.5, **same))
        self.invalid("truth_gap", "did not move", "0.55 s", truth=rows_between(5, 5.6, **same))
        self.invalid("truth_gap", "did not move", truth=rows_between(5, 5.6, **same), path=HOVER, states=HOVERED)
        # Down in an instant, with a vz that knows nothing of it.
        jumps = [*HOME[:4], (16.25, 0)]
        calm = rows_between(16, 17, vz=0.0)
        self.invalid("truth_gap", "the height falls", path=jumps, truth=calm)
        calm_live = lambda rows: [[*row[:6], 0.0] for row in rows]  # the readings come from the same topic
        self.invalid("truth_gap", "the height falls", path=jumps, truth=calm, readings=calm_live)
        hover = {"path": HOVER, "states": HOVERED}
        late_status = lambda rows: rows_between(13.5, 13.5, timestamp=us(13.55))(rows_between(13, 13)(rows))
        self.decided("PASS", None, status=rows_between(13, 13))
        aside = lambda rows: [{**row, "x": row["x"] + 60 * (us(3) < row["timestamp"] < us(20))} for row in rows]
        aside_live = lambda rows: [[*row[:3], row[3] + 60.0 * (us(3) < row[2] < us(20)), *row[4:]] for row in rows]
        for name, words, changes in [
            ("positions stop for 0.6 s", ["0.6 s"], {"truth": rows_between(5.05, 5.55)}),
            ("statuses stop for 1.5 s", ["1.5 s", "vehicle_status"], {"status": rows_between(13.1, 14.1)}),
            ("statuses stop for 1.05 s", ["1.05 s", "vehicle_status"], {"status": late_status}),
            (
                "the gap begins before the trigger",
                ["0.55 s", "vehicle_local_position"],
                {"truth": rows_between(-0.35, 0.1), **hover},
            ),
            ("one wild speed", ["50 m/s", "8.05 s"], {"truth": rows_between(8.05, 8.05, vz=50.0)}),
            ("a wild speed in a run that fails", ["50 m/s"], {"truth": rows_between(8.05, 8.05, vz=50.0), **hover}),
            ("60 m to the side and back", ["60", "one position to the next"], {"truth": aside, "readings": aside_live}),
            ("no number", ["nan"], {"truth": rows_between(12, 12, vz=math.nan)}),
            ("infinite", ["inf"], {"truth": rows_between(12, 12, x=math.inf)}),
            ("time goes back", ["back"], {"truth": rows_between(12, 12, timestamp=us(11.8))}),
            ("the status goes back", ["back", "vehicle_status"], {"status": rows_between(12, 12, timestamp=us(11.2))}),
            ("the log ends early and armed", ["28.6 s"], {"log_end": 40, **hover}),
            ("positions end before the log", ["vehicle_local_position"], {"truth": rows_between(28.05, 32)}),
        ]:
            with self.subTest(name):
                self.invalid("truth_gap", *words, **changes)
        # 0.5 s without a position cannot hide that it never landed, but it can hide an impact.
        self.decided("FAIL", "never_landed", truth=rows_between(5.05, 5.45), **hover)
        self.invalid("truth_gap", "0.5 s", "impact", truth=rows_between(5.05, 5.45))
        self.invalid("truth_gap", "0.1 s", "impact", truth=rows_between(29, 29))
        self.decided("PASS", None, truth=rows_between(30.5, 30.5))
        self.decided("FAIL", "too_far", truth=rows_between(5.05, 5.45), drift=[(-6, 0), (20, 6)])
        # Before the trigger nothing is decided by it.
        self.decided("PASS", None, truth=rows_between(-5, -4))

    def test_the_readings_saw_it_fall(self):
        def live(t, vz):
            return lambda rows: [[*row[:6], vz] if row[2] == us(t) else row for row in rows]

        self.invalid("truth_gap", "1.6 m/s", "truth.csv", readings=live(20, 1.6))
        self.invalid("truth_gap", "0.4 m/s", "truth.csv", readings=live(20, 0.4))
        self.decided("PASS", None, readings=live(20, 1.4))
        self.invalid("truth_gap", "truth.csv", readings=live(20, 9.0), path=HOVER, states=HOVERED)
        # Already over the limit in the log, before the cut, or after the landing.
        self.decided("FAIL", "too_fast", readings=live(20, 9.0), truth=falling_at(22, 3.5))
        self.decided("PASS", None, readings=live(-1, 9.0))
        self.decided("PASS", None, readings=live(30.4, 9.0))

    def test_clock_slow_and_fast(self):
        for rate, verdict, reason in [
            (0.951, "PASS", None),
            (1.049, "PASS", None),
            (0.949, "INVALID", "clock_rate"),
            (1.051, "INVALID", "clock_rate"),
        ]:
            with self.subTest(rate=rate):
                self.decided(verdict, reason, *([] if reason is None else ["5.1 %"]), rate=rate)
        for part, whole, rate in [(19, 20, 0.95), (21, 20, 1.05)]:
            for more_ns, verdict, reason in [(0, "PASS", None), (2, "INVALID", "clock_rate")]:

                def exactly(rows):
                    first, last = rows[0], rows[-1]
                    drone_us = (last[2] - first[2]) // part * part
                    wrong_way = more_ns if rate < 1 else -more_ns
                    middle = (first[0] + first[1]) // 2 + drone_us // part * whole * 1000 + wrong_way
                    return [*rows[:-1], [middle - 1000, middle + 1000, first[2] + drone_us, *last[3:]]]

                with self.subTest(rate=rate, more_ns=more_ns):
                    self.decided(verdict, reason, rate=rate, readings=exactly)
        self.invalid("truth_gap", "0.6", readings=frozen_clock(0.6))
        self.decided("PASS", None, readings=frozen_clock(0.45))


class DamagedFolders(JudgeCase):
    def test_damaged_folders_never_raise(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        for _ in range(2):  # the second time it holds the first verdict
            found = judge(empty)
            self.assertEqual((found.verdict, found.reason), ("INVALID", "recording_incomplete"))
            self.assertIn("flight.ulg", found.detail)

        def cut(name, share):
            def edit(folder):
                data = (folder / name).read_bytes()
                (folder / name).write_bytes(data[: int(len(data) * share)])

            return edit

        def swap(name, old, new):
            def edit(folder):
                data = (folder / name).read_bytes()
                self.assertIn(old, data)
                (folder / name).write_bytes(data.replace(old, new, 1))

            return edit

        def fifo(folder):
            (folder / "relay.csv").unlink()
            os.mkfifo(folder / "relay.csv")

        def link(folder):
            (folder / "relay.csv").rename(folder / "elsewhere.csv")
            (folder / "relay.csv").symlink_to("elsewhere.csv")

        def huge(folder):  # takes no room on the disk
            os.truncate(folder / "relay.csv", 1_000_000_001)

        self.invalid("truth_gap", "flight log", edit=cut("flight.ulg", 0.5), path=HOVER, states=HOVERED)
        for word, edit in [
            ("events.jsonl", lambda folder: cut("events.jsonl", 0.99)(folder)),
            ("relay.csv is not a file", fifo),
            ("relay.csv is a link", link),
            ("relay.csv is over 1 GB", huge),
            ("flight.ulg", swap("flight.ulg", b"ULog", b"Ulog")),
            ("truth.csv line 1", swap("truth.csv", b"vz", b"v")),
            ("truth.csv line 2", swap("truth.csv", b"1.00000,", b"one,")),
            ("truth.csv line 2", swap("truth.csv", b"1.00000,", b"nan,")),
            ("truth.csv line 2", swap("truth.csv", b"1.00000,", b"1" * 400 + b",")),
            ("truth.csv line 2", swap("truth.csv", b"1.00000,", b"")),
            ("relay.csv line 2", swap("relay.csv", b"to_drone", b"to_moon")),
            ("relay.csv line 2", swap("relay.csv", b"passed", b"kept")),
            ("relay.csv line 2", swap("relay.csv", b",56,", b",5_6,")),
            ("relay.csv line 2", swap("relay.csv", b"passed", b"dropped")),
            ("UTF-8", swap("setup.txt", b"commit", b"\xff")),
            ("UTF-8", swap("station.jsonl", b"pong", b"\xff")),
            ("station.jsonl line 1", swap("station.jsonl", b'"t_ns"', b'"t"')),
            ("station.jsonl line 1", swap("station.jsonl", b'"pong"', b"NaN")),
            ("station.jsonl line 1", swap("station.jsonl", b'"pong"', b"[" * 100_000)),
            ("events.jsonl line 1", swap("events.jsonl", b"{", b"[")),
            ("within_s", swap("experiment.yaml", b"within_s: 60, ", b"")),
        ]:
            with self.subTest(word=word):
                self.invalid("recording_incomplete", word, edit=edit)
        last_first = lambda rows: [rows[-1], *rows[:-1]]
        for where, record in [
            ("truth.csv line 3", "readings"),
            ("relay.csv line 3", "relay"),
            ("station.jsonl line 2", "station"),
        ]:
            with self.subTest(back_in_time=where):
                self.invalid("recording_incomplete", where, "back", **{record: last_first})
        overlap = lambda rows: [[row[0] - 200_000_000, *row[1:]] if row is rows[9] else row for row in rows]
        self.invalid("recording_incomplete", "truth.csv line 11", "back", readings=overlap)
        end_before_start = lambda rows: [[row[0], row[0] - 1, *row[2:]] if row is rows[9] else row for row in rows]
        self.invalid("recording_incomplete", "truth.csv line 11", "within one reading", readings=end_before_start)
        self.invalid("recording_incomplete", "relay.csv line 11", "back", relay=end_before_start)

    def test_every_file_cut_at_20_places(self):
        whole = {name: (self.last / name).read_bytes() for name in FILES}
        for name in FILES:
            for part in range(20):
                with self.subTest(name=name, part=part):
                    (self.last / name).write_bytes(whole[name][: len(whole[name]) * part // 20])
                    found = judge(self.last)
                    if found.verdict == "PASS":
                        self.assertEqual(name, "flight.ulg")
                        status = read_topics(self.last / name, {"vehicle_status": ["timestamp", "arming_state"]})
                        self.assertEqual(status["vehicle_status"][-1]["arming_state"], 1)
                        self.assertGreater(status["vehicle_status"][-1]["timestamp"], us(0))
                    else:
                        self.assertEqual(found.verdict, "INVALID")
            (self.last / name).write_bytes(whole[name])

    def test_changed_bytes_never_raise(self):
        dice = random.Random(7)
        whole = {name: (self.last / name).read_bytes() for name in FILES}
        seen = set()
        for round in range(150):
            name = FILES[round % len(FILES)]
            data = bytearray(whole[name])
            digits = [at for at, byte in enumerate(data) if chr(byte).isdigit()]
            for _ in range(dice.choice((1, 3, 30))):
                if round % 2:
                    data[dice.randrange(len(data))] = dice.randrange(256)
                else:  # stays readable, and says something else
                    data[dice.choice(digits)] = dice.choice(b"0123456789")
            (self.last / name).write_bytes(data)
            with self.subTest(name=name, round=round):
                seen.add(judge(self.last).reason)
            (self.last / name).write_bytes(whole[name])
        self.assertIn("recording_incomplete", seen)

    def test_expected_never_changes_the_verdict(self):
        for flight in ({}, {"path": HOVER, "states": HOVERED}):
            with self.subTest(flight=flight):
                right, wrong = (judge(self.folder(replace=change, **flight)) for change in ((), [EXPECT_HOVER]))
                self.assertEqual(
                    (right.verdict, right.reason, right.detail, right.rules),
                    (wrong.verdict, wrong.reason, wrong.detail, wrong.rules),
                )
                self.assertNotEqual(right.as_expected, wrong.as_expected)

    def test_as_expected(self):
        hover = {"path": HOVER, "states": HOVERED}
        self.assertTrue(self.decided("FAIL", "never_landed", replace=[EXPECT_HOVER], **hover).as_expected)
        self.assertNotIn("reasons", self.report())
        other = [(EXPECT_HOVER[0], EXPECT_HOVER[1].replace("never_landed", "too_far"))]
        self.assertFalse(self.decided("FAIL", "never_landed", replace=other, **hover).as_expected)
        unknown = [(EXPECT_HOVER[0], EXPECT_HOVER[1].replace("never_landed", "never_landd"))]
        self.assertFalse(self.decided("FAIL", "never_landed", replace=unknown, **hover).as_expected)
        for word in ("never\\_landd", "too\\_fast, never\\_landed, too\\_far"):
            self.assertIn(word, self.report())
        crash = with_event(event(5, "exit", **BY_ITSELF))
        self.assertFalse(self.decided("FAIL", "skyrelay_crashed", events=crash, replace=[EXPECT_HOVER]).as_expected)
        broken = lambda folder: (folder / "experiment.yaml").write_text("name: [")
        self.invalid("recording_incomplete", "experiment.yaml", edit=broken)


class Output(JudgeCase):
    def test_judging_twice_gives_the_same_file(self):
        for changes in ({}, {"path": HOVER, "states": HOVERED}, {"events": without("run_complete")}):
            folder = self.folder(**changes)
            written = []
            for before in (None, '{"verdict": "PASS"}\n', "no JSON at all"):
                if before is not None:
                    (folder / "verdict.json").write_text(before)
                judge(folder)
                written.append([(folder / name).read_bytes() for name in ("verdict.json", "report.md")])
            self.assertEqual(written[0], written[1])
            self.assertEqual(written[0], written[2])
            self.assertNotIn(str(self.tmp).encode(), b"".join(written[0]))

    def test_output_is_strict_and_replaced_whole(self):
        text = (self.last / "verdict.json").read_text()
        self.assertEqual((text.count("\n"), text[-1]), (1, "\n"))
        verdict = json.loads(text)
        self.assertEqual(list(verdict), ["verdict", "reason", "detail", "rules", "as_expected"])
        [rule] = verdict["rules"]
        self.assertEqual(list(rule), ["rule", "held", "reason", "tested_s", "numbers"])
        self.assertEqual(rule["numbers"], {"landed_after_s": 30.0, "distance_m": 0.7, "max_descent_mps": 1.0})

        outside = self.tmp / "published.json"
        outside.write_text("keep me")
        for name in ("verdict.json", "report.md"):
            (self.last / name).unlink()
            (self.last / name).symlink_to(outside)
        judge(self.last)
        self.assertEqual(outside.read_text(), "keep me")
        self.assertEqual((self.last / "verdict.json").read_text(), text)
        self.assertEqual(sorted(p.name for p in self.last.iterdir()), sorted([*FILES, "verdict.json", "report.md"]))

        no_number = {RULE: lambda evidence, limits: RuleResult(RULE, True, None, 1.0, {"max_descent_mps": math.nan})}
        with mock.patch.dict(RULES, no_number), self.assertRaises(ValueError):
            judge(self.last)
        self.assertEqual((self.last / "verdict.json").read_text(), text)

    def test_report_tells_this_run(self):
        def one_failed_send(rows):
            return sorted([*rows, [host_ns(-1.5), "", "to_drone", "dropped", 56, 1, ""]])

        setup = lambda lines: [*lines, "image: # no heading", "```", "<b>note</b>\x1b[31m"]
        self.decided("PASS", None, relay=one_failed_send, setup=setup, events=changed("relay", code=4))
        report = self.report()
        for words in [
            "Does the drone come home by itself",
            "Predicted: PASS",
            "- −0.1 s: trigger",
            "- 11.5 s: PX4 called the link lost",
            "- 16 s: left hover",
            "nav\\_state 5",
            "- 30 s: disarmed",
            "- 30 s: landed, after 2 s",
            "allowed: 60 s",
            "to\\_ground: 32 datagrams",
            "the slowest in 0.2 ms",
            "fastest descent in the flight log: 1 m/s (allowed: 3 m/s)",
            "distance from the start: 0.7 m (allowed: 5 m)",
            "1 could not be sent; 71 dropped after it",
            "2 % slow",
            "relay ended with code 4",
            "\n    image: # no heading\n    ```\n    <b>note</b>",
        ]:
            with self.subTest(words):
                self.assertIn(words, report)
        self.assertNotIn("\x1b", report)
        self.decided("FAIL", "never_landed", path=HOVER, states=HOVERED)
        for words in ("- 11.5 s: PX4 called the link lost", "after the cut: left hover", "after the cut: disarmed"):
            with self.subTest(words):
                self.assertIn(words, self.report())
        self.assertNotIn("the log ended", self.report())
        self.invalid("clock_rate", "6", rate=0.94)
        for words in ("decides nothing", "This run says nothing about that", "- 30 s: disarmed", "6 % slow"):
            with self.subTest(words):
                self.assertIn(words, self.report())
        self.invalid("no_trigger", "8 m", events=without("trigger", "fault_requested", "fault_active"))
        self.assertIn("No timeline", self.report())

    def test_report_numbers(self):
        def slower(rows):  # 200 rows to the ground before the cut, held up for 0.01 to 2 ms
            kept = [row for row in rows if row[DIRECTION] == "to_drone" or row[T_IN] > host_ns(0)]
            times = [(host_ns(-1) + n * 1_000_000, n * 10_000) for n in range(1, 201)]
            return sorted([*kept, *([t, t + held, "to_ground", "passed", 56, 1, ""] for t, held in times)])

        def slower_clock_before_the_cut(rows):
            cut = host_ns(0)
            stretched = lambda ns: cut - round((cut - ns) * 0.98 / 0.96) if ns < cut - 100_000_000 else ns
            return [[stretched(row[0]), stretched(row[1]), *row[2:]] for row in rows]

        self.decided("PASS", None, relay=slower, readings=slower_clock_before_the_cut)
        for words in [
            "200 datagrams passed before the cut, 99 % of them within 1.98 ms",
            "- before the cut: 4 % slow",
            "- after the cut: 2 % slow",
        ]:
            with self.subTest(words):
                self.assertIn(words, self.report())

    def test_text_from_files_cannot_break_the_report(self):
        name = with_event(event(5, "exit", process="a\n# b|<i>\ud800`*", code=1, planned=False))
        self.invalid("lab_process_died", "a\\n# b", events=name)
        self.assertNotIn("\n# b", self.report())
        self.assertNotIn("<i>", self.report().replace("\\<i\\>", ""))

    def test_folders_that_are_no_evidence(self):
        for name, prepare in [
            ("gone", lambda path: None),
            ("a file", lambda path: path.touch()),
            ("my home", lambda path: (path.mkdir(), (path / "notes.txt").touch())),
            ("published", lambda path: (path.mkdir(), (path / "verdict.json").touch(), (path / "chart.svg").touch())),
            ("blocked", lambda path: (path.mkdir(), (path / "verdict.json").mkdir())),
            ("half blocked", lambda path: (path.mkdir(), (path / "report.md").mkdir())),
        ]:
            with self.subTest(name):
                path = self.tmp / name
                prepare(path)
                before = sorted(self.tmp.rglob("*"))
                with self.assertRaises(CannotJudge) as caught:
                    judge(path)
                self.assertIn(name, str(caught.exception))
                self.assertEqual(sorted(self.tmp.rglob("*")), before)

    def start(self, *command):
        done = subprocess.run(command, cwd=LAB, capture_output=True, text=True, timeout=30)
        self.assertNotIn("Traceback", done.stderr)
        return done

    def test_lab_judge_exit_codes(self):
        lab = LAB / "lab"
        hover = {"path": HOVER, "states": HOVERED}
        for code, words, changes in [
            (0, ["PASS: landed 30 s", "(as predicted)"], {}),
            (1, ["FAIL never_landed: ", "9.75 m", "(not as predicted)"], hover),
            (1, ["FAIL never_landed: ", "(as predicted)"], {**hover, "replace": [EXPECT_HOVER]}),
            (3, ["INVALID recording_incomplete: ", "run_complete"], {"events": without("run_complete")}),
        ]:
            with self.subTest(words=words):
                done = self.start(lab, "judge", self.folder(**changes))
                self.assertEqual((done.returncode, done.stderr, done.stdout.count("\n")), (code, "", 1), done)
                for word in words:
                    self.assertIn(word, done.stdout)
                self.assertEqual("predicted" in done.stdout, code != 3)
        odd = with_event(event(5, "exit", process="r\u00e9lais", code=1, planned=False))
        with mock.patch.dict(os.environ, PYTHONIOENCODING="ascii"):
            self.assertIn("r\\xe9lais", self.start(lab, "judge", self.folder(events=odd)).stdout)

        blocked = self.folder()
        (blocked / "verdict.json").mkdir()
        for arguments in [["judge", blocked], ["judge", self.tmp / "gone"], ["judge", self.tmp]]:
            with self.subTest(arguments=arguments):
                done = self.start(lab, *arguments)
                self.assertEqual((done.returncode, done.stdout, done.stderr.count("\n")), (2, "", 1), done)
                self.assertIn("lab judge: ", done.stderr)
        self.assertFalse((blocked / "report.md").exists())
        for arguments in [[], ["run", "x.yaml"], ["judge"], ["judge", ""], ["judge", self.last, self.last]]:
            with self.subTest(arguments=arguments):
                done = self.start(lab, *arguments)
                self.assertEqual((done.returncode, done.stdout), (2, ""))
                self.assertIn("lab judge FOLDER", done.stderr)

    def test_exit_code_1_only_means_fail(self):
        good, gone = self.folder(), self.tmp / "gone"
        bad = self.folder(path=HOVER, states=HOVERED)
        closed, full = (">&-", "2>&-", ">&- 2>&-"), (">/dev/full", "2>/dev/full", ">/dev/full 2>&1")
        no_reader = (">&3", "2>&3", ">&3 2>&1")
        pipe = "exec 3> >(:); wait $!"  # once the wait is over, nobody reads what goes to 3
        # Python keeps text back for its exit or not, depending on this variable.
        for python, where in product(("-u PYTHONUNBUFFERED", "PYTHONUNBUFFERED=1"), closed + full + no_reader):
            run = f'{pipe}; env {python} "$@" {where}'
            for arguments, code in [(["judge", good], 0), (["judge", bad], 1), (["judge", gone], 2), ([], 2)]:
                with self.subTest(python=python, where=where, code=code):
                    done = self.start("bash", "-c", run, "bash", LAB / "lab", *arguments)
                    self.assertEqual(done.returncode, code, done)

    def test_a_broken_judge_is_no_verdict(self):
        folder = self.folder()
        run = f"sys.argv = ['lab', 'judge', {str(folder)!r}]; runpy.run_module('skyrelay_lab', run_name='__main__')"
        breaks = f"from skyrelay_lab import rules; rules.RULES[{RULE!r}] = lambda evidence, limits: 1 / 0; "
        for name, before, words in [
            ("PyYAML is missing", "sys.modules['yaml'] = None; ", ["yaml", "requirements.txt"]),
            ("a rule that divides by zero", breaks, ["ZeroDivisionError", "division by zero"]),
        ]:
            with self.subTest(name):
                done = self.start(sys.executable, "-c", f"import runpy, sys; {before}{run}")
                self.assertEqual((done.returncode, done.stdout, done.stderr.count("\n")), (2, "", 1), done)
                for word in words:
                    self.assertIn(word, done.stderr)
                self.assertFalse((folder / "verdict.json").exists())


if __name__ == "__main__":
    unittest.main()
