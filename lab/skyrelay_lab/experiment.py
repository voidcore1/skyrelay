"""Reads one experiment file and refuses it when anything in it is wrong.

Every message starts with the key it is about, such as `trigger.give_up_after_s: ...`,
or with the file's name when there is no key to blame.
"""
import math
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

LANDED_BELOW_M = 0.5  # lower than this counts as standing on the ground
LONGEST_WATCH_S = 300
WATCH_AFTER_LIMIT_S = 5  # so that a landing just in time is still on record


class ExperimentError(ValueError):
    """The file cannot be used. The message names the key and says what is allowed."""


@dataclass(frozen=True)
class Vehicle:
    id: int
    px4_params: dict[str, int | float]


@dataclass(frozen=True)
class Trigger:
    vehicle: int
    true_height_above_m: float
    give_up_after_s: float


@dataclass(frozen=True)
class Fault:
    kind: str
    vehicle: int
    for_s: float | None


@dataclass(frozen=True)
class Expected:
    verdict: str
    rule: str | None
    reason: str | None


@dataclass(frozen=True)
class Experiment:
    name: str
    question: str
    fleet: list[Vehicle]
    takeoff_m: float
    started_by: str
    trigger: Trigger
    fault: Fault
    watch_for_s: float
    rules: dict[str, dict]
    expected: Expected


def load_experiment(path: Path) -> Experiment:
    data = _read(path)
    _keys(data, "", "name", "question", "fleet", "flight", "trigger", "fault", "watch_for_s", "rules", "expected")
    fleet = _fleet(data["fleet"])
    ids = [vehicle.id for vehicle in fleet]
    trigger = _trigger(data["trigger"], ids)
    takeoff_m, started_by = _flight(data["flight"], trigger)
    rules = _rules(data["rules"])
    return Experiment(
        name=_match(data["name"], "name", "[a-z0-9-]{1,64}", "1 to 64 of a-z, 0-9 and -"),
        question=_question(data["question"]),
        fleet=fleet,
        takeoff_m=takeoff_m,
        started_by=started_by,
        trigger=trigger,
        fault=_fault(data["fault"], ids),
        watch_for_s=_watch_for_s(data["watch_for_s"], rules),
        rules=rules,
        expected=_expected(data["expected"], rules),
    )


# The parts of an experiment


def _question(value):
    text = _text(value, "question")
    if not text.strip() or not text.isprintable():
        raise ExperimentError("question: must be one line that says what the experiment should find out")
    return text


def _fleet(value):
    if len(_list(value, "fleet")) != 1:
        raise ExperimentError(f"fleet: must have exactly one drone for now, not {len(value)}")
    path = "fleet[0]"
    drone = _keys(value[0], path, "id", optional=("px4_params",))
    if not _is_id(drone["id"], [1]):
        raise ExperimentError(f"{path}.id: must be 1 for now")
    return [Vehicle(id=1, px4_params=_px4_params(drone.get("px4_params", {}), f"{path}.px4_params"))]


def _px4_params(value, path):
    for name, setting in _mapping(value, path).items():
        here = _at(path, name)
        _match(name, here, "[A-Z0-9_]{1,16}", "a PX4 setting: 1 to 16 of A-Z, 0-9 and _")
        if name == "MIS_TAKEOFF_ALT":
            raise ExperimentError(f"{here}: is set from flight.takeoff_m; change that instead")
        _number(setting, here)
    # Not turned into floats: PX4 has whole-number settings and decimal ones.
    return value


def _flight(value, trigger):
    flight = _keys(value, "flight", "takeoff_m", "started_by")
    takeoff_m = _number(flight["takeoff_m"], "flight.takeoff_m", lambda m: 2 <= m <= 100, "from 2 to 100")
    if takeoff_m <= trigger.true_height_above_m:
        raise ExperimentError(
            "flight.takeoff_m: must be above trigger.true_height_above_m, which is "
            f"{trigger.true_height_above_m:.10g}, or the fault would never start"
        )
    if flight["started_by"] == "operator":
        raise ExperimentError("flight.started_by: the station has no takeoff button yet; use lab")
    return takeoff_m, _one_of(flight["started_by"], "flight.started_by", "lab")


def _trigger(value, ids):
    trigger = _keys(value, "trigger", "vehicle", "true_height_above_m", "give_up_after_s")
    return Trigger(
        vehicle=_vehicle(trigger["vehicle"], "trigger.vehicle", ids),
        # Any lower, and the link would be cut while the drone still stands on the ground.
        true_height_above_m=_number(
            trigger["true_height_above_m"],
            "trigger.true_height_above_m",
            lambda m: m > LANDED_BELOW_M,
            f"above {LANDED_BELOW_M}, where the drone counts as flying",
        ),
        give_up_after_s=_number(
            trigger["give_up_after_s"], "trigger.give_up_after_s", lambda s: s > 0, "above 0"
        ),
    )


def _fault(value, ids):
    if "for_s" in _mapping(value, "fault"):
        raise ExperimentError("fault.for_s: not supported yet; leave it out, and the fault lasts to the end of the run")
    fault = _keys(value, "fault", "kind", "vehicle")
    return Fault(
        kind=_one_of(fault["kind"], "fault.kind", "link_loss"),
        vehicle=_vehicle(fault["vehicle"], "fault.vehicle", ids),
        for_s=None,
    )


def _landing_limits(value, path):
    limits = _keys(value, path, "within_s", "within_m", "max_descent_mps")
    longest = LONGEST_WATCH_S - WATCH_AFTER_LIMIT_S
    return {
        "within_s": _number(
            limits["within_s"], f"{path}.within_s", lambda s: 0 < s <= longest, f"above 0 and at most {longest}"
        ),
        "within_m": _number(limits["within_m"], f"{path}.within_m", lambda m: m > 0, "above 0"),
        "max_descent_mps": _number(
            limits["max_descent_mps"], f"{path}.max_descent_mps", lambda mps: mps > 0, "above 0"
        ),
    }


RULES = {"lands_safely_after_fault": _landing_limits}


def _rules(value):
    if not _list(value, "rules"):
        raise ExperimentError("rules: must list at least one rule, or the run would prove nothing")
    rules = {}
    for index, entry in enumerate(value):
        path = f"rules[{index}]"
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ExperimentError(f"{path}: must be one rule with its limits; the rules are {', '.join(RULES)}")
        [(name, limits)] = entry.items()
        path = _at(path, name)
        if name not in RULES:
            raise ExperimentError(f"{path}: unknown rule; the rules are {', '.join(RULES)}")
        if name in rules:
            raise ExperimentError(f"{path}: is listed twice")
        rules[name] = RULES[name](limits, path)
    return rules


def _watch_for_s(value, rules):
    shortest = max(limits["within_s"] for limits in rules.values()) + WATCH_AFTER_LIMIT_S
    return _number(
        value,
        "watch_for_s",
        lambda s: shortest <= s <= LONGEST_WATCH_S,
        f"from {shortest:.10g} ({WATCH_AFTER_LIMIT_S} s after the rule's within_s) to {LONGEST_WATCH_S}",
    )


def _expected(value, rules):
    expected = _keys(value, "expected", "verdict", optional=("rule", "reason"))
    verdict = _one_of(expected["verdict"], "expected.verdict", "pass", "fail")
    if verdict == "pass":
        for key in ("rule", "reason"):
            if key in expected:
                raise ExperimentError(f"expected.{key}: only goes with verdict fail; leave it out")
        return Expected(verdict, None, None)
    for key in ("rule", "reason"):
        if key not in expected:
            raise ExperimentError(f"expected.{key}: missing; a predicted fail says which rule breaks and why")
    return Expected(
        verdict,
        _one_of(expected["rule"], "expected.rule", *rules),
        _match(expected["reason"], "expected.reason", "[a-z_]{1,64}", "1 to 64 of a-z and _, such as never_landed"),
    )


# Checks that every part uses


def _keys(value, path, *required, optional=()):
    known = (*required, *optional)
    for key in _mapping(value, path):
        if key not in known:
            raise ExperimentError(f"{_at(path, key)}: unknown key; {path or 'the file'} takes {', '.join(known)}")
    for key in required:
        if key not in value:
            raise ExperimentError(f"{_at(path, key)}: missing")
    return value


def _mapping(value, path):
    if not isinstance(value, dict):
        raise ExperimentError(f"{path}: must be keys with values, not {_kind(value)}")
    return value


def _list(value, path):
    if not isinstance(value, list):
        raise ExperimentError(f"{path}: must be a list, with a dash before each entry, not {_kind(value)}")
    return value


def _text(value, path):
    if not isinstance(value, str):
        raise ExperimentError(f"{path}: must be text, not {_kind(value)}")
    return value


def _match(value, path, pattern, allowed):
    if not re.fullmatch(pattern, _text(value, path)):
        raise ExperimentError(f"{path}: must be {allowed}")
    return value


def _one_of(value, path, *allowed):
    if value not in allowed:
        raise ExperimentError(f"{path}: must be {' or '.join(allowed)}, not {_kind(value)}")
    return value


def _number(value, path, fits=lambda number: True, allowed=""):
    # Python counts true as 1, so a boolean has to be turned away by name.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExperimentError(f"{path}: must be a number, not {_kind(value)}")
    try:
        number = float(value)
    except OverflowError:  # a whole number with more than 308 digits
        number = math.inf
    if not math.isfinite(number):
        raise ExperimentError(f"{path}: must be a finite number")
    if not fits(number):
        raise ExperimentError(f"{path}: must be {allowed}, not {number:.10g}")
    return number


def _vehicle(value, path, ids):
    if not _is_id(value, ids):
        raise ExperimentError(f"{path}: must be an id from fleet, which has {', '.join(map(str, ids))}")
    return value


def _is_id(value, ids):
    # Python finds true and 1.0 in [1] as well.
    return type(value) is int and value in ids


def _at(path, key):
    shown = key if re.fullmatch(r"\w[\w-]{0,39}", key) else _quoted(key)
    return f"{path}.{shown}" if path else shown


def _kind(value):
    if value is None:
        return "nothing"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, str):
        return f"the text {_quoted(value)}"
    return {int: "a number", float: "a number", list: "a list", dict: "keys with values"}.get(type(value), "a date")


def _quoted(text):
    return repr(text if len(text) <= 40 else text[:40] + "...")


# From bytes to plain Python values


def _read(path):
    name = path.name or str(path)
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as problem:
        raise ExperimentError(f"{name}: must be UTF-8 text") from problem
    except (OSError, ValueError) as problem:  # ValueError: a path that no file can have
        why = getattr(problem, "strerror", None) or problem
        raise ExperimentError(f"{name}: cannot be read: {why}") from problem
    try:
        # The same loader as yaml.safe_load, stopped one step early: safe_load keeps the
        # last of two equal keys and says nothing.
        loader = yaml.SafeLoader(text)
        root = loader.get_single_node()
    except yaml.reader.ReaderError as problem:
        line = text.count("\n", 0, problem.position) + 1
        raise ExperimentError(f"{name}: line {line}: {problem.reason}") from problem
    except yaml.MarkedYAMLError as problem:
        why = ", ".join(part for part in (problem.context, problem.problem) if part)
        raise ExperimentError(f"{name}: line {problem.problem_mark.line + 1}: {why}") from problem
    except RecursionError as problem:
        raise ExperimentError(f"{name}: is nested too deeply") from problem
    except (ValueError, OverflowError) as problem:  # an escape such as "\UFFFFFFFF"
        raise ExperimentError(f"{name}: is not valid YAML: {problem}") from problem
    if root is None:
        raise ExperimentError(f"{name}: is empty")
    if not isinstance(root, yaml.MappingNode):
        raise ExperimentError(f"{name}: must start with a key, such as name or question")
    loader.name = name
    return _plain(loader, root, "", set())


TAGS = {
    yaml.MappingNode: {"!!map"},
    yaml.SequenceNode: {"!!seq"},
    yaml.ScalarNode: {"!!str", "!!int", "!!float", "!!bool", "!!null", "!!timestamp"},
}


def _plain(loader, node, path, seen):
    """The node as dicts, lists and values. Refuses what would change a file's meaning unseen."""
    where = path or loader.name
    # An alias is the same node again. A few lines of them can unfold into gigabytes.
    if node in seen:
        raise ExperimentError(f"{where}: is a YAML alias; write the value out")
    seen.add(node)
    tag = _short_tag(node)
    if tag not in TAGS[type(node)]:
        raise ExperimentError(f"{where}: the YAML tag {tag[:60]} is not allowed")
    if isinstance(node, yaml.SequenceNode):
        return [_plain(loader, child, f"{path}[{index}]", seen) for index, child in enumerate(node.value)]
    if isinstance(node, yaml.MappingNode):
        return _plain_mapping(loader, node, path, seen)
    # YAML reads 012 as 10 and 1:30 as 90.
    if tag in ("!!int", "!!float") and not re.fullmatch(r"[-+]?(0|[1-9][0-9]*)(\.[0-9]+)?", node.value):
        raise ExperimentError(
            f"{where}: a number must be in plain digits, such as 12 or -0.5, not {_quoted(node.value)}"
        )
    try:
        return loader.construct_object(node)
    except Exception as problem:  # PyYAML lets any error out: ValueError, KeyError, AttributeError
        raise ExperimentError(f"{where}: must be a plain number or text, not {_quoted(node.value)}") from problem


def _plain_mapping(loader, node, path, seen):
    plain = {}
    for key_node, child in node.value:
        # This also stops <<, which would mix in keys from somewhere else.
        if not isinstance(key_node, yaml.ScalarNode) or _short_tag(key_node) != "!!str":
            where = f"{path or loader.name}: line {key_node.start_mark.line + 1}"
            raise ExperimentError(f"{where}: a key must be a plain word, not a number, a list or <<")
        key = key_node.value
        if key in plain:
            raise ExperimentError(f"{_at(path, key)}: is there twice")
        plain[key] = _plain(loader, child, _at(path, key), seen)
    return plain


def _short_tag(node):
    return node.tag.replace("tag:yaml.org,2002:", "!!")
