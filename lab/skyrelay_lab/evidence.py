"""Reads the folder of a recorded flight, and ties its two clocks and its flight log together.

Times in `_ns` are the host's monotonic clock. Times in `_us` are the drone's own clock, which
runs a little slower. Heights count up from where the drone stood before takeoff.
"""
import json
import math
import re
import stat
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from skyrelay_lab.experiment import Experiment, ExperimentError, load_experiment
from skyrelay_lab.ulog import LogError, read_topics

FILES = ("experiment.yaml", "flight.ulg", "truth.csv", "station.jsonl", "relay.csv", "events.jsonl", "setup.txt")
EVENTS = (
    "takeoff_sent",
    "takeoff_accepted",
    "trigger",
    "fault_requested",
    "fault_active",
    "exit",
    "interrupted",
    "run_complete",
)
DIRECTIONS = ("to_ground", "to_drone")
TRUTH_TOPIC = "vehicle_local_position_groundtruth"
DISARMED = 1  # PX4's arming_state
LOG_FIELDS = {
    TRUTH_TOPIC: ["timestamp", "x", "y", "z", "vz"],
    "vehicle_status": ["timestamp", "nav_state", "arming_state", "gcs_connection_lost"],
}
LARGEST_FILE = 1_000_000_000  # bytes; the longest watch gives a flight log of about 70 MB
OLDEST_START_US = 500_000
SAME_FLIGHT_M = 0.1  # both are the simulator's own position, so they agree to a fraction of a millimetre


class Unusable(Exception):
    """The evidence cannot decide anything. The detail says what is wrong with this run's."""

    def __init__(self, reason: str, detail: str):
        super().__init__(reason, detail)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Position:
    """One true position from the flight log. z and vz point down."""

    t_us: int
    x: float
    y: float
    z: float
    vz: float


@dataclass(frozen=True)
class Status:
    """What PX4 says about itself, from the flight log."""

    t_us: int
    nav_state: int
    arming_state: int
    gcs_connection_lost: bool


@dataclass(frozen=True)
class Reading:
    """One true position that was read during the flight, somewhere between two host times."""

    t_before_ns: int
    t_after_ns: int
    drone_us: int
    x: float
    y: float
    z: float
    vz: float

    @property
    def t_ns(self):
        return (self.t_before_ns + self.t_after_ns) // 2


@dataclass(frozen=True)
class Datagram:
    """One row of the relay's record. It went in, and when it was passed it went out again."""

    t_in_ns: int
    t_out_ns: int | None
    direction: str
    action: str


@dataclass
class Evidence:
    experiment: Experiment
    truth: list[Position]
    status: list[Status]
    readings: list[Reading]
    relay: list[Datagram]
    events: list[dict]
    setup: list[str]
    station: list[int]  # only when each line came, in host time


# Reading the files


def load(folder: Path) -> Evidence:
    problems = [f"{name} {problem}" for name in FILES if (problem := _unfit(folder / name))]
    if problems:
        _incomplete(", ".join(problems))
    events = _events(folder)
    experiment = read_experiment(folder)
    try:
        log = read_topics(folder / "flight.ulg", LOG_FIELDS)
    except LogError as problem:
        _incomplete(f"flight.ulg {problem}")
    return Evidence(
        experiment=experiment,
        truth=[Position(row.pop("timestamp"), **row) for row in log[TRUTH_TOPIC]],
        status=[Status(row.pop("timestamp"), **row) for row in log["vehicle_status"]],
        readings=_readings(folder),
        relay=_relay(folder),
        events=events,
        setup=_lines(folder, "setup.txt"),
        station=_station(folder),
    )


def _unfit(path):
    """Why it is no evidence, or None. Asked before reading, because reading a pipe could wait for ever."""
    try:
        found = path.lstat()
    except FileNotFoundError:
        return "is missing"
    except OSError as problem:
        return f"cannot be read: {problem.strerror}"
    if stat.S_ISLNK(found.st_mode):
        return "is a link, and what it points to may belong to another flight"
    if not stat.S_ISREG(found.st_mode):
        return "is not a file"
    return "is over 1 GB" if found.st_size > LARGEST_FILE else None


def read_experiment(folder):
    if problem := _unfit(folder / "experiment.yaml"):
        _incomplete(f"experiment.yaml {problem}")
    try:
        return load_experiment(folder / "experiment.yaml")
    except ExperimentError as problem:
        _incomplete(f"experiment.yaml cannot be used: {problem}")


def readable_events(folder):
    """Every line of events.jsonl that is an object by itself, however broken the rest is.

    A crash must not go unseen because the run that crashed also left a damaged record.
    """
    path = folder / "events.jsonl"
    try:
        lines = [] if _unfit(path) else path.read_bytes().split(b"\n")
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            found.append(_json_object(line.decode("utf-8")))
        except ValueError:
            continue
    return found


def is_time(value):
    # Python counts true as 1. The upper limit is 31 years, and keeps later sums in range.
    return type(value) is int and 0 <= value < 10**18


def _events(folder):
    events = []
    for where, line in _numbered(folder, "events.jsonl"):
        event = _object_with_time(where, line)
        name = event.get("event")
        if not isinstance(name, str):
            _incomplete(f"{where}: an event with no name")
        if name not in EVENTS:
            _incomplete(f"{where}: unknown event {shown(name)}")
        if name == "exit":
            if not isinstance(event.get("process"), str):
                _incomplete(f"{where}: an exit whose process is not a name")
            if type(event.get("code")) is not int:
                _incomplete(f"{where}: an exit whose code is not a whole number")
            if type(event.get("planned")) is not bool:
                _incomplete(f"{where}: an exit whose planned is neither true nor false")
        events.append(event)
    return events


def _station(folder):
    times = [_object_with_time(where, line)["t_ns"] for where, line in _numbered(folder, "station.jsonl")]
    for number in range(1, len(times)):
        if times[number] < times[number - 1]:
            _incomplete(f"station.jsonl line {number + 1}: goes back in time")
    return times


def _readings(folder):
    readings = []
    for where, cells in _table(folder, "truth.csv", "t_before_ns,t_after_ns,drone_us,x,y,z,vz"):
        whole = [_whole(where, cell) for cell in cells[:3]]
        reading = Reading(*whole, *(_decimal(where, cell) for cell in cells[3:]))
        if reading.t_after_ns < reading.t_before_ns:
            _incomplete(f"{where}: goes back in time within one reading")
        if readings and reading.t_before_ns < readings[-1].t_after_ns:
            _incomplete(f"{where}: goes back in time, to before the last reading was over")
        readings.append(reading)
    return readings


def _relay(folder):
    rows = []
    for where, cells in _table(folder, "relay.csv", "t_in_ns,t_out_ns,direction,action,bytes,messages,pose_boot_ms"):
        t_in, t_out, direction, action, size, messages, pose = cells
        for cell in [size, messages, *filter(None, [pose])]:
            _whole(where, cell)
        row = Datagram(_whole(where, t_in), _whole(where, t_out) if t_out else None, direction, action)
        if direction not in DIRECTIONS:
            _incomplete(f"{where}: unknown direction {shown(direction)}")
        if action != ("dropped" if row.t_out_ns is None else "passed"):
            _incomplete(f"{where}: {shown(action)} does not fit its t_out_ns {shown(t_out)}")
        if (rows and row.t_in_ns < rows[-1].t_in_ns) or (row.t_out_ns is not None and row.t_out_ns < row.t_in_ns):
            _incomplete(f"{where}: goes back in time")
        rows.append(row)
    return rows


def _table(folder, name, header):
    lines = _numbered(folder, name)
    where, first = next(lines, (f"{name} line 1", ""))
    if first != header:
        _incomplete(f"{where}: must be {header}")
    for where, line in lines:
        cells = line.split(",")
        if len(cells) != header.count(",") + 1:
            _incomplete(f"{where}: has {len(cells)} values")
        yield where, cells


def _numbered(folder, name):
    for number, line in enumerate(_lines(folder, name), start=1):
        yield f"{name} line {number}", line


def _lines(folder, name):
    try:
        text = (folder / name).read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        _incomplete(f"{name} is not UTF-8 text")
    except OSError as problem:
        _incomplete(f"{name} cannot be read: {problem.strerror}")
    *lines, rest = text.split("\n")
    if rest:
        _incomplete(f"{name} stops in the middle of line {len(lines) + 1}")
    return lines


def _object_with_time(where, line):
    try:
        found = _json_object(line)
    except ValueError:
        _incomplete(f"{where}: is not a JSON object")
    if not is_time(found.get("t_ns")):
        _incomplete(f"{where}: t_ns is not a whole number of nanoseconds")
    return found


def _json_object(text):
    def refuse(constant):  # Python reads NaN and Infinity, which are no JSON
        raise ValueError(constant)

    try:
        found = json.loads(text, parse_constant=refuse)
    except RecursionError as problem:
        raise ValueError("nested too deeply") from problem
    if not isinstance(found, dict):
        raise ValueError("not an object")
    return found


def _whole(where, text):
    # Not int() alone, which also takes 1_000 and " 7".
    if not re.fullmatch("[0-9]{1,18}", text):
        _incomplete(f"{where}: {shown(text)} is not a whole number in plain digits")
    return int(text)


def _decimal(where, text):
    if not re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", text) or not math.isfinite(float(text)):
        _incomplete(f"{where}: {shown(text)} is not a number in plain digits")
    return float(text)


def shown(text):
    """Text from a file, as short as a message can bear."""
    return repr(text if len(text) <= 40 else text[:40] + "...")


def _incomplete(detail) -> NoReturn:
    raise Unusable("recording_incomplete", detail)


# What the files say together


def first_ns(evidence, name):
    """When the first event of that name was, or None."""
    return next((event["t_ns"] for event in evidence.events if event["event"] == name), None)


def watch_end_ns(evidence):
    return first_ns(evidence, "fault_active") + round(evidence.experiment.watch_for_s * 1e9)


class Clock:
    """Turns host time into the drone's time, on straight lines between the readings."""

    def __init__(self, readings):
        self.readings = readings
        self.times = [reading.t_ns for reading in readings]
        if not readings or self.times[0] == self.times[-1]:
            raise Unusable("truth_gap", f"truth.csv has {len(readings)} readings, too few to compare the clocks")

    @property
    def rate(self):
        """Seconds on the drone's clock for each second on the host's."""
        first, last = self.readings[0], self.readings[-1]
        return (last.drone_us - first.drone_us) * 1000 / (last.t_ns - first.t_ns)

    def drone_us(self, t_ns):
        after = bisect_right(self.times, t_ns)
        if 0 < after < len(self.readings):
            a, b = self.readings[after - 1], self.readings[after]
            return a.drone_us + round((t_ns - a.t_ns) * (b.drone_us - a.drone_us) / (b.t_ns - a.t_ns))
        # Outside the readings, the drone's time goes on at the overall rate.
        near = self.readings[0 if after == 0 else -1]
        return near.drone_us + round((t_ns - near.t_ns) * self.rate / 1000)


def fault_us(evidence):
    return Clock(evidence.readings).drone_us(first_ns(evidence, "fault_active"))


def in_force(rows, t_us):
    """The last row at or before that time, or None."""
    count = bisect_right(rows, t_us, key=lambda row: row.t_us)
    return rows[count - 1] if count else None


def height(start, position):
    return start.z - position.z


def start_of(evidence):
    """Where the drone stood before the first takeoff was sent."""
    takeoff_us = Clock(evidence.readings).drone_us(first_ns(evidence, "takeoff_sent"))
    start, status = in_force(evidence.truth, takeoff_us), in_force(evidence.status, takeoff_us)
    if not start or not status:
        _incomplete("flight.ulg begins after the first takeoff was sent, so the start is not known")
    age_us = takeoff_us - start.t_us
    if age_us > OLDEST_START_US:
        _incomplete(f"flight.ulg has no position for {seconds(age_us)} s before the first takeoff was sent")
    if status.arming_state != DISARMED:
        _incomplete("PX4 was already armed when the first takeoff on record was sent, so the start is not known")
    return start


def check_flight_log(evidence):
    """Nothing may be read from the log before it is known to be sound and from this flight."""
    for topic, rows in ((TRUTH_TOPIC, evidence.truth), ("vehicle_status", evidence.status)):
        if not rows:
            what = "true position" if topic == TRUTH_TOPIC else topic
            _incomplete(f"flight.ulg has no {what}")
        # Searching by time needs the times in order.
        for before, after in zip(rows, rows[1:]):
            if after.t_us < before.t_us:
                raise Unusable("truth_gap", f"{topic} goes back in time at {seconds(before.t_us)} s in flight.ulg")
    for row in evidence.truth:
        for name in ("x", "y", "z", "vz"):
            if not math.isfinite(getattr(row, name)):
                raise Unusable("truth_gap", f"{name} is {getattr(row, name)} at {seconds(row.t_us)} s in flight.ulg")
    _check_same_flight(evidence)
    fault = fault_us(evidence)
    begins_us, ends_us = max(evidence.truth[0].t_us, evidence.status[0].t_us), evidence.truth[-1].t_us
    if not begins_us <= fault <= ends_us:
        _incomplete(
            f"flight.ulg covers {seconds(begins_us)} to {seconds(ends_us)} s, and the cut was at {seconds(fault)} s"
        )
    start_of(evidence)


def around(rows, t_us):
    """The rows just before and just after a time inside the log, which are the same one on a hit."""
    return in_force(rows, t_us), rows[bisect_left(rows, t_us, key=lambda row: row.t_us)]


def _check_same_flight(evidence):
    for reading in evidence.readings:
        if not evidence.truth[0].t_us <= reading.drone_us <= evidence.truth[-1].t_us:
            continue
        before, after = around(evidence.truth, reading.drone_us)
        for axis in "xyz":
            # Anywhere between the two is fine: at an impact the drone is not halfway in the middle.
            read, *log = (getattr(row, axis) for row in (reading, before, after))
            if not min(log) - SAME_FLIGHT_M <= read <= max(log) + SAME_FLIGHT_M:
                _incomplete(
                    f"flight.ulg is from another flight: at {seconds(reading.drone_us)} s its {axis} is "
                    f"{figure(log[0])}, and truth.csv says {figure(read)}"
                )


def figure(value):
    """Three places at most, which is millimetres and milliseconds."""
    return f"{round(value, 3) + 0.0:.10g}"


def seconds(us):
    return figure(us / 1e6)
