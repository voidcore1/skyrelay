"""The rules that a flight is judged by. Each one reads the evidence and its own limits, nothing else."""
import math
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from skyrelay_lab.evidence import (
    DISARMED,
    Evidence,
    Position,
    Unusable,
    around,
    fault_us,
    figure,
    height,
    in_force,
    seconds,
    start_of,
)
from skyrelay_lab.experiment import LANDED_BELOW_M

ON_THE_GROUND_US = 2_000_000
JUMP_WINDOW_US = 500_000
WRONG_VZ_MPS = 0.5
IMPACT_GAP_US = 50_000  # PX4 logs every 20 ms, and in 50 ms a falling drone gains 0.5 m/s
# PX4's nav_state while it takes off, and while it holds its place.
TAKEOFF, HOLD = 17, 4


@dataclass
class RuleResult:
    rule: str
    held: bool
    reason: str | None
    tested_s: float
    numbers: dict[str, float]


@dataclass(frozen=True)
class Descent:
    """What the flight log shows from the cut on. Nothing here says whether that was good."""

    start: Position
    fault_us: int
    limit_us: int
    log_end_us: int
    touchdown_us: int | None  # when it came below the landing height and stayed there to the end of the log
    landed_us: int | None  # when it had stood there for 2 s and was disarmed
    earlier_landing_us: int | None  # the same for a time on the ground that did not last
    positions: list[Position]  # from the last one before the cut, for as long as its speed matters

    @property
    def in_time(self):
        return self.landed_us is not None and self.landed_us <= self.limit_us

    def after_cut(self, t_us):
        return seconds(t_us - self.fault_us)


def measure(evidence: Evidence, limits: dict) -> Descent:
    start, fault = start_of(evidence), fault_us(evidence)
    limit_us = fault + round(limits["within_s"] * 1e6)
    log_end_us = evidence.truth[-1].t_us
    stays = _stays_on_the_ground(evidence, start, fault)
    touchdown_us = landed_us = None
    if stays and height(start, evidence.truth[-1]) < LANDED_BELOW_M:
        touchdown_us, landed_us = stays.pop()
    earlier_landing_us = next((landed for _, landed in stays if landed is not None), None)
    # A landing in time ends the descent. Without one, the whole log counts.
    until_us = landed_us if landed_us is not None and landed_us <= limit_us else log_end_us
    first_us = in_force(evidence.truth, fault).t_us
    positions = [position for position in evidence.truth if first_us <= position.t_us <= until_us]
    return Descent(start, fault, limit_us, log_end_us, touchdown_us, landed_us, earlier_landing_us, positions)


def _stays_on_the_ground(evidence, start, fault):
    """Each time the drone was down: when it came down, and when it had landed or None."""
    stays = []
    was_down = False
    for position in evidence.truth:
        if position.t_us < fault:
            continue
        is_down = height(start, position) < LANDED_BELOW_M
        if is_down and not was_down:
            stays.append((position.t_us, None))
        was_down = is_down
        if not is_down or stays[-1][1] is not None:
            continue
        touchdown_us = stays[-1][0]
        stood = position.t_us - touchdown_us >= ON_THE_GROUND_US
        if stood and in_force(evidence.status, position.t_us).arming_state == DISARMED:
            stays[-1] = (touchdown_us, position.t_us)
    return stays


def lands_safely_after_fault(evidence: Evidence, limits: dict) -> RuleResult:
    descent = measure(evidence, limits)
    fastest_mps = _fastest_mps(evidence, descent, limits["max_descent_mps"])
    numbers = _numbers(evidence, descent, fastest_mps)
    reason = None
    # A fall comes first. Otherwise one could hide behind "never landed", or behind a broken record.
    if fastest_mps > limits["max_descent_mps"]:
        reason = "too_fast"
    else:
        _check_vz_fits_the_heights(descent)
        _check_vz_fits_the_readings(evidence, descent)
        _check_it_stayed_down(evidence, descent)
        if not descent.in_time:
            if descent.log_end_us < descent.limit_us:
                raise Unusable(
                    "truth_gap",
                    f"the flight log ends {descent.after_cut(descent.log_end_us)} s after the cut without "
                    f"a landing, and the limit of {figure(limits['within_s'])} s was not yet over",
                )
            reason = "never_landed"
        elif numbers["distance_m"] > limits["within_m"]:
            reason = "too_far"
    if reason is None:
        _check_a_pass_is_earned(evidence, descent)
    tested_us = min(descent.landed_us or descent.log_end_us, descent.limit_us) - descent.fault_us
    return RuleResult("lands_safely_after_fault", reason is None, reason, tested_us / 1e6, numbers)


def _fastest_mps(evidence, descent, limit_mps):
    """The largest vz. Over the limit it only counts where the height fell with it.

    One wild number is no crash. A real fall always counts, because no drone gains such a speed
    from one row to the next.
    """
    first_us, last_us = descent.positions[0].t_us, descent.positions[-1].t_us
    over, real = [], []
    for before, after in pairwise(evidence.truth):
        if first_us <= after.t_us <= last_us and after.vz > limit_mps:
            over.append(after)
            fallen_m, took_s = after.z - before.z, (after.t_us - before.t_us) / 1e6
            if fallen_m > 0 and fallen_m >= after.vz * took_s / 3:
                real.append(after.vz)
    if over and not real:
        raise Unusable(
            "truth_gap",
            f"vz says {figure(over[0].vz)} m/s {descent.after_cut(over[0].t_us)} s after the cut, "
            f"and the height did not fall like that",
        )
    return max(real or [position.vz for position in descent.positions])


def _numbers(evidence, descent, fastest_mps):
    """What is known of this flight. A number that was not seen is left out."""
    numbers = {}
    place = None
    if descent.landed_us is not None:
        numbers["landed_after_s"] = (descent.landed_us - descent.fault_us) / 1e6
        place = in_force(evidence.truth, descent.landed_us)
    elif descent.log_end_us >= descent.limit_us:
        place = in_force(evidence.truth, descent.limit_us)
    if place:
        numbers["distance_m"] = math.hypot(place.x - descent.start.x, place.y - descent.start.y)
    numbers["max_descent_mps"] = fastest_mps
    if not descent.in_time and descent.log_end_us >= descent.limit_us:
        numbers["height_at_limit_m"] = height(descent.start, in_force(evidence.truth, descent.limit_us))
    return numbers


# When no speed was over the limit: is vz to be believed?


def _check_vz_fits_the_heights(descent):
    positions = descent.positions
    begin = 0
    fallen_m = [0.0]  # what vz adds up to, from the first position to each one
    for before, after in pairwise(positions):
        fallen_m.append(fallen_m[-1] + (before.vz + after.vz) / 2 * (after.t_us - before.t_us) / 1e6)
    for end in range(1, len(positions)):
        position = positions[end]
        # The shortest stretch that ends here and is not shorter than the window.
        while position.t_us - positions[begin + 1].t_us >= JUMP_WINDOW_US:
            begin += 1
        if position.t_us - positions[begin].t_us < JUMP_WINDOW_US:
            continue
        stretch_s = (position.t_us - positions[begin].t_us) / 1e6
        by_z = (position.z - positions[begin].z) / stretch_s
        by_vz = (fallen_m[end] - fallen_m[begin]) / stretch_s
        if by_z - by_vz > WRONG_VZ_MPS:
            raise Unusable(
                "truth_gap",
                f"{descent.after_cut(position.t_us)} s after the cut the height falls at "
                f"{figure(by_z)} m/s, and vz says {figure(by_vz)} m/s",
            )


def _check_vz_fits_the_readings(evidence, descent):
    """A reading taken during the flight may have seen a fall that the log does not show."""
    last_us = descent.positions[-1].t_us
    for reading in evidence.readings:
        if not descent.fault_us <= reading.drone_us <= last_us:
            continue
        log = [position.vz for position in around(evidence.truth, reading.drone_us)]
        if not min(log) - WRONG_VZ_MPS <= reading.vz <= max(log) + WRONG_VZ_MPS:
            raise Unusable(
                "truth_gap",
                f"{descent.after_cut(reading.drone_us)} s after the cut truth.csv has a vz of "
                f"{figure(reading.vz)} m/s, and the flight log {figure(log[0])} m/s",
            )


def _check_it_stayed_down(evidence, descent):
    """The log ends soon after the landing. The readings go on, and must not show it in the air again."""
    if descent.landed_us is None:
        return
    for reading in evidence.readings:
        if reading.drone_us > descent.log_end_us and height(descent.start, reading) >= LANDED_BELOW_M:
            raise Unusable(
                "truth_gap",
                f"truth.csv has the drone {figure(height(descent.start, reading))} m up again "
                f"{descent.after_cut(reading.drone_us)} s after the cut, after the log had ended",
            )


# When every limit held


def _check_a_pass_is_earned(evidence, descent):
    """Asked last and only for a run that would pass, so none of it can hide a fall or a hover."""
    for before, after in pairwise(descent.positions):
        gap_us = after.t_us - before.t_us
        if gap_us > IMPACT_GAP_US:
            raise Unusable(
                "truth_gap",
                f"the flight log has no position for {seconds(gap_us)} s, from {descent.after_cut(before.t_us)} s "
                f"after the cut on, which is long enough to hide an impact",
            )
    for position in descent.positions:
        up_m = height(descent.start, position)
        if descent.fault_us <= position.t_us < descent.touchdown_us and up_m >= LANDED_BELOW_M:
            if in_force(evidence.status, position.t_us).arming_state == DISARMED:
                raise Unusable(
                    "truth_gap",
                    f"PX4 was disarmed {descent.after_cut(position.t_us)} s after the cut, {figure(up_m)} m up, "
                    f"and a drone without motors does not come down softly",
                )
    _check_the_cut_was_the_cause(evidence, descent)


def _check_the_cut_was_the_cause(evidence, descent):
    """PX4 must have left hover because of the lost link, and not for another reason."""
    at_the_cut = in_force(evidence.status, descent.fault_us)
    if at_the_cut.gcs_connection_lost:
        raise Unusable("other_cause", "PX4 had already lost its link when the lab cut it")
    if at_the_cut.nav_state not in (TAKEOFF, HOLD):
        raise Unusable("other_cause", f"PX4 was already in nav_state {at_the_cut.nav_state} when the lab cut the link")
    later = [row for row in evidence.status if descent.fault_us < row.t_us <= descent.touchdown_us]
    while later and later[0].nav_state in (TAKEOFF, HOLD):
        later.pop(0)
    if not later:
        raise Unusable(
            "other_cause",
            f"PX4 never left takeoff and hover before the drone was down, "
            f"{descent.after_cut(descent.touchdown_us)} s after the cut",
        )
    left = later[0]
    for row in later:
        if row.gcs_connection_lost:
            continue
        if row is left:
            why = f"PX4 went to nav_state {left.nav_state} {descent.after_cut(left.t_us)} s after the cut, "
            raise Unusable("other_cause", why + "before it noticed the lost link")
        raise Unusable(
            "other_cause",
            f"PX4 heard from the ground again {descent.after_cut(row.t_us)} s after the cut, on its way down",
        )


def describe(evidence: Evidence, result: RuleResult) -> str:
    """What the drone did, in one sentence that starts with what broke the rule."""
    limits = evidence.experiment.rules[result.rule]
    descent = measure(evidence, limits)
    known = {name: figure(value) for name, value in result.numbers.items()}
    allowed = {name: figure(value) for name, value in limits.items()}
    parts = []
    if result.reason == "too_fast":
        parts.append(f"came down at {known['max_descent_mps']} m/s where {allowed['max_descent_mps']} m/s are allowed")
        cut_short = ended_in_the_air(evidence, descent, result.numbers["max_descent_mps"])
        if cut_short:
            parts[-1] += ", the fastest in the flight log"
            parts.append(cut_short)
    if result.reason == "never_landed":
        how = "had not landed" if descent.earlier_landing_us is None else "had not landed for good"
        parts.append(f"{how}, and was {known['height_at_limit_m']} m up {allowed['within_s']} s after the cut")
    if result.reason == "too_far":
        parts.append(f"landed {known['distance_m']} m from its start where {allowed['within_m']} m are allowed")
    elif "landed_after_s" in known:
        parts.append(f"landed {known['landed_after_s']} s after the cut, {known['distance_m']} m from its start")
    elif result.reason == "too_fast" and descent.earlier_landing_us is None:
        parts.append("was not seen to stay on the ground, disarmed, for 2 s")
    if descent.earlier_landing_us is not None:
        parts.append(f"had landed after {descent.after_cut(descent.earlier_landing_us)} s and went up again")
    if result.reason == "never_landed":
        later = [row for row in evidence.status if row.t_us > descent.fault_us]
        if not any(row.gcs_connection_lost for row in [in_force(evidence.status, descent.fault_us), *later]):
            parts.append("PX4 never noticed the lost link")
    if result.reason != "too_fast":
        parts.append(f"came down at {known['max_descent_mps']} m/s at most")
    return "; ".join(parts)


def ended_in_the_air(evidence: Evidence, descent: Descent, fastest_mps: float) -> str | None:
    """Words for a log that stops before the limit with the drone in the air, or None.

    Such a log does not show how fast the drone hit the ground, only how fast it was until then.
    """
    up_m = height(descent.start, evidence.truth[-1])
    if descent.log_end_us >= descent.limit_us or up_m < LANDED_BELOW_M:
        return None
    ended_s = descent.after_cut(descent.log_end_us)
    words = f"the log ended {ended_s} s after the cut with the drone still {figure(up_m)} m up"
    live_mps = max((reading.vz for reading in evidence.readings if reading.drone_us > descent.fault_us), default=0.0)
    return f"{words}; truth.csv has {figure(live_mps)} m/s" if live_mps > fastest_mps else words


RULES: dict[str, Callable[[Evidence, dict], RuleResult]] = {"lands_safely_after_fault": lands_safely_after_fault}
REASONS = {"lands_safely_after_fault": ("too_fast", "never_landed", "too_far")}
