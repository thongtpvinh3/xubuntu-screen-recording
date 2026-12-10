import csv
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

SERVICE = "screenrec.service"
CGROUP_ROOT = Path("/sys/fs/cgroup")
BLOCK_ROOT = Path("/sys/dev/block")
DURATION = 3600
INTERVAL_NS = 500_000_000
EXPECTED_SAMPLES = DURATION * 1_000_000_000 // INTERVAL_NS
MIB = 1024 ** 2
GIB = 1024 ** 3
stop_requested = False

class Sample(NamedTuple):
    writes: dict
    busy_ms: int
    timestamp_ns: int
    identity: tuple

def log(level, message):
    print(f"[{datetime.now().isoformat(timespec='seconds')}] [io-bench] [{level}] {message}", flush=True)

def request_stop(signum, frame):
    global stop_requested
    stop_requested = True

def get_service():
    result = subprocess.run(["systemctl", "--user", "show", SERVICE, "-p", "ActiveState", "-p", "ControlGroup", "-p", "InvocationID", "-p", "MainPID"], capture_output=True, text=True, check=True, timeout=5)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

def find_cgroup(service):
    group = service.get("ControlGroup", "")
    if service.get("ActiveState") != "active" or not group.startswith("/") or group == "/":
        raise RuntimeError(f"{SERVICE} is not active or has no valid cgroup")
    own_group = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")), None)
    if own_group is None:
        raise RuntimeError("Cannot determine benchmark cgroup")
    if own_group == group or own_group.startswith(group + "/"):
        raise RuntimeError("Benchmark must run outside the target cgroup")
    io_file = CGROUP_ROOT / group.lstrip("/") / "io.stat"
    if not io_file.is_file():
        raise RuntimeError(f"I/O statistics unavailable: {io_file}")
    return io_file

def find_recorder(service):
    main_pid = int(service.get("MainPID", "0"))
    if main_pid <= 0:
        raise RuntimeError("Invalid recorder PID")
    result = subprocess.run(["pgrep", "-P", str(main_pid), "-u", str(os.getuid()), "-x", "ffmpeg"], capture_output=True, text=True, check=True, timeout=5)
    pids = result.stdout.split()
    if len(pids) != 1:
        raise RuntimeError("Expected exactly one FFmpeg process")
    pid = int(pids[0])
    arguments = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")
    template = Path(os.fsdecode(arguments[-1]))
    match = re.fullmatch(r"screen_%Y-%m-%d_%H-%M-%S_(\d+_\d+)\.mp4", template.name)
    if not template.is_absolute() or match is None or not template.parent.is_dir():
        raise RuntimeError("Invalid recording output template")
    return pid, template.parent, f"screen_*_{match.group(1)}.mp4"

def find_disk(device):
    path = (BLOCK_ROOT / device).resolve(strict=True)
    disk = path.parent if (path / "partition").exists() else path
    slaves = disk / "slaves"
    if "/virtual/block/" in str(disk) or (slaves.is_dir() and any(slaves.iterdir())):
        raise RuntimeError(f"Unsupported stacked or virtual block device: {device}")
    if not (disk / "stat").is_file():
        raise RuntimeError(f"Block statistics unavailable: {device}")
    return disk

def validate_devices(devices):
    disks = set()
    for device in devices:
        disk = find_disk(device)
        if disk in disks:
            raise RuntimeError(f"Potential duplicate I/O accounting on {disk.name}")
        disks.add(disk)

def read_sample(io_file, disk_file):
    before = time.monotonic_ns()
    with io_file.open("r") as file:
        io_identity = os.fstat(file.fileno())
        writes = {}
        for line in file:
            fields = line.split()
            counters = dict(field.split("=", 1) for field in fields[1:])
            writes[fields[0]] = int(counters["wbytes"])
    with disk_file.open("r") as file:
        disk_identity = os.fstat(file.fileno())
        busy_ms = int(file.read().split()[9])
    after = time.monotonic_ns()
    if not writes or any(value < 0 for value in writes.values()) or busy_ms < 0:
        raise RuntimeError("Invalid or unavailable I/O counters")
    identity = (io_identity.st_dev, io_identity.st_ino, disk_identity.st_dev, disk_identity.st_ino)
    return Sample(writes, busy_ms, (before + after) // 2, identity)

def collect_samples(io_file, disk_file, baseline, started):
    rows = []
    devices = set(baseline.writes)
    identity = baseline.identity
    invalid = missed = 0
    reason = "Duration reached"
    boot_offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns()
    log("INFO", "[STEP 05] Collect I/O samples")
    log("INFO", "[STEP 06] Validate I/O samples")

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
        if time.monotonic_ns() >= deadline + INTERVAL_NS:
            missed += 1
            baseline = None
            continue

        try:
            current = read_sample(io_file, disk_file)
        except (OSError, ValueError, KeyError, IndexError, RuntimeError) as error:
            reason = f"Cannot read I/O statistics: {error}"
            invalid += 1
            break

        if current.identity != identity:
            reason = "Service cgroup or block device changed"
            invalid += 1
            break
        devices.update(current.writes)

        if baseline is None:
            baseline = current
            invalid += 1
            continue

        elapsed = (current.timestamp_ns - baseline.timestamp_ns) / 1_000_000_000
        if any(device not in current.writes or current.writes[device] < value for device, value in baseline.writes.items()):
            reason = "Write counter reset or device disappeared"
            invalid += 1
            break

        delta_bytes = sum(current.writes.values()) - sum(baseline.writes.values())
        delta_busy_ms = current.busy_ms - baseline.busy_ms
        baseline = current

        if delta_busy_ms < 0:
            reason = "Disk busy counter reset"
            invalid += 1
            break
        if not 0.25 <= elapsed <= 0.75:
            invalid += 1
            continue

        throughput = delta_bytes / (MIB * elapsed)
        busy_pct = 100 * delta_busy_ms / (1000 * elapsed)
        elapsed_total = (current.timestamp_ns - started) / 1_000_000_000
        rows.append((slot, elapsed_total, delta_bytes, delta_busy_ms, elapsed, throughput, busy_pct))

        if slot % 120 == 0:
            log("INFO", f"Progress: {slot}/{EXPECTED_SAMPLES}, valid={len(rows)}, invalid={invalid}, missed={missed}")

    duration = (time.monotonic_ns() - started) / 1_000_000_000
    return rows, devices, invalid, missed, duration, reason

def video_snapshot(directory, pattern):
    files = {}
    for path in directory.glob(pattern):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            files[path] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return files

def open_videos(pid):
    files = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            files.add(Path(os.readlink(fd)))
        except FileNotFoundError:
            continue
    return files

def calculate_storage(pid, directory, pattern, initial_files, end_wall_ns):
    videos = []
    open_before = open_videos(pid)
    final_files = video_snapshot(directory, pattern)
    open_after = open_videos(pid)
    active_files = open_before | open_after
    candidates = set(final_files) - set(initial_files) - active_files

    for path in sorted(candidates):
        info = final_files[path]
        if info[3] > end_wall_ns or info[4] > end_wall_ns:
            continue
        result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True, timeout=15, check=True)
        duration = float(result.stdout.strip())
        if not math.isfinite(duration) or duration <= 0 or info[2] <= 0:
            raise RuntimeError(f"Invalid video size or duration: {path.name}")
        videos.append((path.name, info[2], duration))
        log("INFO", f"Completed video: {path.name} size={info[2] / MIB:.2f}MiB duration={duration:.2f}s")

    verified_files = video_snapshot(directory, pattern)
    for name, _, _ in videos:
        path = directory / name
        if verified_files.get(path) != final_files[path]:
            raise RuntimeError(f"Video changed during verification: {name}")

    if not videos:
        return None, videos
    total_bytes = sum(video[1] for video in videos)
    total_duration = sum(video[2] for video in videos)
    storage_rate = total_bytes * 3600 / (GIB * total_duration)
    return storage_rate, videos

def calculate_metrics(rows):
    if not rows:
        return None, None
    total_bytes = sum(row[2] for row in rows)
    total_busy_ms = sum(row[3] for row in rows)
    total_elapsed = sum(row[4] for row in rows)
    throughput = total_bytes / (MIB * total_elapsed)
    busy_pct = 100 * total_busy_ms / (1000 * total_elapsed)
    return throughput, busy_pct

def export_csv(output, rows, videos, summary):
    tables = [
        ("io-samples.csv", ["sample_id", "elapsed_seconds", "delta_write_bytes", "delta_busy_ms", "interval_seconds", "write_throughput_mib_s", "disk_busy_pct"], rows),
        ("io-videos.csv", ["filename", "size_bytes", "duration_seconds"], videos),
        ("io-summary.csv", ["metric", "value", "unit"], summary)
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
    if not (CGROUP_ROOT / "cgroup.controllers").is_file():
        raise RuntimeError("Cgroup v2 is required")
    for command in ("systemctl", "pgrep", "findmnt", "ffprobe"):
        if shutil.which(command) is None:
            raise RuntimeError(f"Missing command: {command}")
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)

    os.umask(0o077)
    output = Path(__file__).resolve().parent / "results" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log("OK", f"duration={DURATION}s interval={INTERVAL_NS // 1_000_000}ms expected_samples={EXPECTED_SAMPLES}")

    log("INFO", "[STEP 02] Identify service cgroup")
    service = get_service()
    invocation = service.get("InvocationID", "")
    if not invocation:
        raise RuntimeError("Cannot determine service invocation")
    io_file = find_cgroup(service)
    log("OK", f"io_file={io_file}")

    log("INFO", "[STEP 03] Identify recording storage")
    pid, directory, pattern = find_recorder(service)
    filesystem = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "--target", str(directory)], capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    if filesystem not in ("ext2", "ext4", "xfs", "f2fs"):
        raise RuntimeError(f"Unsupported filesystem: {filesystem}")
    device_id = directory.stat().st_dev
    device = f"{os.major(device_id)}:{os.minor(device_id)}"
    disk = find_disk(device)
    disk_file = disk / "stat"
    log("OK", f"ffmpeg_pid={pid} directory={directory}")
    log("OK", f"filesystem={filesystem} disk={disk.name} device={device}")

    output.mkdir(parents=True, exist_ok=False)
    log("INFO", "[STEP 04] Collect baseline")
    baseline = read_sample(io_file, disk_file)
    validate_devices(baseline.writes)
    started = baseline.timestamp_ns
    start_wall_ns = time.time_ns()
    initial_files = video_snapshot(directory, pattern)
    log("OK", f"initial_write_bytes={sum(baseline.writes.values())} initial_busy_ms={baseline.busy_ms}")
    log("OK", f"existing_session_videos={len(initial_files)}")

    rows, devices, invalid, missed, duration, reason = collect_samples(io_file, disk_file, baseline, started)
    end_wall_ns = time.time_ns()

    log("INFO", "[STEP 07] Calculate I/O metrics")
    same_invocation = False
    try:
        final_service = get_service()
        same_invocation = final_service.get("InvocationID") == invocation and final_service.get("ActiveState") == "active" and final_service.get("ControlGroup") == service.get("ControlGroup")
    except (OSError, subprocess.SubprocessError) as error:
        log("WARN", f"Cannot verify final service state: {error}")

    throughput, busy_pct = calculate_metrics(rows)
    write_status = "AVAILABLE" if throughput is not None else "UNAVAILABLE"
    try:
        validate_devices(devices)
    except (RuntimeError, OSError) as error:
        throughput = None
        write_status = "UNAVAILABLE"
        log("WARN", str(error))

    if not same_invocation:
        throughput = None
        write_status = "UNAVAILABLE"
        reason = f"{reason}; service invocation not verified"
        log("WARN", "Service stopped, restarted or could not be verified")

    storage_rate = None
    videos = []
    storage_reason = "Service invocation not verified"

    if same_invocation:
        try:
            if abs((end_wall_ns - start_wall_ns) / 1_000_000_000 - duration) > 1:
                raise RuntimeError("Wall clock changed during benchmark")
            final_pid, final_directory, final_pattern = find_recorder(final_service)
            if (final_pid, final_directory, final_pattern) != (pid, directory, pattern):
                raise RuntimeError("Recording process or output template changed")
            storage_rate, videos = calculate_storage(pid, directory, pattern, initial_files, end_wall_ns)
            storage_reason = "Completed videos verified" if videos else "No completed video within benchmark"
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
            storage_reason = str(error)
            log("WARN", f"Storage metric unavailable: {error}")

    measured = sum(row[4] for row in rows)
    status = "INCOMPLETE"
    if reason == "Duration reached" and rows and same_invocation:
        status = "COMPLETED" if len(rows) == EXPECTED_SAMPLES and throughput is not None and storage_rate is not None else "COMPLETED_WITH_GAPS"

    summary = [
        ("service", SERVICE, ""),
        ("status", status, ""),
        ("reason", reason, ""),
        ("write_throughput", throughput, "MiB/s"),
        ("disk_busy_time", busy_pct, "%"),
        ("storage_consumption_rate", storage_rate, "GiB/h"),
        ("write_status", write_status, ""),
        ("storage_reason", storage_reason, ""),
        ("recording_directory", str(directory), ""),
        ("filesystem", filesystem, ""),
        ("disk_device", disk.name, ""),
        ("io_devices", ";".join(sorted(devices)), ""),
        ("total_write_bytes", sum(row[2] for row in rows) if throughput is not None else None, "bytes"),
        ("total_busy_time", sum(row[3] for row in rows), "ms"),
        ("video_count", len(videos), "count"),
        ("total_video_size", sum(video[1] for video in videos), "bytes"),
        ("total_video_duration", sum(video[2] for video in videos), "s"),
        ("target_duration", DURATION, "s"),
        ("actual_duration", duration, "s"),
        ("measured_duration", measured, "s"),
        ("sampling_interval", INTERVAL_NS // 1_000_000, "ms"),
        ("expected_samples", EXPECTED_SAMPLES, "count"),
        ("valid_samples", len(rows), "count"),
        ("invalid_samples", invalid, "count"),
        ("missed_samples", missed, "count"),
        ("unprocessed_samples", EXPECTED_SAMPLES - len(rows) - invalid - missed, "count"),
        ("sample_coverage", 100 * len(rows) / EXPECTED_SAMPLES, "%"),
        ("invocation_id", invocation, ""),
        ("same_invocation", same_invocation, "")
    ]

    log("INFO", "[STEP 08] Export CSV")
    export_csv(output, rows, videos, summary)
    log("OK", f"output={output}")

    log("INFO", "[STEP 09] Finish benchmark")
    for name, value, unit in (("Write Throughput", throughput, "MiB/s"), ("Disk Busy Time", busy_pct, "%"), ("Storage Consumption Rate", storage_rate, "GiB/h")):
        if value is not None:
            log("RESULT", f"{name}: {value:.4f} {unit}")
        else:
            log("WARN", f"{name}: unavailable")
    log("RESULT", f"status={status} valid={len(rows)} invalid={invalid} missed={missed}")
    return 0 if status == "COMPLETED" else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        log("ERROR", str(error))
        raise SystemExit(1)