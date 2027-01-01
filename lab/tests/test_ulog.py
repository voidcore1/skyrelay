"""The flight log reader, on small logs built here and on a real one when LAB_ULOG names it."""
import os
import random
import struct
import tempfile
import unittest
from pathlib import Path

from skyrelay_lab.ulog import LogError, read_topics

from .make_evidence import MOTORS, REPORT, STATUS, TRUTH, log_head, message, named, row

POSITION = "vehicle_local_position_groundtruth"
WANTED = {
    "vehicle_status": ["timestamp", "nav_state", "arming_state", "gcs_connection_lost"],
    POSITION: ["timestamp", "x", "y", "z", "vz"],
}
STANDING = {"timestamp": 500_000, "x": 1.5, "y": -2.0, "z": 0.25, "vz": 0.0}
HOVERING = {"timestamp": 520_000, "x": 1.25, "y": -2.0, "z": -9.5, "vz": -0.125}
ARMED = {"timestamp": 504_000, "nav_state": 17, "arming_state": 2, "gcs_connection_lost": True}
HEAD = log_head(STATUS, TRUTH, REPORT, MOTORS) + named(1, "vehicle_status") + named(2, POSITION)
SMALL = HEAD + row(1, STATUS, ARMED) + row(2, TRUTH, STANDING) + row(2, TRUTH, HOVERING)


class ReadTopics(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "flight.ulg"

    def read(self, log, wanted=WANTED):
        self.path.write_bytes(log)
        return read_topics(self.path, wanted)

    def refused(self, log, *words, wanted=WANTED):
        with self.assertRaises(LogError) as caught:
            self.read(log, wanted)
        for word in words:
            self.assertIn(word, str(caught.exception))

    def test_reads_the_wanted_fields(self):
        self.assertEqual(self.read(SMALL), {"vehicle_status": [ARMED], POSITION: [STANDING, HOVERING]})
        for kind in "PQMILSCRO":
            with self.subTest(skipped=kind):
                log = SMALL + message(kind, b"?") + row(1, STATUS, ARMED)
                self.assertEqual(self.read(log)["vehicle_status"], [ARMED, ARMED])
        self.assertEqual(self.read(HEAD), {"vehicle_status": [], POSITION: []})
        self.assertEqual(self.read(SMALL, {"gone": ["timestamp"]}), {"gone": []})

    def test_only_padding_may_be_missing(self):
        whole = row(1, STATUS, ARMED)
        # PX4 writes 74 bytes although the fields add up to 80, and two more say which topic it is.
        self.assertEqual(len(whole), 3 + 2 + 74)
        body = whole[3:]
        self.assertEqual(self.read(HEAD + message("D", body + bytes(6)))["vehicle_status"], [ARMED])
        self.refused(HEAD + message("D", body[:-1]), "vehicle_status", "73 bytes", "74 to 80")
        self.refused(HEAD + message("D", body + bytes(7)), "81 bytes")

    def test_arrays_and_nested_topics_move_the_fields_behind_them(self):
        # Two reports of 20 bytes each stand before the counter.
        motors = struct.pack("<HQ", 3, 9) + bytes(40) + struct.pack("<HB", 1234, 4)
        wanted = {"esc_status": ["counter", "esc_count"]}
        log = HEAD + named(3, "esc_status") + message("D", motors)
        self.assertEqual(self.read(log, wanted), {"esc_status": [{"counter": 1234, "esc_count": 4}]})
        # A newer PX4 may put a field in front. Fixed places would read the wrong numbers.
        moved = STATUS.replace("uint8_t arming_state;", "float[3] new;uint8_t arming_state;")
        log = log_head(moved) + named(1, "vehicle_status") + row(1, moved, ARMED)
        self.assertEqual(self.read(log)["vehicle_status"], [ARMED])

    def test_a_second_instance_does_not_mix_in(self):
        log = HEAD + named(4, POSITION, instance=1) + row(2, TRUTH, STANDING) + row(4, TRUTH, HOVERING)
        self.assertEqual(self.read(log)[POSITION], [STANDING])

    def test_each_bad_kind_of_log_is_refused(self):
        flags = bytearray(40)
        flags[8] = 1
        appended = message("B", flags)
        flags[8] = 4
        unknown = message("B", flags)
        rows = row(1, STATUS, ARMED)
        for log, *words in [
            (b"", "flight log"),
            (b"<html>" + SMALL, "flight log"),
            (SMALL[:15], "flight log"),
            (SMALL[:7] + b"\x02" + SMALL[8:], "version 2"),
            (SMALL + message("x", b""), "type 'x'"),
            (HEAD + row(9, STATUS, ARMED), "number 9"),
            (HEAD + message("D", b"\x01"), "number 1"),
            (HEAD[:16] + appended + HEAD[16:], "appended"),
            (HEAD[:16] + unknown + HEAD[16:], "does not know", "04"),
            (HEAD[:16] + message("B", bytes(12)) + HEAD[16:], "flags"),
            (HEAD + message("F", STATUS.encode()), "vehicle_status twice"),
            (HEAD + named(1, "esc_status") + rows, "number 1 for two"),
            (HEAD + message("A", b"\0\1"), "without a name"),
            (log_head("vehicle_status:what is this") + rows, "no sense"),
            (log_head() + named(1, "vehicle_status") + rows, "never describes vehicle_status"),
            (log_head(MOTORS) + named(1, "esc_status"), "never describes esc_report"),
            (log_head("a:b x;", "b:a y;") + named(1, "a"), "part of itself"),
            (log_head("a:uint64_t timestamp;") + named(1, "a"), "no field other"),
            (log_head("a:uint64_t[2] other;") + named(1, "a"), "a.other", "than a number"),
            (log_head("a:b other;", "b:float x;") + named(1, "a"), "a.other", "than a number"),
            (log_head("a:double other;double timestamp;") + named(1, "a"), "a.timestamp", "uint64_t"),
        ]:
            with self.subTest(words=words):
                self.refused(log, *words, wanted={**WANTED, "esc_status": ["counter"], "a": ["other", "timestamp"]})
        self.path.unlink()
        with self.assertRaisesRegex(LogError, "cannot be read"):
            read_topics(self.path, WANTED)

    def test_cut_at_every_byte(self):
        whole = self.read(SMALL)
        for cut in range(len(SMALL)):
            with self.subTest(cut=cut):
                if cut < 16:
                    self.refused(SMALL[:cut], "flight log")
                    continue
                for topic, rows in self.read(SMALL[:cut]).items():
                    self.assertEqual(rows, whole[topic][: len(rows)])
                    self.assertLess(cut, len(SMALL))

    def test_changed_bytes_raise_nothing_else(self):
        dice = random.Random(1)
        refused = 0
        for _ in range(1500):
            log = bytearray(SMALL)
            for _ in range(dice.choice((1, 1, 2, 20))):
                log[dice.randrange(len(log))] = dice.randrange(256)
            try:
                self.read(bytes(log))
            except LogError:
                refused += 1
        self.assertGreater(refused, 100)

    @unittest.skipUnless(os.environ.get("LAB_ULOG"), "LAB_ULOG does not name a flight log")
    def test_ulog_reader_against_a_real_log(self):
        rows = read_topics(Path(os.environ["LAB_ULOG"]), WANTED)
        gaps = {}
        for topic in WANTED:
            times = [row["timestamp"] for row in rows[topic]]
            gaps[topic] = sorted(after - before for before, after in zip(times, times[1:]))
            self.assertGreater(times[-1], 20e6)
        self.assertEqual(gaps[POSITION][len(gaps[POSITION]) // 2], 20_000)
        self.assertLessEqual(gaps[POSITION][-1], 24_000)
        self.assertLessEqual(gaps["vehicle_status"][-1], 510_000)
        self.assertEqual({row["arming_state"] for row in rows["vehicle_status"]} - {1, 2}, set())


if __name__ == "__main__":
    unittest.main()
