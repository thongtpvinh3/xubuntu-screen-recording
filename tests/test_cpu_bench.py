import importlib.util
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from argparse import Namespace


SCRIPT = Path(__file__).resolve().parents[1] / "benchmark" / "cpu" / "cpu-bench.py"
SPEC = importlib.util.spec_from_file_location("cpu_bench", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


def log_for(values):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return "\n".join(
        f"[screenrec-metrics] {(start + timedelta(seconds=5 * i)).isoformat()} "
        f"PERF ffmpeg_pid=123 cpu_interval_pct={value} rss_kib=1024 "
        "disk_free_kib=100000 interval_seconds=5"
        for i, value in enumerate(values)
    )


class CpuBenchmarkTests(unittest.TestCase):
    def test_dpms_parser_requires_enabled_and_explicit_monitor_state(self):
        for state in ("Off", "Standby", "Suspend"):
            self.assertEqual(BENCH.parse_display_state(f"DPMS is Enabled\nMonitor is {state}"), "OFF")
        self.assertEqual(BENCH.parse_display_state("DPMS is Enabled\nMonitor is On"), "ON")
        for text in ("", "DPMS is Disabled\nMonitor is On", "DPMS is Enabled",
                     "Monitor is On", "server does not have extension for dpms option"):
            self.assertEqual(BENCH.parse_display_state(text), "UNKNOWN")

    def test_display_probe_failures_do_not_assume_screen_on(self):
        for error in (FileNotFoundError("xset"), BENCH.subprocess.TimeoutExpired("xset", 2)):
            with mock.patch.object(BENCH.subprocess, "run", side_effect=error):
                self.assertEqual(BENCH.display_state(), "UNKNOWN")
        result = BENCH.subprocess.CompletedProcess([], 1, "Monitor is On", "X error")
        with mock.patch.object(BENCH.subprocess, "run", return_value=result):
            self.assertEqual(BENCH.display_state(), "UNKNOWN")

    def test_off_or_unknown_inside_cpu_window_is_excluded_even_if_on_at_endpoints(self):
        for interruption in ("OFF", "UNKNOWN"):
            with self.subTest(interruption=interruption), tempfile.TemporaryDirectory() as directory:
                args = Namespace(output=Path(directory) / "report.md", session_pid=77,
                                 session_start=99, interval=5, scenario="test", context="machine")
                clock = [0.0]

                def wait(seconds):
                    clock[0] += seconds
                    return False

                def cpu():
                    # Large CPU spike belongs only to the rejected window.
                    ticks = int(100 + clock[0] * 100 + (5000 if clock[0] >= 2 else 0))
                    return 123, (10, ticks, 1)

                with mock.patch.object(BENCH, "display_state", side_effect=lambda:
                                       interruption if 2 <= clock[0] < 4 else "ON"), \
                     mock.patch.object(BENCH, "find_ffmpeg", side_effect=cpu), \
                     mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 12), \
                     mock.patch.object(BENCH.os, "sysconf", return_value=100, create=True), \
                     mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                     mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                     mock.patch("builtins.print"):
                    BENCH.collect_locked(args)
                with args.output.with_suffix(".csv").open(newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 1)
                self.assertEqual(float(rows[0]["elapsed_seconds"]), 5)
                self.assertEqual(float(rows[0]["cpu_pct"]), 100)
                self.assertEqual(rows[0]["display_state"], "ON")
                report = args.output.read_text(encoding="utf-8")
                self.assertIn("| Số cửa sổ CPU bị hủy do OFF/UNKNOWN | 1 |", report)
                self.assertIn("| CPU trung bình | 100.00% |", report)
                self.assertIn("| CPU P95 | 100.00% |", report)
                self.assertIn("| CPU cao nhất trong các mẫu | 100.00% |", report)

    def test_screen_off_entire_run_produces_no_cpu_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            args = Namespace(output=Path(directory) / "report.md", session_pid=77,
                             session_start=99, interval=5, scenario="test", context="machine")
            clock = [0.0]
            def wait(seconds):
                clock[0] += seconds
                return False
            with mock.patch.object(BENCH, "display_state", return_value="OFF"), \
                 mock.patch.object(BENCH, "find_ffmpeg") as target, \
                 mock.patch.object(BENCH, "same_process", side_effect=lambda *_: clock[0] < 12), \
                 mock.patch.object(BENCH.os, "sysconf", return_value=100, create=True), \
                 mock.patch.object(BENCH.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(BENCH.threading.Event, "wait", side_effect=wait), \
                 mock.patch("builtins.print"):
                BENCH.collect_locked(args)
            target.assert_not_called()
            report = args.output.read_text(encoding="utf-8")
            self.assertIn("| Số mẫu | 0 |", report)
            self.assertIn("| CPU trung bình | Chưa đủ dữ liệu |", report)

    def test_proc_stat_parentheses_zombie_and_start_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = root / "123"
            process.mkdir()
            fields = ["S", "42"] + ["0"] * 9 + ["100", "50"] + ["0"] * 6 + ["999"]
            (process / "stat").write_text("123 (ffmpeg (test)) " + " ".join(fields))
            self.assertEqual(BENCH.process_sample(123, root), (999, 150, 42))
            fields[0] = "Z"
            (process / "stat").write_text("123 (ffmpeg) " + " ".join(fields))
            self.assertIsNone(BENCH.process_sample(123, root))
            self.assertIsNone(BENCH.process_sample(456, root))

    def test_live_report_weights_actual_interval_and_keeps_short_run(self):
        rows = [("t", 1, 1, 100, 99), ("t", 1, 3, 0, 99)]
        report = BENCH.live_report(rows, "start", "logout", 5, "test", "machine", 2, {(1, 99)})
        self.assertIn("25.00%", report)
        self.assertIn("100.00%", report)
        self.assertIn("Chưa đủ 20 mẫu", report)
        self.assertIn("logout", report)
        empty = BENCH.live_report([], "start", "logout", 5, "test", "machine", 0, set())
        self.assertIn("Chưa đủ dữ liệu", empty)

    def test_live_collects_until_logout_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.md"
            args = Namespace(output=output, session_pid=77, session_start=99,
                             interval=1, scenario="test", context="machine")
            snapshots = iter([(123, (10, 100, 1)), (123, (10, 150, 1)),
                              (456, (11, 500, 1)), None])
            alive = [True]

            def target():
                try:
                    return next(snapshots)
                except StopIteration:
                    alive[0] = False
                    return None

            with mock.patch.object(BENCH, "find_ffmpeg", side_effect=target), \
                 mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "same_process", side_effect=lambda *_: alive[0]), \
                 mock.patch.object(BENCH.os, "sysconf", return_value=100, create=True), \
                 mock.patch.object(BENCH.time, "monotonic", side_effect=range(100)):
                BENCH.collect_locked(args)
            report = output.read_text(encoding="utf-8")
            self.assertIn("Hoàn tất: phiên XFCE", report)
            self.assertIn("| Số mẫu | 1 |", report)
            self.assertIn("| Số instance FFmpeg đã quan sát | 2 |", report)
            self.assertEqual(len(output.with_suffix(".csv").read_text().splitlines()), 2)

    def test_live_finalizes_report_on_sigterm(self):
        with tempfile.TemporaryDirectory() as directory:
            args = Namespace(output=Path(directory) / "report.md", session_pid=77,
                             session_start=99, interval=1, scenario="test", context="machine")

            def stop_during_sample():
                BENCH.signal.getsignal(BENCH.signal.SIGTERM)(BENCH.signal.SIGTERM, None)
                return None

            with mock.patch.object(BENCH, "find_ffmpeg", side_effect=stop_during_sample), \
                 mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH, "same_process", return_value=True), \
                 mock.patch.object(BENCH.os, "sysconf", return_value=100, create=True):
                BENCH.collect_locked(args)
            self.assertIn("Đã dừng bởi signal", args.output.read_text(encoding="utf-8"))

    def test_atomic_write_preserves_previous_report_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.md"
            path.write_text("old", encoding="utf-8")
            with mock.patch.object(BENCH.os, "fsync", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    BENCH.atomic_write(path, "new")
            self.assertEqual(path.read_text(), "old")
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_launcher_runs_separate_user_service_with_session_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            args = Namespace(output=Path(directory) / "report.md", interval=5,
                             scenario="test", context="machine")
            with mock.patch.object(BENCH.sys, "platform", "linux"), \
                 mock.patch.dict(BENCH.os.environ, {"DISPLAY": ":0", "XAUTHORITY": "/tmp/test-auth"}), \
                 mock.patch.object(BENCH, "display_state", return_value="ON"), \
                 mock.patch.object(BENCH.os, "getuid", return_value=1000, create=True), \
                 mock.patch.object(BENCH.Path, "exists", return_value=True), \
                 mock.patch.object(BENCH, "find_session", return_value=(77, 99)), \
                 mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, (10, 100, 1))), \
                 mock.patch.object(BENCH, "command_output") as command, \
                 mock.patch("builtins.print"):
                BENCH.launch_live(args)
            argv = command.call_args.args[0]
            self.assertEqual(argv[:2], ["systemd-run", "--user"])
            self.assertIn("--worker", argv)
            self.assertIn("--service-type=exec", argv)
            self.assertNotIn("--scope", argv)
            self.assertIn("--setenv=DISPLAY=:0", argv)
            self.assertIn("--setenv=XAUTHORITY=/tmp/test-auth", argv)
            self.assertEqual(argv[argv.index("--session-pid") + 1], "77")
            self.assertEqual(argv[argv.index("--session-start") + 1], "99")

    def test_launcher_refuses_unknown_dpms_instead_of_unfiltered_measurement(self):
        args = Namespace(output=Path("unused.md"), interval=5, scenario="test", context="machine")
        with mock.patch.object(BENCH.sys, "platform", "linux"), \
             mock.patch.object(BENCH.os, "getuid", return_value=1000, create=True), \
             mock.patch.object(BENCH.Path, "exists", return_value=True), \
             mock.patch.dict(BENCH.os.environ, {"DISPLAY": ":0"}), \
             mock.patch.object(BENCH, "display_state", return_value="UNKNOWN"), \
             mock.patch.object(BENCH, "find_session", return_value=(77, 99)), \
             mock.patch.object(BENCH, "find_ffmpeg", return_value=(123, (10, 100, 1))), \
             mock.patch.object(BENCH, "command_output") as command:
            with self.assertRaisesRegex(ValueError, "DPMS"):
                BENCH.launch_live(args)
            command.assert_not_called()

    def test_mean_nearest_rank_and_multicore_cpu(self):
        result = BENCH.summarize("unrelated log\n" + log_for(range(10, 210, 10)))
        self.assertEqual(result["mean"], 105)
        self.assertEqual(result["p95"], 190)
        self.assertEqual(result["maximum"], 200)
        self.assertEqual(result["count"], 20)

    def test_p95_rounds_rank_up(self):
        self.assertEqual(BENCH.summarize(log_for(range(1, 22)))["p95"], 20)

    def test_invalid_and_interrupted_logs(self):
        valid = log_for(range(20))
        for log in (
            "", log_for(range(19)),
            valid.replace("cpu_interval_pct=0 ", "cpu_interval_pct=nan "),
            valid.replace("cpu_interval_pct=0 ", "cpu_interval_pct=-1 "),
            valid.replace("cpu_interval_pct=0 ", "cpu_interval_pct=inf "),
            valid.replace("ffmpeg_pid=123", "ffmpeg_pid=456", 1),
            valid.replace("interval_seconds=5", "interval_seconds=10", 1),
            "\n".join(valid.splitlines()[::-1]),
            valid + "\n" + valid.splitlines()[-1],
            valid.replace("2026-01-01T00:00:00+00:00", "2025-12-31T23:00:00+00:00"),
            valid.replace("cpu_interval_pct=0", "bad=0", 1),
            "[screenrec-metrics] t START one\n[screenrec-metrics] t START two\n" + valid,
        ):
            with self.subTest(log=log[:100]):
                with self.assertRaises(ValueError):
                    BENCH.summarize(log)

    def test_cli_writes_report_and_keeps_old_report_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.log"
            report = Path(directory) / "cpu-bench.md"
            source.write_text(log_for(range(10, 210, 10)), encoding="utf-8")
            command = [sys.executable, str(SCRIPT), "--input", str(source),
                       "--scenario", "Synthetic test", "--context", "Test only",
                       "--output", str(report)]
            result = subprocess.run(command, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            content = report.read_text(encoding="utf-8")
            self.assertIn("105.00%", content)
            self.assertIn("190.00%", content)
            self.assertIn("200.00%", content)
            source.write_text("", encoding="utf-8")
            result = subprocess.run(command, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(report.read_text(encoding="utf-8"), content)


if __name__ == "__main__":
    unittest.main()
