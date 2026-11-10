#!/usr/bin/env python3
"""Observe recorder I/O and segment close windows until XFCE logout (Linux)."""

import argparse
import csv
import ctypes
from datetime import datetime
import fnmatch
import importlib.util
import math
import os
from pathlib import Path
import re
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time


# Reuse the project's tested session/DPMS/discovery helpers; no pip packages.
HELPER = Path(__file__).resolve().parents[1] / "ram" / "ram-bench.py"
SPEC = importlib.util.spec_from_file_location("screenrec_io_helpers", HELPER)
CORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)
UNIT = "screenrec-io-bench.service"
MIB = 1024 * 1024
COLUMNS = ["timestamp", "begin", "end", "elapsed", "ffmpeg_pid", "write_mib_s",
           "wchar_mib_s", "read_mib_s", "disk_write_mib_s", "disk_busy_pct"]


def read_process_io(pid, start, proc_root=Path("/proc")):
    if CORE.process_identity(pid, proc_root) != start:
        return None
    try:
        fields = dict(line.split(":", 1) for line in (proc_root / str(pid) / "io").read_text().splitlines())
        result = {key: int(fields[key]) for key in ("write_bytes", "wchar", "read_bytes")}
        if min(result.values()) < 0 or CORE.process_identity(pid, proc_root) != start:
            return None
        return result
    except (OSError, ValueError, KeyError):
        return None


def recording_target(pid):
    arguments = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    for argument in reversed(arguments):
        path = Path(os.fsdecode(argument))
        if path.is_absolute() and path.name.startswith("screen_") and path.suffix == ".mp4":
            pattern = re.sub(r"%[A-Za-z]", "*", path.name)
            return path.parent.resolve(), pattern
    raise ValueError("Không tìm thấy output template screen_*.mp4 trong command line FFmpeg")


def device_stat_path(directory, sys_root=Path("/sys/dev/block")):
    device = directory.stat().st_dev
    path = sys_root / f"{os.major(device)}:{os.minor(device)}" / "stat"
    return path if path.is_file() else None


def read_device(path):
    if path is None:
        return None
    try:
        fields = [int(value) for value in path.read_text().split()]
        if len(fields) < 11 or min(fields) < 0:
            return None
        return {"sectors_written": fields[6], "io_ms": fields[9]}
    except (OSError, ValueError):
        return None


def rates(previous, current):
    """Do not join process counters across a restart or a rejected display window."""
    elapsed = current["time"] - previous["time"]
    if elapsed <= 0:
        return None
    result = {key: None for key in COLUMNS}
    result.update(timestamp=current["timestamp"], begin=previous["time"], end=current["time"],
                  elapsed=elapsed, ffmpeg_pid=current["identity"][0] if current["identity"] else None)
    if (previous["identity"] == current["identity"] and previous["io"] is not None
            and current["io"] is not None):
        deltas = {key: current["io"][key] - previous["io"][key] for key in current["io"]}
        if min(deltas.values()) >= 0:
            for source, column in (("write_bytes", "write_mib_s"), ("wchar", "wchar_mib_s"),
                                   ("read_bytes", "read_mib_s")):
                result[column] = deltas[source] / elapsed / MIB
    if previous["disk"] is not None and current["disk"] is not None:
        sectors = current["disk"]["sectors_written"] - previous["disk"]["sectors_written"]
        busy_ms = current["disk"]["io_ms"] - previous["disk"]["io_ms"]
        if sectors >= 0 and busy_ms >= 0:
            result["disk_write_mib_s"] = sectors * 512 / elapsed / MIB
            result["disk_busy_pct"] = busy_ms / (elapsed * 1000) * 100
    return result if any(result[key] is not None for key in COLUMNS[5:]) else None


def summarize(rows, column):
    selected = [row for row in rows if row[column] is not None]
    if not selected:
        return None
    values = sorted(row[column] for row in selected)
    duration = sum(row["elapsed"] for row in selected)
    return {"mean": sum(row[column] * row["elapsed"] for row in selected) / duration,
            "p95": values[math.ceil(.95 * len(values)) - 1], "maximum": max(values),
            "count": len(values), "duration": duration}


def segment_window(rows, event, seconds):
    low, high = event["monotonic"] - seconds, event["monotonic"] + seconds
    selected = [row for row in rows if row["end"] > low and row["begin"] < high]
    coverage = sum(max(0, min(high, row["end"]) - max(low, row["begin"])) for row in selected)
    def peak(column):
        values = [row[column] for row in selected if row[column] is not None]
        return max(values) if values else None
    return coverage, peak("write_mib_s"), peak("disk_write_mib_s"), peak("disk_busy_pct")


def parse_notifications(data):
    offset, names = 0, []
    while offset + 16 <= len(data):
        _watch, mask, _cookie, length = struct.unpack_from("iIII", data, offset)
        if offset + 16 + length > len(data):
            raise ValueError("inotify event bị cắt ngắn")
        name = os.fsdecode(data[offset + 16:offset + 16 + length].split(b"\0", 1)[0])
        offset += 16 + length
        if mask & 0x4000:
            raise ValueError("inotify queue overflow: sự kiện segment có thể bị mất")
        if mask & (0x400 | 0x800 | 0x8000):
            raise ValueError("Thư mục ghi hình bị xóa/di chuyển hoặc watch không còn hoạt động")
        if mask & 0x8 and not mask & 0x40000000:
            names.append(name)
    if offset != len(data):
        raise ValueError("inotify header không đầy đủ")
    return names


class SegmentWatch:
    def __init__(self, directory):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        if libc.inotify_add_watch(self.fd, os.fsencode(directory), 0x8 | 0x400 | 0x800) < 0:
            error = ctypes.get_errno()
            os.close(self.fd)
            raise OSError(error, "inotify_add_watch")

    def drain(self):
        names = []
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return names
            if not data:
                return names
            names.extend(parse_notifications(data))

    def close(self):
        os.close(self.fd)


def render(rows, events, started, reason, args, info):
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    def number(value):
        return "N/A" if value is None else f"{value:.3f}"
    table = []
    for column, title, unit in (
        ("write_mib_s", "FFmpeg write_bytes", "MiB/s"),
        ("wchar_mib_s", "FFmpeg wchar (logical write)", "MiB/s"),
        ("read_mib_s", "FFmpeg read_bytes", "MiB/s"),
        ("disk_write_mib_s", "Block device ghi tổng", "MiB/s"),
        ("disk_busy_pct", "Block device busy ước lượng", "%"),
    ):
        summary = summarize(rows, column)
        values = [number(summary[key]) if summary else "N/A" for key in ("mean", "p95", "maximum")]
        table.append(f"| {title} ({unit}) | {' | '.join(values)} | {summary['count'] if summary else 0} |")
    segment_rows = []
    for event in events:
        coverage, process_peak, disk_peak, busy_peak = segment_window(rows, event, args.window)
        segment_rows.append(f"| {cell(event['timestamp'])} | {cell(event['file'])} | {coverage:.1f}/{2 * args.window:g} | "
                            f"{number(process_peak)} | {number(disk_peak)} | {number(busy_peak)} |")
    if not segment_rows:
        segment_rows.append("| Chưa quan sát được CLOSE_WRITE | — | — | — | — | — |")
    return f"""# Báo cáo benchmark I/O

| Nội dung | Giá trị |
|---|---|
| Trạng thái | {cell(reason)} |
| Bắt đầu / cập nhật | {started} / {datetime.now().astimezone().isoformat()} |
| Kịch bản | {cell(args.scenario)} |
| Context | {cell(args.context)} |
| Thư mục video | {cell(args.recordings_dir)} |
| Device stat | {cell(info['device'] or 'Không có block stats; chỉ đo tiến trình')} |
| Chu kỳ / cửa sổ quanh close | {args.interval}s / ±{args.window}s |
| Số khoảng có dữ liệu | {len(rows)} |
| Khoảng bị hủy bởi OFF/UNKNOWN | {info['excluded']} |
| Lượt thiếu FFmpeg/process I/O | {info['missing']} |
| Sự kiện CLOSE_WRITE phù hợp tên output | {len(events)} |

## Tải ghi khi màn hình bật

| Chỉ số | Trung bình theo thời gian | P95 nearest rank | Cao nhất | Số mẫu |
|---|---:|---:|---:|---:|
{chr(10).join(table)}

## Quanh thời điểm đóng segment

Chọn các khoảng đo giao với ±{args.window}s quanh lúc nhận CLOSE_WRITE.
Coverage chỉ là thời gian có mẫu, không chứng minh đủ mẫu cho từng chỉ số.
Coverage thấp ở đầu/cuối lượt đo hoặc khi màn hình tắt phải được ghi nhận.

| Nhận sự kiện | File | Coverage giây | FFmpeg write peak MiB/s | Device write peak MiB/s | Device busy peak % |
|---|---|---:|---:|---:|---:|
{chr(10).join(segment_rows)}

## Phương pháp và giới hạn

- `write_bytes` từ `/proc/PID/io`: lượng ghi được kernel quy cho FFmpeg tại
  lúc dirty page, không phải số byte đã bền vững trên ổ. Không trừ cancelled_write_bytes.
- `wchar` là logical write, gồm cả log/FD khác; `read_bytes` là read accounting.
- Block stats theo st_dev của filesystem video: delta sectors_written × 512;
  busy = delta io_ms / thời gian thực. Bao gồm mọi tiến trình và cả đọc/ghi
  trong busy; không được quy toàn bộ tải này cho recorder hay coi là ngưỡng bão hòa SSD.
- Không cộng partition/parent/dm để tránh đếm đôi. Filesystem mạng, overlay,
  tmpfs hoặc kernel không hỗ trợ có thể không có device stats: hiển thị N/A.
- Trung bình có trọng số thời gian; P95 theo mẫu. Peak là đỉnh của khoảng đo,
  không phải đỉnh tức thời. Dưới 20 mẫu chưa đủ đại diện cho P95.
- DPMS OFF/UNKNOWN hủy baseline cả process và device; bật lại lấy mốc mới.
  Không nối counter giữa hai instance FFmpeg, không gán dữ liệu thiếu bằng 0.
- CLOSE_WRITE chỉ là mốc đóng một write FD của file, không chứng minh muxer
  đã hoàn tất mọi việc hay dữ liệu đã flush xuống ổ; không đo thời gian finalize chính xác.
- Watch không đọc nội dung video. Chỉ nhận tên khớp template FFmpeg quan sát
  được. Mốc nhận có sai số polling và có thể có nhiều FD đóng; gộp theo tên file.
- Writeback trễ có thể nằm ngoài cửa sổ. Khi logout/user manager dừng, segment
  cuối hoặc phần sau sự kiện có thể chưa được quan sát đầy đủ.
- CSV mẫu và events CSV nằm cạnh báo cáo. Checkpoint mỗi 30 giây và lúc dừng;
  I/O của chính benchmark có thể xuất hiện trong device stats nếu cùng thiết bị.
  Nên đặt output trên tmpfs để giảm nhiễu. Không fsync video hoặc chủ động tạo tải.
- Chỉ lọc tắt màn hình qua DPMS; không bảo đảm bắt mọi chuyển đổi ngắn, nút
  nguồn vật lý, screensaver chỉ đen hình hoặc từng màn hình riêng.
- SIGKILL/mất điện có thể để lại checkpoint đang đo. Chưa có ngưỡng đạt/chưa đạt.
"""


def collect_locked(args):
    stopped, received = threading.Event(), []
    rows, events, seen, patterns = [], [], set(), set()
    previous = None
    started = datetime.now().astimezone().isoformat()
    reason = "Đang đo"
    device = device_stat_path(args.recordings_dir)
    info = {"device": device, "excluded": 0, "missing": 0}
    handlers = {}
    watch = SegmentWatch(args.recordings_dir)

    def stop(signum, _frame):
        received.append(signum)
        stopped.set()

    def checkpoint():
        CORE.atomic_write(args.output, render(rows, events, started, reason, args, info))

    def scan_events(writer):
        for name in watch.drain():
            if name not in seen and any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
                seen.add(name)
                event = {"timestamp": datetime.now().astimezone().isoformat(),
                         "monotonic": time.monotonic(), "file": name}
                events.append(event)
                writer.writerow(event)

    signals = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    for signum in signals:
        handlers[signum] = signal.signal(signum, stop)
    try:
        checkpoint()
        last_checkpoint = time.monotonic()
        with args.output.with_suffix(".csv").open("w", newline="", encoding="utf-8") as raw, \
             args.output.with_name(args.output.stem + "-events.csv").open("w", newline="", encoding="utf-8") as log:
            writer, event_writer = csv.DictWriter(raw, COLUMNS), csv.DictWriter(log, ["timestamp", "monotonic", "file"])
            writer.writeheader()
            event_writer.writeheader()
            while CORE.same_process(args.session_pid, args.session_start) and not stopped.is_set():
                scan_events(event_writer)
                if CORE.display_state() != "ON":
                    if previous is not None:
                        info["excluded"] += 1
                    previous = None
                else:
                    identity = CORE.find_ffmpeg()
                    io = None
                    if identity is not None:
                        try:
                            directory, pattern = recording_target(identity[0])
                        except OSError:
                            identity = None  # FFmpeg may exit during discovery.
                        else:
                            if directory != args.recordings_dir:
                                raise ValueError("Recorder đổi thư mục video; cần chạy lại benchmark")
                            patterns.add(pattern)
                            io = read_process_io(*identity)
                    if io is None:
                        info["missing"] += 1
                    current = {"time": time.monotonic(), "timestamp": datetime.now().astimezone().isoformat(),
                               "identity": identity, "io": io, "disk": read_device(device)}
                    if CORE.display_state() != "ON":
                        if previous is not None:
                            info["excluded"] += 1
                        previous = None
                    else:
                        row = rates(previous, current) if previous is not None else None
                        if row is not None:
                            rows.append(row)
                            writer.writerow(row)
                        previous = current
                if time.monotonic() - last_checkpoint >= 30:
                    raw.flush()
                    log.flush()
                    checkpoint()
                    last_checkpoint = time.monotonic()
                deadline = time.monotonic() + args.interval
                while CORE.same_process(args.session_pid, args.session_start) and not stopped.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    stopped.wait(min(1, remaining))
                    scan_events(event_writer)
                    if CORE.display_state() != "ON" and previous is not None:
                        info["excluded"] += 1
                        previous = None
            scan_events(event_writer)
            reason = ("Hoàn tất: phiên XFCE kết thúc" if not CORE.same_process(args.session_pid, args.session_start)
                      else f"Dừng bởi signal {received[-1] if received else 'unknown'}")
    except Exception as error:
        reason = f"Lỗi: {error}"
        raise
    finally:
        try:
            checkpoint()
        finally:
            watch.close()
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def collect(args):
    import fcntl

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Đã có benchmark ghi vào báo cáo này") from error
        collect_locked(args)


def launch(args):
    if sys.platform != "linux" or not Path("/proc/self/stat").exists() or os.getuid() == 0:
        raise ValueError("Chạy trên Xubuntu/Linux bằng user desktop, không dùng sudo")
    session_pid, session_start = CORE.find_session()
    target = CORE.find_ffmpeg()
    if target is None or read_process_io(*target) is None:
        raise ValueError("Cần screenrec.service có FFmpeg và quyền đọc /proc/PID/io")
    directory, _pattern = recording_target(target[0])
    args.recordings_dir = directory
    if not os.environ.get("DISPLAY") or CORE.display_state() == "UNKNOWN":
        raise ValueError("Cần X11/DPMS hoạt động; kiểm tra xset -q, DISPLAY và XAUTHORITY")
    args.output = args.output.resolve()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=args.output.parent):
        pass
    probe = SegmentWatch(directory)
    probe.close()
    CORE.command_output([
        "systemd-run", "--user", f"--unit={UNIT}", "--collect", "--service-type=exec",
        f"--setenv=DISPLAY={os.environ['DISPLAY']}", f"--setenv=XAUTHORITY={os.environ.get('XAUTHORITY', '')}",
        "--property=TimeoutStopSec=10s", "--", sys.executable, str(Path(__file__).resolve()),
        "--worker", "--session-pid", str(session_pid), "--session-start", str(session_start),
        "--recordings-dir", str(directory), "--interval", str(args.interval), "--window", str(args.window),
        "--output", str(args.output), "--scenario", args.scenario, "--context", args.context,
    ])
    print(f"Đã chạy benchmark I/O nền đến khi logout: {args.output}")
    print(f"Dừng sớm: systemctl --user stop {UNIT}")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=1, help="Sample interval (0.2-60 seconds)")
    parser.add_argument("--window", type=float, default=5, help="Seconds before/after CLOSE_WRITE (1-60)")
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("io-bench.md"))
    parser.add_argument("--scenario", default="Ghi màn hình và chuyển segment")
    parser.add_argument("--context", default="Chưa khai báo; bổ sung loại ổ/VM, filesystem và cấu hình video")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--session-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--session-start", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--recordings-dir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if not math.isfinite(args.interval) or not .2 <= args.interval <= 60:
            raise ValueError("interval phải nằm trong 0.2–60 giây")
        if not math.isfinite(args.window) or not 1 <= args.window <= 60:
            raise ValueError("window phải nằm trong 1–60 giây")
        if args.interval > args.window:
            raise ValueError("interval không được lớn hơn window khi đánh giá peak quanh segment")
        if args.worker:
            if not args.session_pid or args.session_start is None or args.recordings_dir is None:
                raise ValueError("Thiếu thông tin worker")
            if not os.environ.get("XAUTHORITY"):
                os.environ.pop("XAUTHORITY", None)
            collect(args)
        else:
            launch(args)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Không chạy được benchmark I/O: {error}\n")


if __name__ == "__main__":
    main()
