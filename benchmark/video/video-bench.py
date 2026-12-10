import csv
import math
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

SERVICE = "screenrec.service"
DURATION = 3600
INTERVAL_NS = 500_000_000
EXPECTED_SAMPLES = DURATION * 1_000_000_000 // INTERVAL_NS
MAX_DELAY_NS = INTERVAL_NS // 2
MAX_PROGRESS_GAP = 1.5
PROGRESS_KEYS = ("frame", "dup_frames", "drop_frames")
stop_requested = False

def log(level, message):
    print(f"[{datetime.now().isoformat(timespec='seconds')}] [video-bench] [{level}] {message}", flush=True)

def request_stop(signum, frame):
    global stop_requested
    stop_requested = True

def get_service():
    result = subprocess.run(["systemctl", "--user", "show", SERVICE, "-p", "ActiveState", "-p", "MainPID", "-p", "InvocationID", "-p", "ControlGroup"], capture_output=True, text=True, check=True, timeout=5)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

def find_recorder(service):
    main_pid = int(service.get("MainPID", "0"))
    if service.get("ActiveState") != "active" or main_pid <= 0:
        raise RuntimeError(f"{SERVICE} is not active")
    result = subprocess.run(["pgrep", "-P", str(main_pid), "-u", str(os.getuid()), "-x", "ffmpeg"], capture_output=True, text=True, timeout=5)
    pids = result.stdout.split()
    if result.returncode != 0 or len(pids) != 1:
        raise RuntimeError("Expected exactly one FFmpeg process")
    pid = int(pids[0])
    arguments = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")
    arguments = [os.fsdecode(argument) for argument in arguments]
    for option in ("-framerate", "-progress", "-segment_list"):
        if option not in arguments:
            raise RuntimeError(f"Missing FFmpeg option: {option}")
    fps = int(arguments[arguments.index("-framerate") + 1])
    progress_file = Path(arguments[arguments.index("-progress") + 1])
    segment_file = Path(arguments[arguments.index("-segment_list") + 1])
    if fps <= 0 or not progress_file.is_absolute() or not segment_file.is_absolute():
        raise RuntimeError("Invalid FFmpeg benchmark configuration")
    if not progress_file.is_file() or not segment_file.is_file():
        raise RuntimeError("Video benchmark data sources unavailable")
    return pid, fps, progress_file, segment_file

def read_progress(file, pending):
    latest = None
    count = 0
    while True:
        position = file.tell()
        line = file.readline()
        if not line.endswith("\n"):
            file.seek(position)
            break
        key, separator, value = line.strip().partition("=")
        if not separator:
            continue
        if key in PROGRESS_KEYS:
            pending[key] = int(value)
        elif key == "progress":
            if all(name in pending for name in PROGRESS_KEYS):
                latest = (pending["frame"], pending["dup_frames"], pending["drop_frames"], value)
                count += 1
            pending.clear()
    return latest, count

def read_segments(segment_file):
    text = segment_file.read_text()
    lines = [line for line in text.splitlines(keepends=True) if line.endswith("\n")]
    segments = []
    names = set()
    for row in csv.reader(lines):
        if len(row) != 3:
            raise RuntimeError("Invalid segment metadata")
        name, start, end = row
        start, end = float(start), float(end)
        if not math.isfinite(start) or not math.isfinite(end) or end < start:
            raise RuntimeError(f"Invalid segment timestamps: {name}")
        if name in names or (segments and start < segments[-1][1]):
            raise RuntimeError(f"Invalid segment sequence: {name}")
        names.add(name)
        segments.append((name, start, end))
    return segments

def wait_baseline(file, pending):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not stop_requested:
        progress, _ = read_progress(file, pending)
        if progress is not None:
            if progress[3] != "continue" or min(progress[:3]) < 0:
                raise RuntimeError("Invalid initial FFmpeg progress")
            return progress, time.monotonic_ns()
        time.sleep(0.1)
    raise RuntimeError("Cannot obtain initial FFmpeg progress")

def collect_samples(file, pending, baseline, started):
    rows = [(0, 0.0, baseline[0], baseline[1], baseline[2], 0)]
    previous = baseline
    empty_slots = missed_slots = 0
    reason = "Duration reached"
    boot_offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns()

    log("INFO", "[STEP 05] Collect video samples")
    log("INFO", "[STEP 06] Validate frame counters and timestamps")

    for slot in range(1, EXPECTED_SAMPLES + 1):
        deadline = started + slot * INTERVAL_NS
        remaining = deadline - time.monotonic_ns()
        if remaining > 0:
            time.sleep(remaining / 1_000_000_000)
        if stop_requested:
            reason = "Stop requested"
            break
        if abs(time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns() - boot_offset) > 100_000_000:
            reason = "System suspend or clock check delayed"
            break
        if time.monotonic_ns() > deadline + MAX_DELAY_NS:
            missed_slots += 1
            continue

        try:
            current, count = read_progress(file, pending)
        except (OSError, ValueError) as error:
            reason = f"Cannot read FFmpeg progress: {error}"
            break

        timestamp = time.monotonic_ns()
        if current is None:
            empty_slots += 1
        elif current[3] != "continue":
            reason = "FFmpeg recording ended"
            break
        elif any(current[i] < previous[i] for i in range(3)):
            reason = "FFmpeg frame counters reset"
            break
        elif timestamp > deadline + MAX_DELAY_NS:
            missed_slots += 1
        else:
            elapsed = (timestamp - started) / 1_000_000_000
            rows.append((slot, elapsed, current[0], current[1], current[2], count))
            previous = current

        if slot % 120 == 0:
            log("INFO", f"Progress: {slot}/{EXPECTED_SAMPLES}, samples={len(rows)-1}, empty={empty_slots}, missed={missed_slots}")

    duration = (time.monotonic_ns() - started) / 1_000_000_000
    return rows, empty_slots, missed_slots, duration, reason

def calculate_metrics(rows):
    if len(rows) < 2:
        return None, None, 0, 0, 0
    first, last = rows[0], rows[-1]
    elapsed = last[1] - first[1]
    frames = last[2] - first[2]
    duplicated = last[3] - first[3]
    dropped = last[4] - first[4]
    input_frames = frames - duplicated + dropped
    actual_fps = frames / elapsed if elapsed > 0 else None
    drop_rate = 100 * dropped / input_frames if frames >= duplicated and input_frames > 0 else None
    return actual_fps, drop_rate, frames, duplicated, dropped

def calculate_gaps(initial_segments, final_segments):
    if final_segments[:len(initial_segments)] != initial_segments:
        raise RuntimeError("Segment list changed during benchmark")
    segments = final_segments[len(initial_segments):]
    gaps = []
    for previous, current in zip(segments, segments[1:]):
        gap_ms = max(0, current[1] - previous[2]) * 1000
        gaps.append((previous[0], current[0], previous[2], current[1], gap_ms))
    total_gap = sum(row[4] for row in gaps) if gaps else None
    return total_gap, segments, gaps

def export_csv(output, rows, segments, gaps, summary):
    tables = [
        ("video-samples.csv", ["sample_id", "elapsed_seconds", "frame", "dup_frames", "drop_frames", "progress_reports"], rows),
        ("video-segments.csv", ["filename", "start_time_seconds", "end_time_seconds"], segments),
        ("video-gaps.csv", ["previous_segment", "next_segment", "previous_end_seconds", "next_start_seconds", "gap_ms"], gaps),
        ("video-summary.csv", ["metric", "value", "unit"], summary)
    ]
    for filename, headers, data in tables:
        with (output / filename).open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(headers)
            writer.writerows(data)

def main():
    log("INFO", "[STEP 01] Initialize benchmark")
    if os.geteuid() == 0:
        raise RuntimeError("Run benchmark as the recording user, not root")
    for command in ("systemctl", "pgrep"):
        if shutil.which(command) is None:
            raise RuntimeError(f"Missing command: {command}")
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)
    os.umask(0o077)
    output = Path(__file__).resolve().parent / "results" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log("OK", f"duration={DURATION}s interval=500ms expected_slots={EXPECTED_SAMPLES}")

    log("INFO", "[STEP 02] Identify recorder")
    service = get_service()
    invocation = service.get("InvocationID", "")
    group = service.get("ControlGroup", "")
    if not invocation or not group or group == "/":
        raise RuntimeError("Cannot identify service invocation or cgroup")
    own_group = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")), None)
    if own_group is None or own_group == group or own_group.startswith(group + "/"):
        raise RuntimeError("Benchmark must run outside the recording cgroup")
    pid, target_fps, progress_file, segment_file = find_recorder(service)
    log("OK", f"service={SERVICE} ffmpeg_pid={pid}")

    log("INFO", "[STEP 03] Identify data sources")
    log("OK", f"target_fps={target_fps}")
    log("OK", f"progress_file={progress_file}")
    log("OK", f"segment_file={segment_file}")
    output.mkdir(parents=True, exist_ok=False)

    log("INFO", "[STEP 04] Collect baseline")
    with progress_file.open("r", encoding="utf-8") as file:
        file.seek(0, os.SEEK_END)
        pending = {}
        baseline, started = wait_baseline(file, pending)
        initial_segments = read_segments(segment_file)
        initial_identity = os.fstat(file.fileno())
        log("OK", f"frame={baseline[0]} duplicated={baseline[1]} dropped={baseline[2]}")
        log("OK", f"existing_segments={len(initial_segments)}")
        rows, empty_slots, missed_slots, duration, reason = collect_samples(file, pending, baseline, started)
        same_progress_file = False
        try:
            final_identity = progress_file.stat()
            same_progress_file = (initial_identity.st_dev, initial_identity.st_ino) == (final_identity.st_dev, final_identity.st_ino)
        except OSError as error:
            log("WARN", f"Cannot verify progress file: {error}")

    final_segments = None
    try:
        final_segments = read_segments(segment_file)
    except (RuntimeError, OSError, ValueError, csv.Error) as error:
        log("WARN", f"Cannot read segment list: {error}")

    same_invocation = False
    try:
        final_service = get_service()
        same_invocation = final_service.get("InvocationID") == invocation and final_service.get("ActiveState") == "active" and final_service.get("ControlGroup") == group
    except (OSError, subprocess.SubprocessError) as error:
        log("WARN", f"Cannot verify service: {error}")

    verified = same_invocation and same_progress_file
    if not verified:
        reason = f"{reason}; recording invocation not verified"
        log("WARN", "Recording service stopped, restarted or changed")

    log("INFO", "[STEP 07] Calculate video metrics")
    actual_fps, drop_rate, frames, duplicated, dropped = calculate_metrics(rows)
    gap_duration = None
    segments = []
    gaps = []

    if verified and final_segments is not None:
        try:
            gap_duration, segments, gaps = calculate_gaps(initial_segments, final_segments)
        except RuntimeError as error:
            log("WARN", str(error))

    if not verified:
        actual_fps = drop_rate = gap_duration = None

    measured = rows[-1][1]
    report_intervals = [current[1] - previous[1] for previous, current in zip(rows, rows[1:])]
    max_report_interval = max(report_intervals, default=0)
    status = "INCOMPLETE"

    if reason == "Duration reached" and verified and len(rows) > 1:
        status = "COMPLETED_WITH_GAPS"
        if measured >= DURATION - MAX_PROGRESS_GAP and max_report_interval <= MAX_PROGRESS_GAP and missed_slots == 0 and actual_fps is not None and drop_rate is not None and gap_duration is not None:
            status = "COMPLETED"

    summary = [
        ("service", SERVICE, ""),
        ("status", status, ""),
        ("reason", reason, ""),
        ("target_fps", target_fps, "FPS"),
        ("actual_recording_fps", actual_fps, "FPS"),
        ("dropped_frame_rate", drop_rate, "%"),
        ("recording_gap_duration", gap_duration, "ms"),
        ("gap_scope", "completed_segment_media_timeline", ""),
        ("total_frames", frames, "count"),
        ("duplicated_frames", duplicated, "count"),
        ("dropped_frames", dropped, "count"),
        ("completed_segments", len(segments), "count"),
        ("evaluated_segment_boundaries", len(gaps), "count"),
        ("target_duration", DURATION, "s"),
        ("actual_duration", duration, "s"),
        ("measured_duration", measured, "s"),
        ("sampling_interval", INTERVAL_NS // 1_000_000, "ms"),
        ("expected_sampling_slots", EXPECTED_SAMPLES, "count"),
        ("collected_samples", len(rows) - 1, "count"),
        ("empty_slots", empty_slots, "count"),
        ("missed_slots", missed_slots, "count"),
        ("max_progress_observation_interval", max_report_interval, "s"),
        ("invocation_id", invocation, ""),
        ("same_invocation", same_invocation, ""),
        ("same_progress_file", same_progress_file, "")
    ]

    log("INFO", "[STEP 08] Export CSV")
    export_csv(output, rows, segments, gaps, summary)
    log("OK", f"output={output}")

    log("INFO", "[STEP 09] Finish benchmark")
    metrics = [("Actual Recording FPS", actual_fps, "FPS"), ("Dropped Frame Rate", drop_rate, "%"), ("Recording Gap Duration", gap_duration, "ms")]
    for name, value, unit in metrics:
        if value is not None:
            log("RESULT", f"{name}: {value:.4f} {unit}")
        else:
            log("WARN", f"{name}: unavailable")
    log("RESULT", f"frames={frames} duplicated={duplicated} dropped={dropped}")
    log("RESULT", f"status={status} samples={len(rows)-1} evaluated_boundaries={len(gaps)}")
    return 0 if status == "COMPLETED" else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, IndexError, csv.Error, subprocess.SubprocessError) as error:
        log("ERROR", str(error))
        raise SystemExit(1)