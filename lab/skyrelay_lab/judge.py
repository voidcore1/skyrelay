"""Decides what a recorded flight showed: PASS, FAIL, or INVALID when the evidence does not hold.

It reads the files in one folder and writes verdict.json and report.md there. It starts nothing
and talks to nobody, so an old flight can be judged again at any time.
"""
import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from skyrelay_lab import report
from skyrelay_lab.evidence import (
    DIRECTIONS,
    DISARMED,
    TRUTH_TOPIC,
    Clock,
    Evidence,
    Unusable,
    check_flight_log,
    fault_us,
    figure,
    first_ns,
    height,
    is_time,
    load,
    read_experiment,
    readable_events,
    seconds,
    shown,
    start_of,
    watch_end_ns,
)
from skyrelay_lab.experiment import LANDED_BELOW_M
from skyrelay_lab.rules import RULES, RuleResult, describe

SKYRELAY = ("bridge", "gateway")
PROCESSES = (*SKYRELAY, "relay", "recorder", "px4")
STEPS = ("takeoff_sent", "trigger", "fault_requested", "fault_active", "run_complete")
LONGEST_TRUTH_GAP_S = 0.5
LONGEST_STATUS_GAP_S = 1.0  # PX4 writes one every 0.5 s, and one at every change
LONGEST_RELAY_PAUSE_S = 2.0  # one missed heartbeat of the bridge, which sends one each second
LONGEST_STATION_PAUSE_S = 3.0
NEAR_THE_CUT_US = 500_000
CLOCK_PERCENT = 5
# A fall from 100 m, the highest takeoff, reaches 44 m/s. The rest is for two rows close together.
FASTEST_MPS, CLOSE_ROWS_M = 50, 0.1


class CannotJudge(Exception):
    """There is nothing to judge here, or no place for the result. No verdict was written."""


@dataclass
class Verdict:
    verdict: str
    reason: str | None
    detail: str
    rules: list[RuleResult]
    as_expected: bool


def judge(folder: Path) -> Verdict:
    _refuse_a_folder_without_evidence(folder)
    events = readable_events(folder)
    evidence = problem = None
    try:
        evidence = load(folder)
    except Unusable as unusable:
        problem = unusable
    # A crash of SkyRelay is what the lab looks for, so it counts however broken the rest is.
    crash = _crash(events)
    if crash:
        verdict = _crashed(crash)
    elif problem:
        verdict = _invalid(problem)
    else:
        verdict = decide(evidence)
    experiment = evidence.experiment if evidence else _experiment(folder)
    try:
        report.write(folder, verdict, experiment, evidence, events)
    except OSError as error:
        raise CannotJudge(f"{folder}: cannot write the verdict: {error.strerror}") from error
    return verdict


def decide(evidence: Evidence) -> Verdict:
    """The checks in their order. The first one that does not hold makes the run INVALID."""
    try:
        check_events_fit_together(evidence)
        check_every_process_ended_when_told(evidence)
        check_settings(evidence)
        check_triggered(evidence)
        check_nothing_passed_after_the_cut(evidence)
        check_recordings_reach_the_end(evidence)
        check_link_was_up_and_stayed_cut(evidence)
        check_flight_log(evidence)
        check_truth_has_no_gap(evidence)
        check_drone_was_high_enough(evidence)
        check_clock_rate(evidence)
        results = [_apply(name, evidence, limits) for name, limits in evidence.experiment.rules.items()]
    except Unusable as problem:
        return _invalid(problem)
    broken = [result for result in results if not result.held]
    detail = ". ".join(describe(evidence, result) for result in broken or results)
    expected = evidence.experiment.expected
    if not broken:
        return Verdict("PASS", None, detail, results, expected.verdict == "pass")
    as_expected = [(result.rule, result.reason) for result in broken] == [(expected.rule, expected.reason)]
    return Verdict("FAIL", broken[0].reason, detail, results, as_expected)


def _apply(name, evidence, limits):
    result = RULES[name](evidence, limits)
    if not (math.isfinite(result.tested_s) and result.tested_s > 0):
        raise Unusable("rule_not_tested", f"{name} was put to the test for {result.tested_s} s")
    return result


def _crash(events):
    """The first exit of SkyRelay that nobody asked for, or None."""
    stopped = [e["t_ns"] for e in events if e.get("event") == "interrupted" and is_time(e.get("t_ns"))]
    for event in events:
        if event.get("event") != "exit" or event.get("process") not in SKYRELAY or event.get("planned") is not False:
            continue
        # Ctrl-C reaches the bridge and the gateway too. Ending on it is what they were told to do.
        if is_time(event.get("t_ns")) and any(t_ns <= event["t_ns"] for t_ns in stopped):
            continue
        return event
    return None


def _crashed(event):
    code = event.get("code")
    how = f"with code {code}" if type(code) is int else "and its exit code is not on record"
    return Verdict("FAIL", "skyrelay_crashed", f"the {event['process']} ended by itself, {how}", [], False)


def _invalid(problem):
    # PyYAML and the files themselves can put any character into a message, and it has to stay one line.
    return Verdict("INVALID", problem.reason, report.one_line(problem.detail), [], False)


def _experiment(folder):
    """The experiment of a folder that is otherwise broken, so that the report can name it."""
    try:
        return read_experiment(folder)
    except Unusable:
        return None


def _refuse_a_folder_without_evidence(folder):
    try:
        names = {path.name for path in folder.iterdir()}
    except (OSError, ValueError) as problem:
        why = getattr(problem, "strerror", None) or problem
        raise CannotJudge(f"{folder}: cannot be opened as a folder: {why}") from problem
    # Otherwise a slip of the hand would write a verdict into my home folder, or over a published one.
    if names - set(report.WRITTEN) and not names & {"events.jsonl", "flight.ulg", "truth.csv", "relay.csv"}:
        raise CannotJudge(f"{folder}: holds other files and no recorded flight")
    for name in report.WRITTEN:
        if (folder / name).is_dir() and not (folder / name).is_symlink():
            raise CannotJudge(f"{folder}: cannot write the verdict: {name} is a folder")


# The checks, in the order in which they are asked


def check_events_fit_together(evidence):
    events = evidence.events
    counts = Counter(event["event"] for event in events)
    if counts["interrupted"]:
        raise Unusable("recording_incomplete", "the run was interrupted by hand")
    for name in STEPS[1:]:
        if counts[name] > 1:
            raise Unusable("recording_incomplete", f"events.jsonl has {name} {counts[name]} times")
    last = events[-1]["event"] if events else "nothing"
    if last != "run_complete":
        raise Unusable("recording_incomplete", f"the last event is {shown(last)} and not run_complete")
    for earlier, later in pairwise(STEPS[:-1]):
        if counts[later] and not counts[earlier]:
            raise Unusable("recording_incomplete", f"events.jsonl has {later} but no {earlier}")
    firsts = {}
    for line, event in enumerate(events):
        firsts.setdefault(event["event"], (line, event["t_ns"]))
    for earlier, later in pairwise(name for name in STEPS if name in firsts):
        if firsts[later][0] < firsts[earlier][0] or firsts[later][1] < firsts[earlier][1]:
            raise Unusable("recording_incomplete", f"events.jsonl has {later} before {earlier}")
    for event in events:
        # Other lines may come late, because a thread that waits for a process to end writes them.
        if event["event"] == "exit" and event["t_ns"] > events[-1]["t_ns"]:
            raise Unusable("recording_incomplete", f"{shown(event['process'])} ended after run_complete")


def check_every_process_ended_when_told(evidence):
    for event in evidence.events:
        if event["event"] == "exit" and not event["planned"]:
            raise Unusable("lab_process_died", f"{shown(event['process'])} ended by itself with code {event['code']}")
    for name in PROCESSES:
        exits = sum(event["event"] == "exit" and event["process"] == name for event in evidence.events)
        if exits != 1:
            # Without this, a crash that nobody wrote down would look like a flight without one.
            often = f"{exits} exits" if exits else "no exit"
            raise Unusable("recording_incomplete", f"events.jsonl has {often} of {name}, and each process ends once")


def check_settings(evidence):
    asked = {name: value for vehicle in evidence.experiment.fleet for name, value in vehicle.px4_params.items()}
    asked["MIS_TAKEOFF_ALT"] = evidence.experiment.takeoff_m
    for name, value in asked.items():
        lines = [line for line in evidence.setup if line.startswith(f"param {name}:")]
        if len(lines) != 1:
            often = f"{len(lines)} times" if lines else "never"
            raise Unusable("setting_not_applied", f"{name} was read back {often}, not once")
        said = re.fullmatch(f"param {name}: asked (.*), read (.*)", lines[0])
        if not said:
            raise Unusable("setting_not_applied", f"setup.txt does not say what was asked and read of {name}")
        asked_text, read_text = said.groups()
        if _plain_number(asked_text) != value:
            raise Unusable("setting_not_applied", f"{name} should be {value}, and {shown(asked_text)} was asked for")
        if not _reads_back(value, read_text):
            raise Unusable("setting_not_applied", f"{name} was set to {value} and reads {shown(read_text)}")


def _plain_number(text):
    if not re.fullmatch(r"-?[0-9]{1,30}(\.[0-9]{1,30})?", text):
        return None
    return float(text) if "." in text else int(text)


def _reads_back(value, text):
    read = _plain_number(text)
    if read is None:
        return False
    if "." not in text or float(value).is_integer():
        return read == value
    # PX4 keeps decimals as 32-bit floats and prints four places. That may hide a small
    # difference, but must not hide that a setting is still 0.
    return read != 0 and abs(read - value) <= 0.00005 + abs(value) / 1_000_000


def check_triggered(evidence):
    if first_ns(evidence, "trigger") is None:
        tries = sum(event["event"] == "takeoff_sent" for event in evidence.events)
        needed = figure(evidence.experiment.trigger.true_height_above_m)
        raise Unusable("no_trigger", f"the drone was never seen above {needed} m; takeoffs sent: {tries}")


def check_nothing_passed_after_the_cut(evidence):
    cut_ns = first_ns(evidence, "fault_active")
    if cut_ns is None:
        raise Unusable("fault_not_active", "the relay never said that it had cut the link")
    late = [row for row in evidence.relay if row.action == "passed" and max(row.t_in_ns, row.t_out_ns) > cut_ns]
    if late:
        after_ns = max(late[0].t_in_ns, late[0].t_out_ns) - cut_ns
        raise Unusable(
            "fault_not_active",
            f"datagrams that passed after the cut: {len(late)}, the first {late[0].direction} "
            f"{after_ns / 1e9:.9f} s after it",
        )


def check_recordings_reach_the_end(evidence):
    """run_complete alone proves little, because it is written after everything was stopped."""
    end_ns = watch_end_ns(evidence)
    for event in evidence.events:
        if event["event"] in ("run_complete", "exit") and event["t_ns"] < end_ns:
            who = event.get("process", "run_complete")
            early_s = figure((end_ns - event["t_ns"]) / 1e9)
            raise Unusable("recording_incomplete", f"{shown(who)} came {early_s} s before the watch was over")
    for name, times, longest_s in (
        ("truth.csv", [reading.t_ns for reading in evidence.readings], LONGEST_TRUTH_GAP_S),
        ("relay.csv", [row.t_in_ns for row in evidence.relay], LONGEST_RELAY_PAUSE_S),
        ("station.jsonl", evidence.station, LONGEST_STATION_PAUSE_S),
    ):
        if not times:
            raise Unusable("recording_incomplete", f"{name} is empty")
        if end_ns - times[-1] > longest_s * 1e9:
            early_s = figure((end_ns - times[-1]) / 1e9)
            raise Unusable("recording_incomplete", f"{name} ends {early_s} s before the watch was over")
    if evidence.readings[0].t_after_ns > first_ns(evidence, "takeoff_sent"):
        raise Unusable("recording_incomplete", "truth.csv has no reading from before takeoff was first sent")


def check_link_was_up_and_stayed_cut(evidence):
    cut_ns, end_ns = first_ns(evidence, "fault_active"), watch_end_ns(evidence)
    watch_s = figure(evidence.experiment.watch_for_s)
    longest_ns = LONGEST_RELAY_PAUSE_S * 1e9
    for direction in DIRECTIONS:
        rows = [row for row in evidence.relay if row.direction == direction]
        # A send that failed before the cut is called dropped as well, so only later rows prove it.
        dropped = [row.t_in_ns for row in rows if row.action == "dropped" and cut_ns <= row.t_in_ns < end_ns]
        pause_ns, begin_ns = _longest_pause([cut_ns, *dropped, end_ns])
        if pause_ns > longest_ns:
            raise Unusable(
                "fault_not_active",
                f"nothing was dropped {direction} for {figure(pause_ns / 1e9)} s, from "
                f"{figure((begin_ns - cut_ns) / 1e9)} s after the cut on, in a watch of {watch_s} s",
            )
        if not any(row.action == "passed" and cut_ns - longest_ns <= row.t_in_ns for row in rows):
            raise Unusable(
                "fault_not_active",
                f"nothing passed {direction} in the {figure(LONGEST_RELAY_PAUSE_S)} s before the cut, "
                f"so that link was dead already",
            )


def check_truth_has_no_gap(evidence):
    _check_log_has_no_gap(evidence)
    _check_readings_go_on(evidence.readings)
    _check_position_never_jumps(evidence)
    # Standing still looks the same as a truth that is stuck, so only the air counts.
    start, still = start_of(evidence), evidence.truth[0]
    for position in evidence.truth:
        if (position.x, position.y, position.z) != (still.x, still.y, still.z):
            still = position
        elif position.t_us - still.t_us > LONGEST_TRUTH_GAP_S * 1e6 and height(start, position) >= LANDED_BELOW_M:
            raise Unusable(
                "truth_gap",
                f"the true position did not move for {seconds(position.t_us - still.t_us)} s, "
                f"{figure(height(start, position))} m up in the air",
            )


def _check_log_has_no_gap(evidence):
    truth, status = evidence.truth, evidence.status
    clock = Clock(evidence.readings)
    trigger_us = clock.drone_us(first_ns(evidence, "trigger"))
    end_us = clock.drone_us(watch_end_ns(evidence))
    early_us = end_us - truth[-1].t_us
    if early_us > LONGEST_TRUTH_GAP_S * 1e6 and status[-1].arming_state != DISARMED:
        raise Unusable(
            "truth_gap",
            f"the flight log ends {seconds(early_us)} s before the watch was over, with PX4 still armed",
        )
    log_end_us = max(truth[-1].t_us, status[-1].t_us)
    for topic, rows, longest_s in (
        (TRUTH_TOPIC, truth, LONGEST_TRUTH_GAP_S),
        ("vehicle_status", status, LONGEST_STATUS_GAP_S),
    ):
        later = [row.t_us for row in rows if row.t_us > trigger_us]
        before = [row.t_us for row in rows if row.t_us <= trigger_us][-1:]
        pause_us, begin_us = _longest_pause([*before, *later, log_end_us])
        if pause_us > longest_s * 1e6:
            raise Unusable(
                "truth_gap",
                f"the flight log has no {topic} for {seconds(pause_us)} s, from "
                f"{seconds(begin_us - fault_us(evidence))} s after the cut on",
            )


def _check_position_never_jumps(evidence):
    start = start_of(evidence)
    for before, after in pairwise(evidence.truth):
        step_m = math.dist((before.x, before.y, before.z), (after.x, after.y, after.z))
        if before.t_us >= start.t_us and step_m > CLOSE_ROWS_M + FASTEST_MPS * (after.t_us - before.t_us) / 1e6:
            raise Unusable(
                "truth_gap",
                f"in the flight log the drone is {figure(step_m)} m away from one position to the next, "
                f"{seconds(after.t_us - fault_us(evidence))} s after the cut",
            )


def _check_readings_go_on(readings):
    newest_ns = [readings[0].t_ns]  # when the drone's clock was last seen to go on
    for before, reading in pairwise(readings):
        if reading.drone_us < before.drone_us:
            at_s = seconds(reading.drone_us)
            raise Unusable("truth_gap", f"the drone's clock goes back to {at_s} s in truth.csv")
        if reading.drone_us > before.drone_us:
            newest_ns.append(reading.t_ns)
    pause_ns, begin_ns = _longest_pause([*newest_ns, readings[-1].t_ns])
    if pause_ns > LONGEST_TRUTH_GAP_S * 1e9:
        raise Unusable(
            "truth_gap",
            f"in truth.csv the drone's clock stood still, or was not read, for {figure(pause_ns / 1e9)} s "
            f"at {seconds(Clock(readings).drone_us(begin_ns))} s",
        )


def _longest_pause(times):
    """The longest time between two neighbours, and when it began."""
    return max((after - before, before) for before, after in pairwise(times))


def check_drone_was_high_enough(evidence):
    """The trigger came from a reading during the flight. The log has to agree with it."""
    start, cut_us = start_of(evidence), fault_us(evidence)
    near = [row for row in evidence.truth if abs(row.t_us - cut_us) <= NEAR_THE_CUT_US]
    highest = max(height(start, row) for row in near)
    needed = evidence.experiment.trigger.true_height_above_m
    if highest <= needed:
        raise Unusable(
            "no_trigger",
            f"the flight log shows at most {figure(highest)} m around the cut, and the trigger is above "
            f"{figure(needed)} m",
        )


def check_clock_rate(evidence):
    first, last = evidence.readings[0], evidence.readings[-1]
    drone_ns, host_ns = (last.drone_us - first.drone_us) * 1000, last.t_ns - first.t_ns
    # Whole numbers, so that exactly 5 % is not pushed over the limit by rounding.
    if abs(drone_ns - host_ns) * 100 > host_ns * CLOCK_PERCENT:
        raise Unusable(
            "clock_rate",
            f"the drone's clock ran {report.clock_words(evidence.readings)}, and {CLOCK_PERCENT} % are allowed",
        )
