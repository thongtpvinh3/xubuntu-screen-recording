import csv
import math
import os
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

SERVICE = "screenrec.service"
CGROUP_ROOT = Path("/sys/fs/cgroup")
DURATION = 3600
INTERVAL_NS = 500_000_000
EXPECTED_SAMPLES = DURATION * 1_000_000_000 // INTERVAL_NS
MAX_DELAY_NS = INTERVAL_NS // 2
MIB = 1024 ** 2
stop_requested = False

def log(level, message):
    print(f"[{datetime.now().isoformat(timespec='seconds')}] [ram-bench] [{level}] {message}", flush=True)

def request_stop(signum, frame):
    global stop_requested
    stop_requested = True

def get_service():
    result = subprocess.run(["systemctl", "--user", "show", SERVICE, "-p", "ActiveState", "-p", "ControlGroup", "-p", "InvocationID"], capture_output=True, text=True, check=True, timeout=5)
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
    memory_file = CGROUP_ROOT / group.lstrip("/") / "memory.current"
    if not memory_file.is_file():
        raise RuntimeError(f"Memory statistics unavailable: {memory_file}")
    return memory_file

def read_sample(memory_file):
    with memory_file.open("r") as file:
        stat = os.fstat(file.fileno())
        before = time.monotonic_ns()
        memory_bytes = int(file.read().strip())
        after = time.monotonic_ns()
    return memory_bytes, (before + after) // 2, (stat.st_dev, stat.st_ino)

def collect_samples(memory_file, identity):
    rows = []
    invalid = missed = 0
    reason = "Duration reached"

    log("INFO", "[STEP 04] Collect memory samples")
    log("INFO", "[STEP 05] Validate memory samples")

    started = time.monotonic_ns()
    boot_offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - started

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
            missed += 1
        else:
            try:
                memory_bytes, timestamp, current_identity = read_sample(memory_file)
            except (OSError, ValueError) as error:
                reason = f"Cannot read memory statistics: {error}"
                invalid += 1
                break

            if current_identity != identity:
                reason = "Service cgroup changed"
                invalid += 1
                break

            if memory_bytes < 0:
                invalid += 1
            elif timestamp > deadline + MAX_DELAY_NS:
                missed += 1
            else:
                elapsed = (timestamp - started) / 1_000_000_000
                memory_mib = memory_bytes / MIB
                rows.append((slot, elapsed, memory_bytes, memory_mib))

        if slot % 120 == 0:
            log("INFO", f"Progress: {slot}/{EXPECTED_SAMPLES}, valid={len(rows)}, invalid={invalid}, missed={missed}")

    duration = (time.monotonic_ns() - started) / 1_000_000_000
    return rows, invalid, missed, duration, reason

def calculate_metrics(rows):
    if not rows:
        return None, None, None
    values = sorted(row[3] for row in rows)
    average = sum(values) / len(values)
    p95 = values[math.ceil(0.95 * len(values)) - 1]
    peak = values[-1]
    return average, p95, peak

def export_csv(output, rows, summary):
    with (output / "ram-samples.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["sample_id", "elapsed_seconds", "memory_bytes", "memory_mib"])
        writer.writerows(rows)

    with (output / "ram-summary.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["metric", "value", "unit"])
        writer.writerows(summary)

def main():
    log("INFO", "[STEP 01] Initialize benchmark")

    if os.geteuid() == 0:
        raise RuntimeError("Run benchmark as the recording user, not root")
    if not (CGROUP_ROOT / "cgroup.controllers").is_file():
        raise RuntimeError("Cgroup v2 is required")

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

    memory_file = find_cgroup(service)
    log("OK", f"service={SERVICE}")
    log("OK", f"memory_file={memory_file}")

    log("INFO", "[STEP 03] Validate data source")
    memory_bytes, _, identity = read_sample(memory_file)
    if memory_bytes < 0:
        raise RuntimeError("Invalid initial memory usage")

    log("OK", f"initial_memory={memory_bytes / MIB:.2f} MiB")
    output.mkdir(parents=True, exist_ok=False)

    rows, invalid, missed, duration, reason = collect_samples(memory_file, identity)

    same_invocation = False
    try:
        final_service = get_service()
        same_invocation = final_service.get("InvocationID") == invocation and final_service.get("ActiveState") == "active" and final_service.get("ControlGroup") == service.get("ControlGroup")
    except (OSError, subprocess.SubprocessError) as error:
        log("WARN", f"Cannot verify final service state: {error}")

    if not same_invocation:
        log("WARN", "Service stopped, restarted or could not be verified")
        reason = f"{reason}; service invocation not verified"

    log("INFO", "[STEP 06] Calculate memory metrics")
    average, p95, peak = calculate_metrics(rows) if same_invocation else (None, None, None)

    status = "INCOMPLETE"
    if reason == "Duration reached" and rows and same_invocation:
        status = "COMPLETED" if len(rows) == EXPECTED_SAMPLES else "COMPLETED_WITH_GAPS"

    summary = [
        ("service", SERVICE, ""),
        ("scope", "cgroup_v2", ""),
        ("data_source", "memory.current", ""),
        ("status", status, ""),
        ("reason", reason, ""),
        ("average_memory_usage", average, "MiB"),
        ("p95_memory_usage", p95, "MiB"),
        ("peak_memory_usage", peak, "MiB"),
        ("target_duration", DURATION, "s"),
        ("actual_duration", duration, "s"),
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

    log("INFO", "[STEP 07] Export CSV")
    export_csv(output, rows, summary)
    log("OK", f"output={output}")

    log("INFO", "[STEP 08] Finish benchmark")
    if average is not None:
        log("RESULT", f"Average Memory Usage: {average:.2f} MiB")
        log("RESULT", f"P95 Memory Usage: {p95:.2f} MiB")
        log("RESULT", f"Peak Memory Usage: {peak:.2f} MiB")
    else:
        log("WARN", "No verified memory statistics available")

    log("RESULT", f"status={status} reason={reason} valid={len(rows)} invalid={invalid} missed={missed}")
    return 0 if status == "COMPLETED" else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        log("ERROR", str(error))
        raise SystemExit(1)