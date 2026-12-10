# Kiểm tra các điều kiện cần thiết trước khi hệ thống ghi hình hoạt động
#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="/etc/screenrec/screenrec.conf"
CONFIG_ONLY=0

log() {
    printf '[check-env] [%s] %s\n' "$1" "$2"
}

fail() {
    log "ERROR" "[Exit $1] $2" >&2
    exit "$1"
}

# Hướng dẫn sử dụng
usage() {
    echo "Usage: check-env.sh [--config PATH] [--config-only] [--help]"
    echo "  --config PATH   File cấu hình khác file mặc định"
    echo "  --config-only   Chỉ kiểm tra cấu hình"
    echo "  --help          Hiển thị hướng dẫn sử dụng"
}

# kiểm tra một biến cấu hình có phải là số nguyên không âm và nằm trong khoảng giá trị cho phép hay không
require_integer() {
    local key=$1 min=$2 max=$3
    local value=${!key-}
    [[ "$value" =~ ^[0-9]{1,8}$ ]] || fail 10 "$key must be an integer"
    (( 10#$value >= min && 10#$value <= max )) || fail 10 "$key must be between $min and $max"
}

# kiểm tra định dạng bitrate và chuyển đổi giá trị bitrate về đơn vị bit/s (bps)
bitrate_to_bps() {
    local key=$1 value=${!1-}
    [[ "$value" =~ ^([1-9][0-9]{0,7})([kKmM])$ ]] || fail 10 "Invalid bitrate format: $key=$value"
    local quantity=${BASH_REMATCH[1]}
    case "${BASH_REMATCH[2]}" in
        k|K) echo "$((quantity * 1000))" ;;
        m|M) echo "$((quantity * 1000000))" ;;
    esac
}

# Bước 1: Đọc và xử lý tham số dòng lệnh
log "INFO" "[STEP 01] Parse arguments"
while (($#)); do
    case "$1" in
        --config)
            (($# >= 2)) || fail 10 "--config requires a path"
            CONFIG_FILE=$2
            shift 2
            ;;
        --config-only)
            CONFIG_ONLY=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            fail 10 "Unknown argument: $1"
            ;;
    esac
done

[[ "$CONFIG_FILE" == */* ]] || CONFIG_FILE="./$CONFIG_FILE"
log "OK" "Arguments parsed: config=$CONFIG_FILE config_only=$CONFIG_ONLY"

########################################################################################
#   Bước 2: Kiểm tra tính an toàn, quyền truy cập và nạp file cấu hình
########################################################################################

log "INFO" "[STEP 02] Load configuration"
[[ -f "$CONFIG_FILE" && -r "$CONFIG_FILE" && ! -L "$CONFIG_FILE" ]] || fail 10 "Invalid configuration file: $CONFIG_FILE"

config_uid=$(stat -c '%u' -- "$CONFIG_FILE") || fail 10 "Cannot read configuration owner"
config_mode=$(stat -c '%a' -- "$CONFIG_FILE") || fail 10 "Cannot read configuration permissions"

[[ "$config_uid" =~ ^[0-9]+$ ]] || fail 10 "Invalid configuration owner"
[[ "$config_mode" =~ ^[0-7]{3,4}$ ]] || fail 10 "Invalid configuration permissions"
[[ "$config_uid" == 0 || "$config_uid" == "$EUID" ]] || fail 10 "Configuration must belong to root or current user"
(( (8#$config_mode & 0022) == 0 )) || fail 10 "Configuration must not be writable by group or others"

source "$CONFIG_FILE" || fail 10 "Cannot load configuration"
log "OK" "Configuration loaded: $CONFIG_FILE"

########################################################################################
#   Bước 3: Kiểm tra tính hợp lệ của các biến cấu hình
########################################################################################
log "INFO" "[STEP 03] Validate configuration"

[[ -n "${SCREENREC_DIR:-}" && "$SCREENREC_DIR" == /* && "$SCREENREC_DIR" == *[!/]* ]] || fail 10 "SCREENREC_DIR must be an absolute non-root path"
[[ "$SCREENREC_DIR" != *$'\n'* && "$SCREENREC_DIR" != *$'\r'* ]] || fail 10 "SCREENREC_DIR contains invalid characters"

case "$SCREENREC_DIR/" in
    */../*|*/./*) fail 10 "SCREENREC_DIR contains unsafe path components" ;;
esac

require_integer SCREENREC_FPS 1 60
require_integer SCREENREC_GOP_SECONDS 1 10
require_integer SCREENREC_SEGMENT_SECONDS 10 86400
require_integer SCREENREC_RETENTION_DAYS 1 365
require_integer SCREENREC_METRICS_INTERVAL_SECONDS 5 3600
require_integer SCREENREC_SESSION_POLL_SECONDS 1 60
require_integer SCREENREC_X11_READY_ATTEMPTS 1 120
require_integer SCREENREC_X11_READY_INTERVAL_SECONDS 1 30

case "${SCREENREC_PRESET:-}" in
    ultrafast|superfast|veryfast|faster|fast|medium|slow|slower|veryslow|placebo) ;;
    *) fail 10 "Invalid SCREENREC_PRESET" ;;
esac

bitrate=$(bitrate_to_bps SCREENREC_BITRATE)
maxrate=$(bitrate_to_bps SCREENREC_MAXRATE)
bufsize=$(bitrate_to_bps SCREENREC_BUFSIZE)

(( bitrate >= 100000 && bitrate <= 50000000 )) || fail 10 "SCREENREC_BITRATE must be between 100k and 50M"
(( maxrate >= bitrate && maxrate <= 50000000 )) || fail 10 "SCREENREC_MAXRATE must be >= BITRATE and <= 50M"
(( bufsize >= maxrate && bufsize <= 200000000 )) || fail 10 "SCREENREC_BUFSIZE must be >= MAXRATE and <= 200M"

gop_seconds=$((10#$SCREENREC_GOP_SECONDS))
segment_seconds=$((10#$SCREENREC_SEGMENT_SECONDS))

(( gop_seconds <= segment_seconds )) || fail 10 "GOP interval cannot exceed segment duration"

if (( segment_seconds % gop_seconds != 0 )); then
    log "WARN" "Segment duration is not a multiple of GOP seconds" >&2
fi

log "OK" "Video: fps=$SCREENREC_FPS preset=$SCREENREC_PRESET bitrate=$SCREENREC_BITRATE maxrate=$SCREENREC_MAXRATE"
log "OK" "Storage: directory=$SCREENREC_DIR segment=${SCREENREC_SEGMENT_SECONDS}s retention=${SCREENREC_RETENTION_DAYS}d"
log "OK" "Configuration validated"
if (( CONFIG_ONLY )); then
    log "OK" "Configuration-only check completed"
    exit 0
fi

########################################################################################
#   Bước 4: Kiểm tra quyền exec của user
########################################################################################
log "INFO" "[STEP 04] Check execution context"

(( EUID != 0 )) || fail 50 "Full environment check must not run as root"
log "OK" "Execution context verified: uid=$EUID"

########################################################################################
#   Bước 5: Kiểm tra các command cần thiết và khả năng hỗ trợ x11grab, libx264 của FFmpeg
########################################################################################
log "INFO" "[STEP 05] Check dependencies"

for cmd in ffmpeg ffprobe xdpyinfo pgrep id df awk stat timeout; do
    command -v "$cmd" >/dev/null 2>&1 || fail 20 "Missing command: $cmd"
done

log "OK" "Required commands available"

ffmpeg -hide_banner -devices 2>/dev/null | awk '$2 == "x11grab" && substr($1, 1, 1) == "D" {found=1} END {exit !found}' || fail 20 "FFmpeg does not support x11grab"
ffmpeg -hide_banner -encoders 2>/dev/null | awk '$2 == "libx264" && substr($1, 1, 1) == "V" {found=1} END {exit !found}' || fail 20 "FFmpeg does not support libx264"

log "OK" "FFmpeg supports x11grab and libx264"

########################################################################################
#   Bước 6: Kiểm tra phiên XFCE/X11 và khả năng kết nối tới X server
########################################################################################
log "INFO" "[STEP 06] Check desktop session"

if [[ -n "${XDG_SESSION_TYPE:-}" ]]; then
    [[ "${XDG_SESSION_TYPE,,}" == x11 ]] || fail 30 "Unsupported session type: $XDG_SESSION_TYPE"
fi

[[ -n "${DISPLAY:-}" ]] || fail 30 "DISPLAY is not configured"

if [[ -n "${XDG_CURRENT_DESKTOP:-}" ]]; then
    [[ ":${XDG_CURRENT_DESKTOP^^}:" == *":XFCE:"* ]] || fail 30 "Unsupported desktop: $XDG_CURRENT_DESKTOP"
fi

if [[ -n "${XAUTHORITY:-}" ]]; then
    [[ -r "$XAUTHORITY" ]] || fail 30 "Cannot read XAUTHORITY: $XAUTHORITY"
fi

timeout 5s xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 || fail 30 "Cannot connect to X11 display: $DISPLAY"
pgrep -u "$EUID" -x xfce4-session >/dev/null 2>&1 || fail 30 "XFCE session not found"

log "OK" "XFCE/X11 session verified: display=$DISPLAY"

log "INFO" "[STEP 07] Check storage"

record_dir=$SCREENREC_DIR
while [[ "$record_dir" == */ ]]; do
    record_dir=${record_dir%/}
done

[[ -d "$record_dir" && ! -L "$record_dir" ]] || fail 40 "Invalid recording directory: $SCREENREC_DIR"
[[ -r "$record_dir" && -w "$record_dir" && -x "$record_dir" ]] || fail 40 "Insufficient recording directory permissions"

record_uid=$(stat -c '%u' -- "$record_dir") || fail 40 "Cannot read recording directory owner"
record_mode=$(stat -c '%a' -- "$record_dir") || fail 40 "Cannot read recording directory permissions"

[[ "$record_uid" == "$EUID" ]] || fail 40 "Recording directory must belong to current user"
[[ "$record_mode" =~ ^[0-7]{3,4}$ ]] || fail 40 "Invalid recording directory permissions"
(( (8#$record_mode & 0077) == 0 )) || fail 40 "Recording directory must not expose group or other permissions"

free_kib=$(LC_ALL=C df -Pk -- "$record_dir" | awk 'NR == 2 {print $4}') || fail 40 "Cannot determine available disk space"

[[ "$free_kib" =~ ^[0-9]+$ ]] || fail 40 "Invalid available disk space"
(( free_kib > 0 )) || fail 40 "Recording filesystem has no available space"

free_mib=$((free_kib / 1024))

if (( free_kib < 1048576 )); then
    log "WARN" "Available disk space is below 1 GiB: ${free_mib} MiB" >&2
fi

log "OK" "Recording directory verified: $SCREENREC_DIR"
log "OK" "Storage: mode=$record_mode available=${free_mib} MiB"
log "OK" "ALL CHECKS PASSED"

exit 0
