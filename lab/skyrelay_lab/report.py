"""Writes what a judged flight showed: verdict.json for programs and report.md for people."""
import json
import math
import os
import re
import secrets
from dataclasses import asdict

from skyrelay_lab.evidence import (
    DIRECTIONS,
    DISARMED,
    Clock,
    Unusable,
    check_flight_log,
    figure,
    first_ns,
    height,
    in_force,
    seconds,
)
from skyrelay_lab.experiment import LANDED_BELOW_M
from skyrelay_lab.rules import HOLD, ON_THE_GROUND_US, REASONS, TAKEOFF, ended_in_the_air, measure

WRITTEN = ("report.md", "verdict.json")  # in this order, so that a new verdict never lacks its report
ENOUGH_FOR_P99 = 100


def write(folder, verdict, experiment, evidence, events):
    texts = [_report(verdict, experiment, evidence, events), _verdict_json(verdict)]
    written = []
    try:
        for name, text in zip(WRITTEN, texts):
            new = folder / f".{name}.{secrets.token_hex(4)}"
            written.append(new)
            # "x" never follows a link or opens a file that is there.
            with open(new, "x", encoding="utf-8") as file:
                file.write(text)
        for name, new in zip(WRITTEN, written):
            os.replace(new, folder / name)
    finally:
        for new in written:
            new.unlink(missing_ok=True)


def _verdict_json(verdict):
    def rounded(value):
        if isinstance(value, dict):
            return {key: rounded(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rounded(item) for item in value]
        return round(value, 3) + 0.0 if isinstance(value, float) else value

    return json.dumps(rounded(asdict(verdict)), allow_nan=False) + "\n"


def _report(verdict, experiment, evidence, events):
    name = experiment.name if experiment else "A flight whose experiment cannot be read"
    sections = [f"# {name}: {verdict.verdict}"]
    if experiment:
        sections.append(f"> {plain(experiment.question)}")
    reason = f" ({plain(verdict.reason)})" if verdict.reason else ""
    sections.append(f"**{verdict.verdict}**{reason}: {plain(verdict.detail)}.")
    if experiment:
        sections.append(_prediction(verdict, experiment.expected))
    sections += [_rule(result, experiment.rules[result.rule], evidence) for result in verdict.rules]
    if not evidence:
        sections.append("The record as a whole could not be read, so there are no numbers of this flight.")
    else:
        if not verdict.rules:
            sections.append("No rule was judged. What follows is what the files still say, and it decides nothing.")
        sections += [_timeline(evidence), _relay(evidence), _clock(evidence)]
    ends = [_end(event) for event in events if event.get("event") == "exit" and _is_odd(event)]
    if ends:
        sections.append("\n".join(["## Processes", "", *ends]))
    if evidence:
        sections.append("\n".join(["## Setup", "", *(f"    {one_line(line)}" for line in evidence.setup)]))
    return "\n\n".join(sections) + "\n"


def _prediction(verdict, expected):
    if expected.verdict == "pass":
        predicted = "PASS"
    else:
        predicted = f"FAIL, because {plain(expected.rule)} breaks with {plain(expected.reason)}"
    if verdict.verdict == "INVALID":
        outcome = "This run says nothing about that"
    else:
        outcome = "That is what happened" if verdict.as_expected else "That is not what happened"
    lines = [f"Predicted: {predicted}. {outcome}."]
    known = REASONS.get(expected.rule, ())
    if expected.reason and expected.reason not in known:
        lines.append(f"The rule has no such reason. It can only break with {plain(', '.join(known))}.")
    return " ".join(lines)


def _rule(result, limits, evidence):
    shown_numbers = [
        ("landed_after_s", "landed after", "s", "within_s"),
        ("distance_m", "distance from the start", "m", "within_m"),
        ("max_descent_mps", "fastest descent in the flight log", "m/s", "max_descent_mps"),
        ("height_at_limit_m", f"height after {figure(limits['within_s'])} s", "m", None),
    ]
    end = "held" if result.held else f"broken, {plain(result.reason)}"
    lines = [f"## {plain(result.rule)}: {end}", ""]
    for name, words, unit, limit in shown_numbers:
        if name in result.numbers:
            allowed = f" (allowed: {figure(limits[limit])} {unit})" if limit else ""
            lines.append(f"- {words}: {figure(result.numbers[name])} {unit}{allowed}")
        elif name == "landed_after_s":
            lines.append(f"- landed after: not seen (allowed: {figure(limits['within_s'])} s)")
    cut_short = ended_in_the_air(evidence, measure(evidence, limits), result.numbers["max_descent_mps"])
    if cut_short:
        lines.append(f"- {cut_short}")
    lines.append(f"- put to the test for {figure(result.tested_s)} s")
    return "\n".join(lines)


def _timeline(evidence):
    try:
        if first_ns(evidence, "fault_active") is None or first_ns(evidence, "takeoff_sent") is None:
            raise Unusable("no_trigger", "the takeoff or the cut is not on record")
        check_flight_log(evidence)
        descent = measure(evidence, next(iter(evidence.experiment.rules.values())))
    except Unusable as problem:
        return f"No timeline: {plain(problem.detail)}."
    status = evidence.status
    at_the_cut = status.index(in_force(status, descent.fault_us))

    def first(fits):
        """The first row that fits from the cut on. If it was so at the cut already, when that began."""
        at = next((at for at in range(at_the_cut, len(status)) if fits(status[at])), None)
        if at is None:
            return None
        while at > 0 and fits(status[at - 1]):
            at -= 1
        return status[at]

    left = first(lambda row: row.nav_state not in (TAKEOFF, HOLD))
    noticed = first(lambda row: row.gcs_connection_lost)
    disarmed = first(lambda row: row.arming_state == DISARMED)
    trigger_ns = first_ns(evidence, "trigger")
    moments = [
        ("trigger", None if trigger_ns is None else Clock(evidence.readings).drone_us(trigger_ns)),
        ("link cut", descent.fault_us),
        ("PX4 called the link lost", noticed and noticed.t_us),
        (f"left hover for nav\\_state {left.nav_state}" if left else "left hover", left and left.t_us),
        (f"came below {LANDED_BELOW_M} m for the last time", descent.touchdown_us),
        ("disarmed", disarmed and disarmed.t_us),
        (f"landed, after {seconds(ON_THE_GROUND_US)} s below {LANDED_BELOW_M} m and disarmed", descent.landed_us),
    ]
    if descent.earlier_landing_us is not None:
        moments.append(("landed for the first time, and went up again later", descent.earlier_landing_us))
    lines = ["## Timeline", "", "Seconds from the cut, on the drone's clock.", ""]
    for what, t_us in sorted((m for m in moments if m[1] is not None), key=lambda moment: moment[1]):
        place = in_force(evidence.truth, t_us)  # None when a broken record puts it before the log
        up = f", {figure(height(descent.start, place))} m up" if place else ""
        lines.append(f"- {_signed(t_us - descent.fault_us)} s: {what}{up}")
    log_end = f"which ends {descent.after_cut(descent.log_end_us)} s after the cut"
    lines += [f"- not seen in the flight log, {log_end}: {what}" for what, t_us in moments if t_us is None]
    return "\n".join(lines)


def _signed(us):
    return seconds(us).replace("-", "−")


def _relay(evidence):
    cut_ns = first_ns(evidence, "fault_active")
    lines = ["## Relay", ""]
    for direction in DIRECTIONS:
        rows = [row for row in evidence.relay if row.direction == direction]
        before = [row for row in rows if cut_ns is None or row.t_in_ns < cut_ns]
        held_up = sorted(row.t_out_ns - row.t_in_ns for row in before if row.action == "passed")
        failed = len(before) - len(held_up)
        when = "before the cut" if cut_ns is not None else "without a cut"
        line = f"- {plain(direction)}: {len(held_up)} datagrams passed {when}"
        if len(held_up) >= ENOUGH_FOR_P99:
            slowest = held_up[math.ceil(len(held_up) * 0.99) - 1]
            line += f", 99 % of them within {figure(slowest / 1e6)} ms"
        elif held_up:
            line += f", the slowest in {figure(held_up[-1] / 1e6)} ms"
        if failed:
            line += f"; {failed} could not be sent"
        if cut_ns is not None:
            line += f"; {sum(row.action == 'dropped' for row in rows) - failed} dropped after it"
        lines.append(line)
    return "\n".join(lines)


def _clock(evidence):
    readings, cut_ns = evidence.readings, first_ns(evidence, "fault_active")
    lines = ["## Clock", "", f"- whole run: the drone's clock ran {clock_words(readings)}"]
    if cut_ns is not None:
        for when, part in [
            ("before the cut", [row for row in readings if row.t_ns < cut_ns]),
            ("after the cut", [row for row in readings if row.t_ns >= cut_ns]),
        ]:
            lines.append(f"- {when}: {clock_words(part)}")
    return "\n".join(lines)


def clock_words(readings):
    try:
        rate = Clock(readings).rate
    except Unusable as problem:
        return problem.detail
    return f"{figure(abs(1 - rate) * 100)} % {'slow' if rate < 1 else 'fast'}"


def _is_odd(event):
    return event.get("planned") is not True or event.get("code") != 0


def _end(event):
    process, code = event.get("process"), event.get("code")
    who = plain(process) if isinstance(process, str) else "something without a name"
    how = f"with code {code}" if type(code) is int else "with no code on record"
    return f"- {who} ended {how}, logged as {'planned' if event.get('planned') is True else 'not planned'}"


def one_line(text):
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def plain(text):
    """Text as it is, with nothing in it that Markdown would act on."""
    return re.sub(r"([\\`*_{}\[\]<>()#|~&!])", r"\\\1", one_line(text))
