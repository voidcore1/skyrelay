"""Writes a small evidence folder of a flight that never happened, for testing the judge.

Unchanged, the drone climbs, loses its link at 8.4 m, comes home and lands well. Every time here
is in seconds on the drone's clock, counted from the cut.
"""
import functools
import json
import math
import struct
from pathlib import Path

START_Z = 0.3  # PX4's z on the ground is never exactly 0
START_X = 1.0
BOOT_S = -9
CUT_HOST_NS = 500_000_000_000
STEP_S = 0.05

EXPERIMENT = """\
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
EXPECT_HOVER = ("{ verdict: pass }", "{ verdict: fail, rule: lands_safely_after_fault, reason: never_landed }")

# Time and height. Between two points the drone goes in a straight line.
HOME = [(-6, 0), (0, 8.4), (1, 9.75), (16, 9.75), (25.75, 0)]
HOVER = [(-6, 0), (0, 8.4), (1, 9.75)]
DRIFT = [(-6, 0), (25, 0.7)]  # the same for the distance from the start

# Time, nav_state, arming_state, gcs_connection_lost. PX4 calls the link lost until it first hears
# from the ground, and goes back to nav_state 4 when it disarms.
GROUND = [(BOOT_S, 4, 1, True), (-7.5, 17, 1, False), (-6.5, 17, 2, False), (1, 4, 2, False)]
CAME_HOME = [*GROUND, (11.5, 4, 2, True), (16, 5, 2, True), (30, 4, 1, True)]
HOVERED = [*GROUND, (11.5, 4, 2, True)]


def us(t):
    return round((t - BOOT_S) * 1e6)


def host_ns(t, rate=0.98):
    """SkyRelay flights ran 2 to 4 % slow, so mixing up the two clocks has to show."""
    return CUT_HOST_NS + round(t * 1e9 / rate)


def steps(start, end, step):
    """From start to end, both included, without the rounding errors of adding up."""
    return [round(start + n * step, 6) for n in range(round((end - start) / step) + 1)]


def make(
    folder,
    *,
    path=HOME,
    drift=DRIFT,
    states=CAME_HOME,
    log_end=None,
    watch_s=70,
    rate=0.98,
    replace=(),
    truth=list,
    status=list,
    readings=list,
    relay=list,
    station=list,
    events=list,
    setup=list,
):
    """Writes the folder. `replace` changes the experiment, as pairs of old and new.

    The last seven take the rows of one record and give back what is written instead.
    """
    folder = Path(folder)
    folder.mkdir(exist_ok=True)
    experiment = EXPERIMENT
    for old, new in replace:
        if experiment.count(old) != 1:
            raise AssertionError(f"{old!r} is in the experiment {experiment.count(old)} times, not once")
        experiment = experiment.replace(old, new)
    (folder / "experiment.yaml").write_text(experiment)

    watched = watch_s * rate  # the watch is on the host's clock
    if log_end is None:  # PX4 ends its log 1 s after the disarm
        log_end = states[-1][0] + 1 if states[-1][2] == 1 else watched + 1
    truth_rows = list(truth([position(t, path, drift) for t in steps(BOOT_S + 0.2, log_end, STEP_S)]))
    status_rows = list(status(status_over_time(states, log_end)))
    write_log(folder / "flight.ulg", truth_rows, status_rows)

    def reading(t):
        row = position(t, path, drift)
        middle = host_ns(t, rate)
        # px4-listener prints five places.
        five = [round(row[name], 5) for name in ("x", "y", "z", "vz")]
        return [middle - 45_000_000, middle + 45_000_000, row["timestamp"], *five]

    lines = readings([reading(t) for t in steps(-8, watched + 0.3, 0.2)])
    lines = [[*row[:3], *(f"{value:.5f}" if isinstance(value, float) else value for value in row[3:])] for row in lines]
    write_csv(folder / "truth.csv", "t_before_ns,t_after_ns,drone_us,x,y,z,vz", lines)
    lines = relay(sorted(datagrams(rate, watched, "to_ground", 0.25) + datagrams(rate, watched, "to_drone", 1)))
    write_csv(folder / "relay.csv", "t_in_ns,t_out_ns,direction,action,bytes,messages,pose_boot_ms", lines)
    lines = station([{"t_ns": host_ns(t, rate), "frame": "pong"} for t in range(-8, math.ceil(watched) + 1)])
    write_json(folder / "station.jsonl", lines)
    write_json(folder / "events.jsonl", events(log_of_events(rate, watched)))
    lines = setup(
        [
            "commit: 0123456789abcdef",
            "param NAV_DLL_ACT: asked 2, read 2",
            "param MIS_TAKEOFF_ALT: asked 10.0, read 10.0000",
        ]
    )
    (folder / "setup.txt").write_text("".join(line + "\n" for line in lines))
    return folder


# What happened in the air


def between(points, t):
    """The value and the slope at t on the straight lines between the points."""
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if t0 < t <= t1:
            slope = (v1 - v0) / (t1 - t0)
            return v0 + (t - t0) * slope, slope
    return points[0 if t <= points[0][0] else -1][1], 0.0


def position(t, path, drift):
    height, climb = between(path, t)
    # A flying drone is never in the same place twice, and one on the ground always is.
    sway = 0.01 * math.sin(40 * t) if height > 0 else 0.0
    away = between(drift, t)[0]
    return {
        "timestamp": us(t),
        "x": START_X + 0.6 * away - 0.8 * sway,  # a little in both directions, so that neither can be forgotten
        "y": 0.8 * away + 0.6 * sway,
        "z": START_Z - height,
        "vz": -climb,
    }


def status_over_time(states, log_end):
    """A row at every change, and one every 0.5 s."""
    changes = [state for state in states if state[0] <= log_end]
    rows = []
    for t in sorted({*steps(BOOT_S, log_end, 0.5), *(state[0] for state in changes)}):
        [_, nav_state, arming_state, lost] = [state for state in changes if state[0] <= t][-1]
        rows.append(
            {"timestamp": us(t), "nav_state": nav_state, "arming_state": arming_state, "gcs_connection_lost": lost}
        )
    return rows


def datagrams(rate, watched, direction, every):
    rows = []
    for t in steps(-8, watched + 1, every):
        t_in = host_ns(t, rate) + 1000
        cut = t_in > CUT_HOST_NS
        t_out = "" if cut else t_in + 200_000
        rows.append([t_in, t_out, direction, "dropped" if cut else "passed", 56, 1, ""])
    return rows


def log_of_events(rate, watched):
    def event(t, name, **more):
        return {"t_ns": host_ns(t, rate), "event": name, **more}

    stopped = [
        event(watched + 0.5 + n / 10, "exit", process=name, code=0, planned=True)
        for n, name in enumerate(("px4", "relay", "recorder", "bridge", "gateway"))
    ]
    return [
        event(-7, "takeoff_sent"),
        event(-6.45, "takeoff_sent"),  # a second try, on its way while PX4 armed
        event(-6.4, "takeoff_accepted"),
        event(-0.1, "trigger"),
        event(-0.01, "fault_requested"),
        event(0, "fault_active"),
        *stopped,
        event(watched + 1.5, "run_complete"),
    ]


def write_csv(path, header, rows):
    path.write_text("".join(",".join(map(str, row)) + "\n" for row in [[header], *rows]))


def write_json(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


# The flight log. The two formats are copied from a log of the simulator's PX4.

STATUS = (
    "vehicle_status:uint64_t timestamp;uint64_t armed_time;uint64_t takeoff_time;uint64_t nav_state_timestamp;"
    "uint32_t valid_nav_states_mask;uint32_t can_set_nav_states_mask;uint16_t failure_detector_status;"
    "uint8_t arming_state;uint8_t latest_arming_reason;uint8_t latest_disarming_reason;"
    "uint8_t nav_state_user_intention;uint8_t nav_state;uint8_t executor_in_charge;uint8_t hil_state;"
    "uint8_t vehicle_type;bool failsafe;bool failsafe_and_user_took_over;uint8_t failsafe_defer_state;"
    "bool gcs_connection_lost;uint8_t gcs_connection_lost_counter;bool high_latency_data_link_lost;bool is_vtol;"
    "bool is_vtol_tailsitter;bool in_transition_mode;bool in_transition_to_fw;uint8_t system_type;uint8_t system_id;"
    "uint8_t component_id;bool safety_button_available;bool safety_off;bool power_input_valid;bool usb_connected;"
    "bool open_drone_id_system_present;bool open_drone_id_system_healthy;bool parachute_system_present;"
    "bool parachute_system_healthy;bool rc_calibration_in_progress;bool calibration_enabled;"
    "bool pre_flight_checks_pass;uint8_t[6] _padding0;"
)
TRUTH = (
    "vehicle_local_position_groundtruth:uint64_t timestamp;uint64_t timestamp_sample;uint64_t ref_timestamp;"
    "double ref_lat;double ref_lon;float x;float y;float z;float[2] delta_xy;float delta_z;float vx;float vy;float vz;"
    "float z_deriv;float[2] delta_vxy;float delta_vz;float ax;float ay;float az;float heading;float heading_var;"
    "float unaided_heading;float delta_heading;float tilt_var;float ref_alt;float dist_bottom;float dist_bottom_var;"
    "float delta_dist_bottom;float eph;float epv;float evh;float evv;float vxy_max;float vz_max;float hagl_min;"
    "float hagl_max_z;float hagl_max_xy;bool xy_valid;bool z_valid;bool v_xy_valid;bool v_z_valid;"
    "uint8_t xy_reset_counter;uint8_t z_reset_counter;uint8_t vxy_reset_counter;uint8_t vz_reset_counter;"
    "uint8_t heading_reset_counter;bool heading_good_for_control;bool xy_global;bool z_global;bool dist_bottom_valid;"
    "uint8_t dist_bottom_reset_counter;uint8_t dist_bottom_sensor_bitfield;bool dead_reckoning;"
)
# One topic made of others, as PX4 logs its setpoints and motors.
REPORT = "esc_report:uint64_t timestamp;int32_t esc_rpm;float esc_voltage;uint8_t failures;uint8_t[3] _padding0;"
MOTORS = "esc_status:uint64_t timestamp;esc_report[2] esc;uint16_t counter;uint8_t esc_count;uint8_t[5] _padding0;"
CODES = {
    "bool": "?", "uint8_t": "B", "uint16_t": "H", "int32_t": "i", "uint32_t": "I", "uint64_t": "Q",
    "float": "f", "double": "d", "esc_report": "QifB3x",
}  # fmt: skip


def message(kind, body):
    return struct.pack("<HB", len(body), ord(kind)) + body


def named(number, topic, instance=0):
    return message("A", struct.pack("<BH", instance, number) + topic.encode())


@functools.cache
def packed(format):
    """The single numbers of a format, and how its row is packed without the padding at the end."""
    names, codes = [], "<"
    for field in format.partition(":")[2].removesuffix(";").split(";"):
        kind, name = field.split(" ")
        kind, _, count = kind.removesuffix("]").partition("[")
        if name == "_padding0":
            continue
        if count or kind == "esc_report":  # left at zero
            codes += f"{struct.calcsize('<' + CODES[kind]) * int(count or 1)}x"
        else:
            codes += CODES[kind]
            names.append(name)
    return names, struct.Struct(codes)


def row(number, format, values):
    """One row, with 0 for every field that `values` leaves out."""
    names, numbers = packed(format)
    return message("D", struct.pack("<H", number) + numbers.pack(*(values.get(name, 0) for name in names)))


def log_head(*formats):
    flags = bytes([1]) + bytes(39)  # as in a real log: it has the default settings, nothing to worry about
    described = [message("F", format.encode()) for format in formats]
    return b"ULog\x01\x12\x35\x01" + bytes(8) + b"".join([message("B", flags), *described])


def write_log(path, truth, status):
    topics = [
        (1, STATUS, status),
        (2, TRUTH, truth),
        (3, MOTORS, [{"timestamp": us(t), "counter": 7} for t in range(-8, 0)]),
    ]
    rows = []
    for number, format, values in topics:
        latest = 0
        for value in values:
            # By time, as PX4 writes them. A row whose time goes back on purpose stays where it is.
            latest = max(latest, value["timestamp"])
            rows.append((latest, number, len(rows), row(number, format, value)))
    parts = [log_head(STATUS, TRUTH, REPORT, MOTORS)]
    parts += [message("I", b"\x0cchar[3] sysPX4"), message("P", b"\x11int32_t SYS_ID_\0\1\0\0\0")]
    parts += [named(1, "vehicle_status"), named(2, "vehicle_local_position_groundtruth"), named(3, "esc_status")]
    parts += [message("L", b"6" + bytes(8) + b"Armed"), message("S", bytes(8))]
    parts += [body for *_, body in sorted(rows)]
    path.write_bytes(b"".join(parts))
