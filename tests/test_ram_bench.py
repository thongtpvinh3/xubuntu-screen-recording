import csv
import importlib.util
from argparse import Namespace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "benchmark" / "ram" / "ram-bench.py"
SPEC = importlib.util.spec_from_file_location("ram_bench", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


def args_for(directory):
    return Namespace(output=Path(directory) / "ram-bench.md", interval=5,
                     scenario="Test only", context="Synthetic", session_pid=77, session_start=99)


class RamBenchmarkTests(unittest.TestCase):
    def test_statistics_units_nearest_rank_and_zero(self):
        rows = [("t", 1, value * 1024, 99) for value in range(1, 22)]
        self.assertEqual(BENCH.summarize(rows), {"mean": 11, "p95": 20, "maximum": 21})
        self.assertEqual(BENCH.summarize([("t", 1, 0, 99)])["mean"], 0)
        self.assertIsNone(BENCH.summarize([]))

    def test_read_rss_ignores_lifetime_peak_and_checks_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = root / "123"
            process.mkdir()
            fields = ["S", "42"] + ["0"] * 17 + ["999"]
            (process / "stat").write_text("123 (ffmpeg (test)) " + " ".join(fields))
            (process / "status").write_text("Name:\tffmpeg\nVmHWM:\t9000000 kB\nVmRSS:\t2048 kB\n")
            self.assertEqual(BENCH.process_identity(123, root), 999)
            self.assertEqual(BENCH.read_rss(123, 999, root), 2048)
            self.assertIsNone(BENCH.read_rss(123, 998, root))
            with mock.patch.object(BENCH, "process_identity", side_effect=[999, 1000]):
                self.assertIsNone(BENCH.read_rss(123, 999, root))
            for status in ("VmHWM: 99999 kB\n", "VmRSS: -1 kB\n", "VmRSS: abc kB\n"):
                (process / "status").write_text(status)
                self.assertIsNone(BENCH.read_rss(123, 999, root))

    def test_dpms_states_and_unavailable_probe(self):
        for state in ("Off", "Standby", "Suspend"):
            self.assertEqual(BENCH.parse_display_state(f"DPMS is Enabled\nMonitor is {state}"), "OFF")
        self.assertEqual(BENCH.parse_display_state("DPMS is Enabled\nMonitor is On"), "ON")
        for text in ("", "Monitor is On", "DPMS is Disabled\nMonitor is On", "DPMS is Enabled"):
            self.assertEqual(BENCH.parse_display_state(text), "UNKNOWN")
        for error in (FileNotFoundError("xset"), subprocess.TimeoutExpired("xset", 2)):
            with mock.patch.object(BENCH.subprocess, "run", side_effect=error):
                self.assertEqual(BENCH.display_state(), "UNKNOWN")

    def test_screen_off_or_unknown_ram_spike_is_not_in_statistics_or_csv(self):
        for interruption in ("OFF", "UNKNOWN"):
            with self.subTest(interruption=interruption), tempfile.TemporaryDirectory() as directory:
                args = args_for(directory)
                clock = [0.0]
                def wait(seconds):
                    clock[0] += seconds
                    return False
                def rss(*_):
                    if 4 <= clock[0] < 8:
                        return 9000 * 1024  # Must never enter any result.
                    return (100 if clock[0] < 4 else 200) * 1024
                with mock.patch.object(BENCH, "display_state", side_effect=lambda:
                                       interruption if 4 <= clock[0] < 8 else "ON"), \
                     mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, 10)), \
                     mock.patch.object(BENCH, "read_rss", side_effect=rss) as read, \
                     mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 12), \
                     mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                     mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                     mock.patch("builtins.print"):
                    BENCH.collect_locked(args)
                self.assertEqual(read.call_count, 2)
                with args.output.with_suffix(".csv").open(newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual([int(row["rss_kib"]) for row in rows], [102400, 204800])
                self.assertTrue(all(row["display_state"] == "ON" for row in rows))
                report = args.output.read_text(encoding="utf-8")
                self.assertIn("| RAM RSS trung bình | 150.00 MiB |", report)
                self.assertIn("| RAM RSS P95 | 200.00 MiB |", report)
                self.assertIn("| RAM RSS cao nhất trong các mẫu | 200.00 MiB |", report)
                self.assertIn("| Số lượt lấy mẫu bị loại do OFF/UNKNOWN | 1 |", report)
                self.assertIn("Hoàn tất: phiên XFCE", report)

    def test_display_turns_off_during_read_rejects_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            clock, state = [0.0], ["ON"]
            def wait(seconds):
                clock[0] += seconds
                return False
            def rss(*_):
                state[0] = "OFF"
                return 9000 * 1024
            with mock.patch.object(BENCH, "display_state", side_effect=lambda: state[0]), \
                 mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, 10)), \
                 mock.patch.object(BENCH, "read_rss", side_effect=rss), \
                 mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 6), \
                 mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                 mock.patch("builtins.print"):
                BENCH.collect_locked(args)
            self.assertIn("| Số mẫu hợp lệ | 0 |", args.output.read_text(encoding="utf-8"))

    def test_display_off_entire_run_has_no_fake_zero_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            clock = [0.0]
            def wait(seconds):
                clock[0] += seconds
                return False
            with mock.patch.object(BENCH, "display_state", return_value="OFF"), \
                 mock.patch.object(BENCH, "find_ffmpeg") as target, \
                 mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 6), \
                 mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                 mock.patch("builtins.print"):
                BENCH.collect_locked(args)
            target.assert_not_called()
            report = args.output.read_text(encoding="utf-8")
            self.assertIn("| RAM RSS trung bình | Chưa đủ dữ liệu |", report)
            self.assertIn("| Số mẫu hợp lệ | 0 |", report)

    def test_signal_finalizes_report(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            def stop():
                BENCH.signal.getsignal(BENCH.signal.SIGTERM)(BENCH.signal.SIGTERM, None)
                return None
            with mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "find_ffmpeg", side_effect=stop), \
                 mock.patch.object(BENCH, "same_process", return_value=True), \
                 mock.patch("builtins.print"):
                BENCH.collect_locked(args)
            self.assertIn("Đã dừng bởi signal", args.output.read_text(encoding="utf-8"))

    def test_ffmpeg_restart_and_unreadable_rss_skip_samples_without_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            clock = [0.0]
            def wait(seconds):
                clock[0] += seconds
                return False
            def target():
                if 4 <= clock[0] < 8:
                    return None
                return (123, 10) if clock[0] < 8 else (456, 20)
            def rss(*_):
                if 14 <= clock[0] < 18:
                    return None
                return (100 if clock[0] < 8 else 200) * 1024
            with mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "find_ffmpeg", side_effect=target), \
                 mock.patch.object(BENCH, "read_rss", side_effect=rss), \
                 mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 17), \
                 mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                 mock.patch("builtins.print"):
                BENCH.collect_locked(args)
            report = args.output.read_text(encoding="utf-8")
            self.assertIn("| Số mẫu hợp lệ | 2 |", report)
            self.assertIn("| Số lượt không có FFmpeg/RSS hợp lệ | 2 |", report)
            self.assertIn("| Số instance FFmpeg quan sát được | 2 |", report)
            self.assertIn("| RAM RSS trung bình | 150.00 MiB |", report)

    def test_launcher_uses_own_unit_and_forwards_display(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            with mock.patch.object(BENCH.sys, "platform", "linux"), \
                 mock.patch.object(BENCH.os, "getuid", return_value=1000, create=True), \
                 mock.patch.object(BENCH.Path, "exists", return_value=True), \
                 mock.patch.dict(BENCH.os.environ, {"DISPLAY": ":0", "XAUTHORITY": "/tmp/test-auth"}), \
                 mock.patch.object(BENCH, "find_session", return_value=(77, 99)), \
                 mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, 10)), \
                 mock.patch.object(BENCH, "read_rss", return_value=1024), \
                 mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "command_output") as command, \
                 mock.patch("builtins.print"):
                BENCH.launch(args)
            argv = command.call_args.args[0]
            self.assertEqual(argv[:2], ["systemd-run", "--user"])
            self.assertIn("--unit=screenrec-ram-bench.service", argv)
            self.assertIn("--setenv=DISPLAY=:0", argv)
            self.assertIn("--setenv=XAUTHORITY=/tmp/test-auth", argv)
            self.assertEqual(argv[argv.index("--session-start") + 1], "99")

    def test_launcher_rejects_unknown_display(self):
        with tempfile.TemporaryDirectory() as directory:
            args = args_for(directory)
            with mock.patch.object(BENCH.sys, "platform", "linux"), \
                 mock.patch.object(BENCH.os, "getuid", return_value=1000, create=True), \
                 mock.patch.object(BENCH.Path, "exists", return_value=True), \
                 mock.patch.dict(BENCH.os.environ, {"DISPLAY": ":0"}), \
                 mock.patch.object(BENCH, "find_session", return_value=(77, 99)), \
                 mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, 10)), \
                 mock.patch.object(BENCH, "read_rss", return_value=1024), \
                 mock.patch.object(BENCH, "display_state", return_value="UNKNOWN"), \
                 mock.patch.object(BENCH, "command_output") as command:
                with self.assertRaisesRegex(ValueError, "DPMS"):
                    BENCH.launch(args)
                command.assert_not_called()

    def test_cli_help_and_invalid_interval(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--help"], capture_output=True)
        self.assertEqual(result.returncode, 0)
        for value in ("nan", "inf", "0", "3601"):
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--interval", value], capture_output=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
