Chạy các file python benchmark trong vòng 60p

* Kiểm tra dependency
```shell
python3 --version
ffmpeg -version
ffprobe -version
systemctl --version
pgrep --version
findmnt --version
```

* Kiểm tra cgroupv2
```shell
stat -fc %T /sys/fs/cgroup
```

* Kiểm tra cấu hình phần cứng
```shell
lscpu
free -h
lsblk -o NAME,MODEL,SIZE,ROTA,FSTYPE,MOUNTPOINT
uname -r
cat /etc/os-release
```

* kiểm tra cấu hình record
```shell
cat /etc/screenrec/screenrec.conf
```

* Khởi động service:
```shell
systemctl --user start screenrec.service
```

* Kiểm tra trạng thái service:
```shell
systemctl --user status screenrec.service
systemd-cgls --user-unit screenrec.service
```

* Kiểm tra nguồn dữ liệu benchmark:
```shell
CGROUP=$(systemctl --user show screenrec.service -p ControlGroup --value)
echo "$CGROUP"
cat "/sys/fs/cgroup${CGROUP}/cpu.stat"
cat "/sys/fs/cgroup${CGROUP}/memory.current"
cat "/sys/fs/cgroup${CGROUP}/io.stat"
ls -lh "$XDG_RUNTIME_DIR/screenrec-video"
tail -n 20 "$XDG_RUNTIME_DIR"/screenrec-video/*.progress
```

* Khởi chạy benchmark
```shell
systemd-run --user --unit=screenrec-cpu-bench python3 "$PWD/benchmark/cpu/cpu-bench.py"
systemd-run --user --unit=screenrec-ram-bench python3 "$PWD/benchmark/ram/ram-bench.py"
systemd-run --user --unit=screenrec-io-bench python3 "$PWD/benchmark/io/io-bench.py"
systemd-run --user --unit=screenrec-video-bench python3 "$PWD/benchmark/video/video-bench.py"
```
Hoặc
```shell
for target in cpu ram io video; do
    systemd-run --user --unit="screenrec-${target}-bench" python3 "$PWD/benchmark/$target/$target-bench.py" || break
done
```

* Theo dõi quá trình benchmark:
```shell
systemctl --user list-units 'screenrec-*-bench.service'
journalctl --user -u screenrec-cpu-bench -u screenrec-ram-bench -u screenrec-io-bench -u screenrec-video-bench -f
```

* Lấy kết quả benchmark:

```shell
for target in cpu ram io video; do
    echo "========== ${target^^} BENCHMARK =========="
    FILE=$(find "benchmark/$target/results" -name "$target-summary.csv" -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -n 1 | cut -d' ' -f2-)
    if [ -n "$FILE" ]; then
        column -s, -t "$FILE"
    else
        echo "No benchmark results found"
    fi
    echo
done
```
