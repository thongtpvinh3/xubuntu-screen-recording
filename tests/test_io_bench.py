import csv
import importlib.util
from argparse import Namespace
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "benchmark" / "io" / "io-bench.py"
SPEC = importlib.util.spec_from_file_location("io_bench", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


def snapshot(moment=0, identity=(123, 10), write=0, wchar=0, read=0, sectors=0, busy=0):
    return {"time": moment, "timestamp": "t", "identity": identity,
            "io": {"write_bytes": write, "wchar": wchar, "read_bytes": read},
            "disk": {"sectors_written": sectors, "io_ms": busy}}


def notification(name="", mask=8):
    raw = name.encode() + b"\0"
    raw += b"\0" * (-len(raw) % 4)
    return struct.pack("iIII", 1, mask, 0, len(raw)) + raw


class IoBenchmarkTests(unittest.TestCase):
    def test_rates_units_sectors_and_busy(self):
        row = BENCH.rates(snapshot(), snapshot(2, write=2 * BENCH.MIB, wchar=4 * BENCH.MIB,
                                              read=BENCH.MIB, sectors=2048, busy=200))
        self.assertEqual(row["write_mib_s"], 1)
        self.assertEqual(row["wchar_mib_s"], 2)
        self.assertEqual(row["read_mib_s"], .5)
        self.assertEqual(row["disk_write_mib_s"], .5)
        self.assertEqual(row["disk_busy_pct"], 10)

    def test_restart_and_counter_reset_do_not_corrupt_rates(self):
        row = BENCH.rates(snapshot(write=100), snapshot(1, identity=(456, 20), write=1, sectors=2048))
        self.assertIsNone(row["write_mib_s"])
        self.assertEqual(row["disk_write_mib_s"], 1)
        row = BENCH.rates(snapshot(write=100, sectors=100), snapshot(1, write=1, sectors=101))
        self.assertIsNone(row["write_mib_s"])
        self.assertIsNone(BENCH.rates(snapshot(write=100, sectors=100), snapshot(1, write=1, sectors=1)))
        self.assertIsNone(BENCH.rates(snapshot(), snapshot()))

    def test_missing_process_or_device_data_is_not_zero(self):
        old, new = snapshot(), snapshot(1, write=BENCH.MIB)
        old["disk"] = new["disk"] = None
        row = BENCH.rates(old, new)
        self.assertEqual(row["write_mib_s"], 1)
        self.assertIsNone(row["disk_write_mib_s"])
        old["io"] = new["io"] = None
        self.assertIsNone(BENCH.rates(old, new))

    def test_weighted_mean_and_nearest_rank(self):
        rows = [{"elapsed": 1, "write_mib_s": 100}, {"elapsed": 3, "write_mib_s": 0},
                {"elapsed": 9, "write_mib_s": None}]
        result = BENCH.summarize(rows, "write_mib_s")
        self.assertEqual(result["mean"], 25)
        self.assertEqual(result["maximum"], 100)
        self.assertEqual(result["count"], 2)
        rows = [{"elapsed": 1, "write_mib_s": value} for value in range(1, 22)]
        self.assertEqual(BENCH.summarize(rows, "write_mib_s")["p95"], 20)
        self.assertIsNone(BENCH.summarize([], "write_mib_s"))

    def test_process_io_read_checks_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "123").mkdir()
            path = root / "123" / "io"
            path.write_text("wchar: 2048\nwrite_bytes: 4096\nread_bytes: 1024\n")
            with mock.patch.object(BENCH.CORE, "process_identity", return_value=10):
                self.assertEqual(BENCH.read_process_io(123, 10, root)["write_bytes"], 4096)
                path.write_text("write_bytes: -1\nwchar: 1\nread_bytes: 0\n")
                self.assertIsNone(BENCH.read_process_io(123, 10, root))
            path.write_text("wchar: 2048\nwrite_bytes: 4096\nread_bytes: 1024\n")
            with mock.patch.object(BENCH.CORE, "process_identity", side_effect=[10, 11]):
                self.assertIsNone(BENCH.read_process_io(123, 10, root))

    def test_device_stat_fields_and_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stat"
            path.write_text("1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17\n")
            self.assertEqual(BENCH.read_device(path), {"sectors_written": 7, "io_ms": 10})
            path.write_text("1 2 3\n")
            self.assertIsNone(BENCH.read_device(path))
            self.assertIsNone(BENCH.read_device(None))

    def test_notifications_close_filter_overflow_and_loss(self):
        data = notification("screen_one.mp4") + notification("folder", 8 | 0x40000000)
        self.assertEqual(BENCH.parse_notifications(data), ["screen_one.mp4"])
        for data in (notification(mask=0x4000), notification(mask=0x8000),
                     notification(mask=0x400), b"short", notification("abc")[:-1]):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    BENCH.parse_notifications(data)

    def test_segment_window_excludes_distant_spikes_and_reports_coverage(self):
        rows = []
        for begin, end, value in [(0, 8, 999), (8, 9, 2), (9, 10, 3), (10, 11, 4), (11, 12, 1), (12, 20, 999)]:
            rows.append({"begin": begin, "end": end, "write_mib_s": value,
                         "disk_write_mib_s": None, "disk_busy_pct": None})
        coverage, peak, disk, busy = BENCH.segment_window(rows, {"monotonic": 10}, 2)
        self.assertEqual((coverage, peak, disk, busy), (4, 4, None, None))

    def test_live_filter_events_and_logout(self):
        for interruption in ("OFF", "UNKNOWN"):
            with self.subTest(interruption=interruption), tempfile.TemporaryDirectory() as directory:
                args = Namespace(output=Path(directory) / "io.md", recordings_dir=Path(directory),
                                 interval=1, window=2, scenario="test", context="synthetic",
                                 session_pid=77, session_start=99)
                clock = [0.0]
                def wait(seconds):
                    clock[0] += seconds
                    return False
                def io(*_):
                    amount = int(clock[0] * BENCH.MIB + (500 * BENCH.MIB if clock[0] >= 2 else 0))
                    return {"write_bytes": amount, "wchar": amount, "read_bytes": 0}
                watcher = mock.Mock()
                watcher.drain.side_effect = lambda: (["screen_time_run.mp4", "unrelated.mp4"]
                                                     if clock[0] == 6 else [])
                with mock.patch.object(BENCH, "SegmentWatch", return_value=watcher), \
                     mock.patch.object(BENCH, "device_stat_path", return_value=None), \
                     mock.patch.object(BENCH, "recording_target", return_value=(Path(directory), "screen_*_run.mp4")), \
                     mock.patch.object(BENCH, "read_process_io", side_effect=io), \
                     mock.patch.object(BENCH.CORE, "find_ffmpeg", return_value=(123, 10)), \
                     mock.patch.object(BENCH.CORE, "display_state", side_effect=lambda:
                                       interruption if 2 <= clock[0] < 4 else "ON"), \
                     mock.patch.object(BENCH.CORE, "same_process", side_effect=lambda *_: clock[0] < 8), \
                     mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                     mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait):
                    BENCH.collect_locked(args)
                with args.output.with_suffix(".csv").open(newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 4)
                self.assertTrue(all(float(row["write_mib_s"]) == 1 for row in rows))
                with args.output.with_name("io-events.csv").open(newline="") as stream:
                    events = list(csv.DictReader(stream))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["file"], "screen_time_run.mp4")
                report = args.output.read_text(encoding="utf-8")
                self.assertIn("Hoàn tất: phiên XFCE", report)
                self.assertIn("1.000", report)
                self.assertIn("3.0/4", report)
                watcher.close.assert_called_once()

    def test_launch_own_unit_and_recording_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            args = Namespace(output=Path(directory) / "io.md", interval=1, window=5,
                             scenario="test", context="synthetic")
            with mock.patch.object(BENCH.sys, "platform", "linux"), \
                 mock.patch.object(BENCH.Path, "exists", return_value=True), \
                 mock.patch.object(BENCH.os, "getuid", return_value=1000, create=True), \
                 mock.patch.dict(BENCH.os.environ, {"DISPLAY": ":0", "XAUTHORITY": "/test"}), \
                 mock.patch.object(BENCH.CORE, "find_session", return_value=(77, 99)), \
                 mock.patch.object(BENCH.CORE, "find_ffmpeg", return_value=(123, 10)), \
                 mock.patch.object(BENCH.CORE, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "read_process_io", return_value={}), \
                 mock.patch.object(BENCH, "recording_target", return_value=(Path(directory), "screen_*.mp4")), \
                 mock.patch.object(BENCH, "SegmentWatch"), \
                 mock.patch.object(BENCH.CORE, "command_output") as command, \
                 mock.patch("builtins.print"):
                BENCH.launch(args)
            argv = command.call_args.args[0]
            self.assertIn("--unit=screenrec-io-bench.service", argv)
            self.assertIn("--recordings-dir", argv)
            self.assertIn("--setenv=DISPLAY=:0", argv)

    def test_cli_help_and_invalid_arguments(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--help"], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for arguments in (["--interval", "nan"], ["--window", "0"], ["--interval", "6", "--window", "5"]):
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), *arguments], capture_output=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
