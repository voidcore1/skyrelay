"""The relay as its own process, between two real sockets that play the drone and the bridge."""
import csv
import fcntl
import json
import os
import random
import resource
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from skyrelay_lab import relay
from skyrelay_lab.mavframe import frames

LAB = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, "-m", "skyrelay_lab.relay"]
COLUMNS = ["t_in_ns", "t_out_ns", "direction", "action", "bytes", "messages", "pose_boot_ms"]
CUT = b'{"fault":"link_loss"}\n'
MEND = b'{"fault":null}\n'
LIMIT_S = 20  # only for things that should happen at once; a slow machine is not a failure

HEARTBEAT = bytes(9)


def v1(msgid, payload):
    return bytes([0xFE, len(payload), 7, 1, 1, msgid]) + payload + b"\x12\x34"


def v2(msgid, payload, signed=False):
    head = bytes([0xFD, len(payload), 1 if signed else 0, 0, 7, 1, 1]) + msgid.to_bytes(3, "little")
    # 0xFD in the signature: a parser that does not skip it would take it for the next frame.
    return head + payload + b"\x12\x34" + (b"\xfd" * 13 if signed else b"")


def position(boot_ms):
    return struct.pack("<IiiiihhhH", boot_ms, 474000000, 85000000, 500000, 10000, 1, 2, 3, 9000)


def wait_until(happened, what):
    deadline = time.monotonic() + LIMIT_S
    while not happened():
        if time.monotonic() > deadline:
            raise AssertionError(f"waited {LIMIT_S} s for {what}")
        time.sleep(0.001)


class Frames(unittest.TestCase):
    def test_frames_stop_at_garbage(self):
        # 300 needs the second of MAVLink 2's three id bytes, 65536 the third.
        good = [(v1(33, b"abc"), (33, b"abc")), (v2(300, b"defg"), (300, b"defg")), (v2(65536, b""), (65536, b""))]
        good += [(v2(33, b"hi", signed=True), (33, b"hi"))]
        whole = b"".join(raw for raw, _ in good)
        found = [frame for _, frame in good]
        self.assertEqual(list(frames(whole)), found)
        self.assertEqual(list(frames(b"")), [])
        self.assertEqual(list(frames(b"\x00" + whole)), [])
        self.assertEqual(list(frames(whole + b"\x00" + whole)), found)
        for raw, frame in good:
            for cut in range(len(raw)):
                with self.subTest(msgid=frame[0], cut=cut):
                    self.assertEqual(list(frames(whole + raw[:cut])), found)


class StandInSocket:
    """Always has a datagram from `sender`, and fails to send while `problem` is set."""

    def __init__(self, sender):
        self.sender = sender
        self.problem = None
        self.sent = []

    def recvfrom(self, size):
        return b"datagram", self.sender

    def sendto(self, datagram, receiver):
        if self.problem:
            raise self.problem
        # Some clocks only tick every 100 ns. The pauses keep the times before and after apart.
        time.sleep(0.001)
        self.sent.append((datagram, receiver, time.monotonic_ns()))
        time.sleep(0.001)


class FailedSend(unittest.TestCase):
    def test_a_failed_send_is_recorded_as_dropped(self):
        drone, bridge = ("127.0.0.1", 1001), ("127.0.0.1", 1002)
        drone_side, bridge_side = StandInSocket(drone), StandInSocket(bridge)
        with tempfile.TemporaryFile() as record, mock.patch.object(relay, "say") as say:
            one = relay.Relay(None, None, drone_side, drone[0], bridge_side, bridge, record.fileno())
            one.take_one(drone_side)
            bridge_side.problem = BlockingIOError(11, "no room")
            drone_side.problem = OSError(101, "no route")
            one.take_one(drone_side)
            one.take_one(bridge_side)
            bridge_side.problem = drone_side.problem = None
            one.take_one(drone_side)
            one.take_one(bridge_side)
            record.seek(0)
            rows = [line.split(",") for line in record.read().decode().splitlines()]
        self.assertEqual(
            [(direction, action) for _, _, direction, action, *_ in rows],
            [("to_ground", "passed"), ("to_ground", "dropped"), ("to_drone", "dropped")]
            + [("to_ground", "passed"), ("to_drone", "passed")],
        )
        self.assertEqual([t_out_ns for _, t_out_ns, *_ in rows[1:3]], ["", ""])
        self.assertEqual(
            [call.args for call in say.call_args_list],
            [("could not be sent to_ground (no room): 1",), ("could not be sent to_drone (no route): 1",)],
        )
        # The stand-in knows when each send happened: after t_in_ns and before t_out_ns.
        for row, sent in zip([rows[0], *rows[3:]], [*bridge_side.sent, *drone_side.sent], strict=True):
            self.assertTrue(int(row[0]) < sent[2] < int(row[1]), (row, sent))
        self.assertEqual([sent[:2] for sent in bridge_side.sent], [(b"datagram", bridge)] * 2)
        self.assertEqual([sent[:2] for sent in drone_side.sent], [(b"datagram", drone)])


class RelayTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.csv = self.folder / "relay.csv"
        self.drone = self.socket()
        self.bridge = self.socket()
        # The relay's port has to be free before it starts. An address that nobody else uses
        # keeps it free, also when these tests run several times at once.
        ip = "127." + ".".join(str(random.randint(1, 254)) for _ in range(3))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((ip, 0))
            self.listen = probe.getsockname()

    def socket(self, ip="127.0.0.1", port=0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind((ip, port))
        sock.settimeout(LIMIT_S)
        return sock

    # Starting, steering and ending the relay

    def arguments(self, **changes):
        bridge = "127.0.0.1:%d" % self.bridge.getsockname()[1]
        values = {"listen": "%s:%d" % self.listen, "drone_ip": "127.0.0.1", "bridge": bridge, "csv": self.csv}
        values |= changes
        return [part for name, value in values.items() for part in ("--" + name.replace("_", "-"), str(value))]

    def process(self, arguments, stdin=subprocess.PIPE):
        """A relay with its stderr in a file, so that nobody has to keep reading it."""
        errors = tempfile.TemporaryFile(dir=self.folder)
        self.addCleanup(errors.close)
        # No .pyc files: a limit on file sizes would cut those short too and break later starts.
        environment = os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}
        process = subprocess.Popen(
            COMMAND + arguments, cwd=LAB, env=environment, stdin=stdin, stdout=subprocess.PIPE, stderr=errors, bufsize=0
        )
        process.errors = errors
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout):
            if pipe:
                pipe.close()

    def start(self, **changes):
        self.relay = self.process(self.arguments(**changes))
        self.said = b""
        self.assertEqual(self.answer(), {"ready": True})

    def answer(self):
        deadline = time.monotonic() + LIMIT_S
        while b"\n" not in self.said:
            readable, _, _ = select.select([self.relay.stdout], [], [], max(0, deadline - time.monotonic()))
            new = os.read(self.relay.stdout.fileno(), 4096) if readable else b""
            if not new:
                self.fail(f"no answer from the relay, but on stderr: {self.errors(self.relay)}")
            self.said += new
        line, self.said = self.said.split(b"\n", 1)
        return json.loads(line)

    def order(self, line):
        self.relay.stdin.write(line)
        return self.answer()

    def errors(self, process):
        # pread, because the relay writes through the same file position.
        return os.pread(process.errors.fileno(), 100_000, 0).decode()

    def assert_ends(self, code, process=None, within_s=LIMIT_S):
        """The relay ends with this exit code and no traceback. Returns its stderr."""
        process = process or self.relay
        self.assertEqual(process.wait(within_s), code, self.errors(process))
        self.assertNotIn("Traceback", self.errors(process))
        return self.errors(process)

    # What went through it

    def rows(self):
        text = self.csv.read_text()
        header, *lines = csv.reader(text[: text.rfind("\n") + 1].splitlines())
        self.assertEqual(header, COLUMNS)
        for line in lines:
            self.assertEqual(len(line), len(COLUMNS), line)
        return [dict(zip(COLUMNS, line)) for line in lines]

    def wait_for_rows(self, count):
        wait_until(lambda: len(self.rows()) >= count, f"{count} rows")
        rows = self.rows()
        self.assertEqual(len(rows), count)
        return rows

    def to_ground(self, datagram, drone=None):
        """One datagram from the drone that has to arrive. Learns where the bridge has to answer."""
        (drone or self.drone).sendto(datagram, self.listen)
        received, self.relay_address = self.bridge.recvfrom(70_000)
        self.assertEqual(received, datagram)

    def to_drone(self, datagram, drone=None):
        """One datagram from the bridge that has to arrive, from the address the drone talks to."""
        self.bridge.sendto(datagram, self.relay_address)
        received, sender = (drone or self.drone).recvfrom(70_000)
        self.assertEqual((received, sender), (datagram, self.listen))

    def assert_nothing_waits(self, *sockets):
        """Only after the relay has dealt with everything: loopback delivers before a send returns."""
        for sock in sockets:
            readable, _, _ = select.select([sock], [], [], 0)
            self.assertEqual(readable, [], "a datagram arrived that should not have")


class PassingOn(RelayTest):
    def test_passes_both_ways_unchanged(self):
        self.start()
        three = v2(0, HEARTBEAT) + v1(30, b"x" * 28) + v2(33, position(5))
        datagrams = [(three, 3), (b"no MAVLink at all", 0), (b"", 0), (random.randbytes(65_507), None), (b"", 0)]
        before_ns = time.monotonic_ns()
        for datagram, _ in datagrams:
            self.to_ground(datagram)
        for datagram, _ in datagrams:
            self.to_drone(datagram)
        rows = self.wait_for_rows(2 * len(datagrams))
        self.assertEqual([row["direction"] for row in rows], ["to_ground"] * 5 + ["to_drone"] * 5)
        times = []
        for row, (datagram, messages) in zip(rows, datagrams * 2):
            self.assertEqual((row["action"], row["bytes"]), ("passed", str(len(datagram))))
            if messages is not None:
                self.assertEqual(row["messages"], str(messages))
            times += [int(row["t_in_ns"]), int(row["t_out_ns"])]
        # In order, and on the clock that every process on this machine shares. No two are
        # equal, because passing a datagram on takes time.
        self.assertEqual(times, sorted(set(times)))
        self.assertLess(before_ns, times[0])
        self.assertLess(times[-1], time.monotonic_ns())
        self.assert_nothing_waits(self.drone, self.bridge)

    def test_survives_the_bridge_going_away_and_coming_back(self):
        self.start()
        self.to_ground(b"before")
        home, seen_from = self.bridge.getsockname(), self.relay_address
        self.bridge.close()
        # One at a time, so that each "nobody is there" has come back before the next one goes out.
        for count in range(5):
            self.drone.sendto(b"lost", self.listen)
            self.wait_for_rows(2 + count)
        self.bridge = self.socket(*home)
        self.to_ground(b"the first one after its return")
        self.assertEqual(self.relay_address, seen_from)
        self.to_drone(b"and its answer")
        rows = self.wait_for_rows(8)
        self.assertEqual({row["action"] for row in rows}, {"passed"})
        self.assert_nothing_waits(self.drone, self.bridge)

    def test_ignores_other_senders(self):
        self.start()
        self.to_ground(b"hello")
        other_drone = self.socket("127.0.0.2")
        other_port = self.socket()
        other_ip = self.socket("127.0.0.2", self.bridge.getsockname()[1])
        for _ in range(5):
            other_drone.sendto(b"stray", self.listen)
        other_port.sendto(b"stray", self.relay_address)
        other_ip.sendto(b"stray", self.relay_address)
        # Each side reads in order, so once these arrive the stray ones have been looked at.
        self.to_ground(b"from the drone")
        self.to_drone(b"from the bridge")
        self.assertEqual([row["bytes"] for row in self.wait_for_rows(3)], ["5", "14", "15"])
        self.assert_nothing_waits(self.drone, self.bridge, other_drone, other_port, other_ip)
        self.relay.stdin.close()
        errors = self.assert_ends(0).splitlines()
        drone_side = [line.split(": ")[-1] for line in errors if "not from the drone" in line]
        bridge_side = [line.split(": ")[-1] for line in errors if "not from the bridge" in line]
        self.assertEqual(drone_side, ["1", "2", "4", "5 in all"])
        self.assertEqual(bridge_side, ["1", "2", "2 in all"])

    def test_drone_changes_its_port(self):
        self.start()
        self.to_ground(b"first port")
        second, third = self.socket(), self.socket()
        self.to_ground(b"second port", second)
        self.to_drone(b"to the second", second)
        self.order(CUT)
        third.sendto(b"dropped, but heard", self.listen)
        self.wait_for_rows(4)
        self.order(MEND)
        self.to_drone(b"to the third", third)
        self.assert_nothing_waits(self.drone, second, self.bridge)

    def test_records_pose_time(self):
        self.start()
        pose = position(1234)
        table = [
            (v2(33, pose), "1", "1234"),
            (v1(33, pose), "1", "1234"),
            (v2(33, pose[:2]), "1", "1234"),  # MAVLink 2 leaves out the zeros at the end
            (v2(33, b"\x00"), "1", "0"),
            (v2(33, pose, signed=True) + v2(0, HEARTBEAT), "2", "1234"),
            (v2(33, position(1000)) + v2(0, HEARTBEAT) + v2(33, pose), "3", "1234"),
            (v2(0, HEARTBEAT) + v2(33 + 256, pose), "2", ""),
            (v2(33, pose)[:-1], "0", ""),
        ]
        for datagram, _, _ in table:
            self.to_ground(datagram)
        rows = self.wait_for_rows(len(table))
        for row, (datagram, messages, boot_ms) in zip(rows, table):
            with self.subTest(datagram=datagram):
                self.assertEqual((row["messages"], row["pose_boot_ms"]), (messages, boot_ms))


class Cutting(RelayTest):
    def test_nothing_passes_during_link_loss(self):
        self.start()
        self.to_ground(b"up")
        self.to_drone(b"down")
        active = self.order(CUT)
        self.assertEqual(list(active), ["active", "t_ns"])
        self.assertEqual(active["active"], "link_loss")
        # In groups, so that no socket overflows: what is lost there has no row.
        for group in range(1, 11):
            for _ in range(20):
                self.drone.sendto(v2(33, position(7)), self.listen)
                self.bridge.sendto(b"command", self.relay_address)
            rows = self.wait_for_rows(2 + 40 * group)
        for row in rows[:2]:
            self.assertEqual(row["action"], "passed")
            self.assertLessEqual(int(row["t_out_ns"]), active["t_ns"])
        for row in rows[2:]:
            self.assertEqual((row["action"], row["t_out_ns"]), ("dropped", ""))
            self.assertGreaterEqual(int(row["t_in_ns"]), active["t_ns"])
        for direction, size, boot_ms in (("to_ground", "40", "7"), ("to_drone", "7", "")):
            found = [(row["bytes"], row["pose_boot_ms"]) for row in rows[2:] if row["direction"] == direction]
            self.assertEqual(found, [(size, boot_ms)] * 200)
        self.assert_nothing_waits(self.drone, self.bridge)

    def test_passes_again_after_the_fault_ends(self):
        self.start()
        self.to_ground(b"up")
        cut = self.order(CUT)
        for _ in range(5):
            self.drone.sendto(b"too late", self.listen)
            self.bridge.sendto(b"too late", self.relay_address)
        dropped = self.wait_for_rows(11)[1:]
        mended = self.order(MEND)
        self.assertIsNone(mended["active"])
        self.assertLess(cut["t_ns"], mended["t_ns"])
        self.to_ground(b"up again")
        self.to_drone(b"down again")
        self.assertEqual({row["action"] for row in dropped}, {"dropped"})
        self.assertLessEqual(int(dropped[-1]["t_in_ns"]), mended["t_ns"])
        for row in self.wait_for_rows(13)[11:]:
            self.assertEqual(row["action"], "passed")
            self.assertGreaterEqual(int(row["t_in_ns"]), mended["t_ns"])
        self.assert_nothing_waits(self.drone, self.bridge)

    def test_queued_datagrams_cannot_pass_after_active(self):
        self.start()
        self.to_ground(b"up")
        self.relay.send_signal(signal.SIGSTOP)
        stat = Path(f"/proc/{self.relay.pid}/stat")
        wait_until(lambda: stat.read_text().rsplit(")", 1)[1].split()[0] == "T", "the relay to stand still")
        for _ in range(50):
            self.drone.sendto(b"queued", self.listen)
            self.bridge.sendto(b"queued", self.relay_address)
        self.relay.stdin.write(CUT)
        self.relay.send_signal(signal.SIGCONT)
        active = self.answer()
        rows = self.wait_for_rows(101)
        passed = [row for row in rows if row["action"] == "passed"]
        self.assertLess(len(passed), len(rows), "everything passed before the order was looked at")
        for row in passed:
            self.assertLessEqual(int(row["t_out_ns"]), active["t_ns"])


class Control(RelayTest):
    def test_control_lines(self):
        before_ns = time.monotonic_ns()
        self.start()
        ready = self.order(MEND)
        self.assertTrue(before_ns < ready["t_ns"] < time.monotonic_ns())
        self.assertEqual(self.order(MEND), ready)
        for piece in (b'{"fau', b'lt":"link_', b'loss"}'):
            self.relay.stdin.write(piece)
            # The number of bytes still in the pipe, as the four bytes of an int.
            wait_until(
                lambda: fcntl.ioctl(self.relay.stdin, termios.FIONREAD, bytes(4)) == bytes(4),
                "the relay to take one piece",
            )
        cut = self.order(b"\n")
        self.assertEqual(cut["active"], "link_loss")
        self.assertEqual(self.order(CUT), cut)
        mended, cut_again = self.order(MEND + CUT), self.answer()
        self.assertEqual((mended["active"], cut_again["active"]), (None, "link_loss"))
        self.assertTrue(cut["t_ns"] < mended["t_ns"] <= cut_again["t_ns"])
        self.assertIsNone(self.order(MEND.strip().ljust(4095) + b"\n")["active"])
        # Complete JSON, but without the end of the line it may be the start of something longer.
        self.relay.stdin.write(CUT.strip())
        self.relay.stdin.close()
        self.assertIn("half a line", self.assert_ends(0))
        self.assertEqual(self.said + self.relay.stdout.read(), b"")

    def test_bad_control_lines(self):
        bad = [
            b"\n",
            b"cut it\n",
            b"\xff\xfe\n",
            b'{"fault":"link_loss"\n',
            b"{}\n",
            b"null\n",
            b'[["fault",null]]\n',
            b'{"Fault":null}\n',
            b'{"fault":false}\n',
            b'{"fault":"wind"}\n',
            b'{"fault":"link_loss","for_s":5}\n',
            b'{"fault":null,"fault":"link_loss"}\n',
            b"[" * 4000 + b"\n",
            MEND.strip().ljust(4096) + b"\n",
            b" " * 4096,  # with no end of the line at all
        ]
        for line in bad:
            with self.subTest(line=line[:40]):
                self.csv.unlink(missing_ok=True)
                self.start()
                # The good order before it is still obeyed, the one after it is not.
                self.relay.stdin.write(CUT + line + (MEND if line.endswith(b"\n") else b""))
                self.assertEqual(self.answer()["active"], "link_loss")
                self.assertIn("order", self.assert_ends(2))
                self.assertEqual(self.said + self.relay.stdout.read(), b"")

    def test_ends_when_its_input_closes(self):
        self.start()
        self.to_ground(b"the last one")
        self.relay.stdin.close()
        self.assertEqual(self.assert_ends(0, within_s=1), "")
        self.assertTrue(self.csv.read_bytes().endswith(b"\n"))
        [row] = self.rows()
        self.assertEqual((row["action"], row["bytes"]), ("passed", "12"))

    def test_signals_end_it_cleanly(self):
        for number in (signal.SIGTERM, signal.SIGINT):
            for busy in (True, False):
                with self.subTest(signal=number.name, busy=busy):
                    self.csv.unlink(missing_ok=True)
                    self.start()
                    enough = threading.Event()
                    traffic = threading.Thread(target=self.send_until, args=(enough,))
                    if busy:
                        traffic.start()
                    try:
                        if busy:
                            wait_until(lambda: len(self.rows()) > 50, "traffic")
                        self.relay.send_signal(number)
                        self.assertEqual(self.assert_ends(0, within_s=1), "")
                    finally:
                        enough.set()
                        if busy:
                            traffic.join()
                    self.assertTrue(self.csv.read_bytes().endswith(b"\n"))
                    self.assertEqual({row["action"] for row in self.rows()}, {"passed"} if busy else set())

    def send_until(self, enough):
        while not enough.is_set():
            self.drone.sendto(b"more", self.listen)


class Refusing(RelayTest):
    def test_bad_arguments_are_refused(self):
        port = self.bridge.getsockname()[1]
        table = [
            {"bridge": value}
            for value in [f"{ip}:{port}" for ip in ("127.0.0.2", "0.0.0.0", "172.17.0.1", "localhost")] + ["127.0.0.1"]
        ]
        table += [
            {"listen": f"{ip}:14540"}
            for ip in ("0.0.0.0", "8.8.8.8", "11.0.0.1", "172.15.0.1", "172.32.0.1", "192.169.0.1", "169.254.0.1")
            + ("localhost", "[::1]", "::1", "127.1", "127.0.0.01", "")
        ]
        table += [
            {"listen": f"127.0.0.1:{number}"}
            for number in ("0", "65536", "-1", "+14540", "014540", "14_540", " 14540", "14540 ", "\u0661\u0662", "")
        ]
        table += [{"drone_ip": ip} for ip in ("0.0.0.0", "1.1.1.1", "224.0.0.1", "localhost", "::1", "127.0.0.1:5", "")]
        table += [{"listen": f"127.0.0.1:{port}", "bridge": f"127.0.0.1:{port}"}]
        # All at once, because starting Python is the slow part. Each one meets a closed input,
        # so a relay that wrongly starts ends with 0 and leaves its file.
        started = []
        for number, changes in enumerate(table):
            process = self.process(self.arguments(csv=self.folder / f"{number}.csv", **changes))
            process.stdin.close()
            started.append((changes, process))
        for number, (changes, process) in enumerate(started):
            with self.subTest(**changes):
                errors = self.assert_ends(2, process)
                # Refused for what it says. Most of these would also fail later, when binding.
                self.assertIn("usage:", errors)
                self.assertIn("--" + next(iter(changes)).replace("_", "-"), errors)
                self.assertEqual(process.stdout.read(), b"")
                self.assertFalse((self.folder / f"{number}.csv").exists())

    def test_every_private_network_is_allowed(self):
        for ip in ("10.0.0.2", "172.16.0.2", "172.31.255.2", "192.168.1.2"):
            with self.subTest(ip=ip):
                self.csv.unlink(missing_ok=True)
                self.start(drone_ip=ip)
                self.relay.stdin.close()
                self.assert_ends(0)

    def assert_cannot_start(self, *words, stdin=subprocess.PIPE, **changes):
        process = self.process(self.arguments(**changes), stdin)
        if process.stdin:
            process.stdin.close()
        errors = self.assert_ends(2, process)
        for word in words:
            self.assertIn(word, errors)
        self.assertEqual(process.stdout.read(), b"")

    def test_a_busy_port_is_refused(self):
        # With SO_REUSEADDR on both sides Linux would let two relays share the port.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
            holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            holder.bind(self.listen)
            self.assert_cannot_start("%s:%d" % self.listen, "in use")
        self.assertFalse(self.csv.exists())

    def test_an_old_record_is_kept(self):
        self.csv.write_text("old evidence")
        self.assert_cannot_start(str(self.csv), "exists")
        self.assertEqual(self.csv.read_text(), "old evidence")
        self.assert_cannot_start("no folder", csv=self.folder / "no folder" / "relay.csv")

    def test_an_input_that_cannot_be_waited_on_is_refused(self):
        orders = self.folder / "orders"
        orders.write_bytes(CUT)
        for path in (orders, "/dev/null"):
            with self.subTest(path=path), open(path, "rb") as stdin:
                self.assert_cannot_start("input", stdin=stdin)
                self.assertFalse(self.csv.exists())

    def test_nobody_reading_the_output(self):
        self.start()
        self.relay.stdout.close()
        self.relay.stdin.write(CUT)
        self.assertIn("Broken pipe", self.assert_ends(1))

    def test_a_failed_write_stops_it(self):
        self.start()
        resource.prlimit(self.relay.pid, resource.RLIMIT_FSIZE, (2000, 2000))
        arrived = 0
        # About 45 rows fit. One at a time, so that each datagram is either on record or the last.
        while self.relay.poll() is None and arrived < 200:
            self.drone.sendto(b"on record?", self.listen)
            wait_until(lambda: self.arrived() or self.relay.poll() is not None, "a datagram or the end")
            arrived += 1
            wait_until(lambda: len(self.rows()) == arrived or self.relay.poll() is not None, "a row or the end")
        self.assertIn("too large", self.assert_ends(1))
        self.assertGreater(len(self.rows()), 20)
        self.assertEqual(len(self.rows()), arrived - 1)

    def arrived(self):
        if not select.select([self.bridge], [], [], 0)[0]:
            return False
        self.bridge.recvfrom(100)
        return True


if __name__ == "__main__":
    unittest.main()
