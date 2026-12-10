#!/usr/bin/env python3
import csv
import math
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

SERVICE = "screenrec.service"
CGROUP_ROOT = Path("/sys/fs/cgroup")
DURATION = 3600
INTERVAL_NS = 500_000_000
EXPECTED_SAMPLES = DURATION * 1_000_000_000 // INTERVAL_NS
stop_requested = False


class Sample(NamedTuple):
    usage_usec: int
    timestamp_ns: int
    identity: tuple


def log(level, message):
    print(f"[{datetime.now().isoformat(timespec='seconds')}] [cpu-bench] [{level}] {message}", flush=True)


# Tiếp nhận tín hiệu dừng benchmark an toàn.
def request_stop(signum, frame):
    global stop_requested
    stop_requested = True


def get_service():
    result = subprocess.run(["systemctl", "--user", "show", SERVICE, "-p", "ActiveState,ControlGroup,InvocationID"],
                            capture_output=True, text=True, check=True, timeout=5)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def find_cgroup(service):
    group = service.get("ControlGroup", "")
    if service.get("ActiveState") != "active" or not group.startswith("/") or group == "/":
        raise RuntimeError(f"{SERVICE} is not active or has no valid cgroup")
    own_group = next(
        (line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")), None)
    if own_group is None:
        raise RuntimeError("Cannot determine benchmark cgroup")
    if own_group == group or own_group.startswith(group + "/"):
        raise RuntimeError("Benchmark must run outside the target cgroup")
    cpu_stat = CGROUP_ROOT / group.lstrip("/") / "cpu.stat"
    if not cpu_stat.is_file():
        raise RuntimeError(f"CPU statistics unavailable: {cpu_stat}")
    return cpu_stat


# Đọc CPU ticks, process starttime và timestamp
def read_sample(cpu_stat):
    with cpu_stat.open("r") as file:
        stat = os.fstat(file.fileno())
        before = time.monotonic_ns()
        data = dict(line.split() for line in file)
        after = time.monotonic_ns()
    return Sample(int(data["usage_usec"]), (before + after) // 2, (stat.st_dev, stat.st_ino))


# Tính CPU Usage giữa hai mẫu
def calculate_sample(previous, current, clk_tck, cpu_count):
    if previous is None or current.pid != previous.pid or current.start_ticks != previous.start_ticks:
        return None
    elapsed = (current.timestamp_ns - previous.timestamp_ns) / 1_000_000_000
    ticks = current.cpu_ticks - previous.cpu_ticks
    if not 0.25 <= elapsed <= 0.75 or ticks < 0:
        return None
    usage = 100 * ticks / (clk_tck * elapsed * cpu_count)
    return ticks, elapsed, usage


# Quản lý quá trình lấy mẫu trong 60 phút
def collect_samples(cpu_stat, baseline, cpu_count):
    rows = []
    invalid = missed = 0
    started = baseline.timestamp_ns
    identity = baseline.identity
    boot_offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns()
    reason = "Duration reached"

    log("INFO", "[STEP 04] Collect CPU samples")
    log("INFO", "[STEP 05] Validate CPU samples")

    for slot in range(1, EXPECTED_SAMPLES + 1):
        deadline = started + slot * INTERVAL_NS
        remaining = deadline - time.monotonic_ns()
        if remaining > 0:
            time.sleep(remaining / 1_000_000_000)
        now = time.monotonic_ns()

        if stop_requested:
            reason = "Stop requested"
            break
        if os.sysconf("SC_NPROCESSORS_ONLN") != cpu_count:
            reason = "Logical CPU count changed"
            break
        if abs(time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns() - boot_offset) > 100_000_000:
            reason = "System suspend or clock check delayed"
            break
        if now >= deadline + INTERVAL_NS:
            missed += 1
            baseline = None
            continue

        try:
            current = read_sample(cpu_stat)
        except (OSError, ValueError, KeyError) as error:
            reason = f"Cannot read service CPU statistics: {error}"
            break

        if current.identity != identity:
            reason = "Service cgroup changed"
            break

        if baseline is None:
            invalid += 1
            baseline = current
            continue

        elapsed = (current.timestamp_ns - baseline.timestamp_ns) / 1_000_000_000
        delta_usec = current.usage_usec - baseline.usage_usec
        baseline = current

        if delta_usec < 0:
            reason = "CPU counter reset"
            break
        if not 0.25 <= elapsed <= 0.75:
            invalid += 1
            continue

        cpu_usage = 100 * delta_usec / (1_000_000 * elapsed * cpu_count)
        elapsed_total = (current.timestamp_ns - started) / 1_000_000_000
        rows.append((slot, elapsed_total, current.usage_usec, delta_usec, elapsed, cpu_usage))

        if slot % 120 == 0:
            log("INFO", f"Progress: {slot}/{EXPECTED_SAMPLES}, valid={len(rows)}, invalid={invalid}, missed={missed}")

    duration = (time.monotonic_ns() - started) / 1_000_000_000
    return rows, invalid, missed, duration, reason


# Tính Average, P95 và Peak CPU Usage.
def calculate_metrics(rows, cpu_count):
    if not rows:
        return None, None, None
    total_usec = sum(row[3] for row in rows)
    total_elapsed = sum(row[4] for row in rows)
    values = sorted(row[5] for row in rows)
    average = 100 * total_usec / (1_000_000 * total_elapsed * cpu_count)
    p95 = values[math.ceil(0.95 * len(values)) - 1]
    peak = values[-1]
    return average, p95, peak


# Xuất kết quả và dữ liệu đo ra CSV
def export_csv(output, rows, summary):
    with (output / "cpu-samples.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["sample_id", "elapsed_seconds", "usage_usec", "delta_usec", "interval_seconds", "cpu_usage_pct"])
        writer.writerows(rows)
    with (output / "cpu-summary.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["metric", "value", "unit"])
        writer.writerows(summary)


def main():
    log("INFO", "[STEP 01] Initialize benchmark")

    if os.geteuid() == 0:
        raise RuntimeError("Run benchmark as the recording user, not root")
    if not (CGROUP_ROOT / "cgroup.controllers").is_file():
        raise RuntimeError("Cgroup v2 is required")

    cpu_count = os.sysconf("SC_NPROCESSORS_ONLN")
    if cpu_count <= 0:
        raise RuntimeError("Invalid logical CPU count")

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)

    os.umask(0o077)
    output = Path(__file__).resolve().parent / "results" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log("OK", f"duration={DURATION}s interval=500ms logical_cpus={cpu_count}")

    log("INFO", "[STEP 02] Identify service cgroup")
    service = get_service()
    invocation = service.get("InvocationID", "")
    if not invocation:
        raise RuntimeError("Cannot determine service invocation")
    cpu_stat = find_cgroup(service)
    log("OK", f"service={SERVICE}")
    log("OK", f"cpu_stat={cpu_stat}")
    output.mkdir(parents=True, exist_ok=False)

    log("INFO", "[STEP 03] Collect baseline")
    baseline = read_sample(cpu_stat)
    log("OK", f"initial_usage_usec={baseline.usage_usec}")

    rows, invalid, missed, duration, reason = collect_samples(cpu_stat, baseline, cpu_count)

    same_invocation = False
    try:
        final_service = get_service()
        same_invocation = final_service.get("InvocationID") == invocation and final_service.get("ActiveState") == "active"
    except (OSError, subprocess.SubprocessError) as error:
        log("WARN", f"Cannot verify final service state: {error}")

    if not same_invocation:
        log("WARN", "Service stopped, restarted or could not be verified")
        reason = f"{reason}; service invocation not verified"

    log("INFO", "[STEP 06] Calculate CPU metrics")
    average, p95, peak = calculate_metrics(rows, cpu_count) if same_invocation else (None, None, None)
    measured = sum(row[4] for row in rows)

    status = "INCOMPLETE"
    if reason == "Duration reached" and rows and same_invocation:
        status = "COMPLETED" if len(rows) == EXPECTED_SAMPLES else "COMPLETED_WITH_GAPS"

    summary = [
        ("service", SERVICE, ""),
        ("scope", "cgroup_v2", ""),
        ("status", status, ""),
        ("reason", reason, ""),
        ("average_cpu_usage", average, "%"),
        ("p95_cpu_usage", p95, "%"),
        ("peak_cpu_usage", peak, "%"),
        ("target_duration", DURATION, "s"),
        ("actual_duration", duration, "s"),
        ("measured_duration", measured, "s"),
        ("sampling_interval", INTERVAL_NS // 1_000_000, "ms"),
        ("expected_samples", EXPECTED_SAMPLES, "count"),
        ("valid_samples", len(rows), "count"),
        ("invalid_samples", invalid, "count"),
        ("missed_samples", missed, "count"),
        ("unprocessed_samples", EXPECTED_SAMPLES - len(rows) - invalid - missed, "count"),
        ("logical_cpu_count", cpu_count, "count"),
        ("invocation_id", invocation, ""),
        ("same_invocation", same_invocation, "")
    ]

    log("INFO", "[STEP 07] Export CSV")
    export_csv(output, rows, summary)
    log("OK", f"output={output}")

    log("INFO", "[STEP 08] Finish benchmark")
    if average is not None:
        log("RESULT", f"Average CPU Usage: {average:.2f}%")
        log("RESULT", f"P95 CPU Usage: {p95:.2f}%")
        log("RESULT", f"Peak CPU Usage: {peak:.2f}%")
    else:
        log("WARN", "No verified CPU statistics available")

    log("RESULT", f"status={status} reason={reason} valid={len(rows)} invalid={invalid} missed={missed}")
    return 0 if status == "COMPLETED" else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        log("ERROR", str(error))
        raise SystemExit(1)
