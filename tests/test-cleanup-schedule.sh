#!/usr/bin/env bash
# Isolated schedule/validation tests. No real video is deleted.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
LAB=$(mktemp -d)
trap 'rm -rf -- "$LAB"' EXIT
mkdir -p "$LAB/bin" "$LAB/scripts" "$LAB/videos"
for script in check-env.sh cleanup.sh; do
  tr -d '\r' < "$ROOT/scripts/$script" > "$LAB/scripts/$script"
  chmod +x "$LAB/scripts/$script"
done
tr -d '\r' < "$ROOT/config/screenrec.conf" > "$LAB/base.conf"
export TEST_LAB="$LAB"
export TEST_REAL_DATE
TEST_REAL_DATE=$(command -v date)

# Stub ownership/mode for portability to Git Bash on Windows.
# These tests exercise schedule decisions and real config validation,
# not Linux filesystem permissions or lock contention. find is stubbed
# to prevent deletion; flock is stubbed because Git Bash lacks util-linux.
cat > "$LAB/bin/stat" <<'STUB'
#!/usr/bin/env bash
case "$2" in
  %u) id -u ;;
  %a) printf '700\n' ;;
  *) exit 1 ;;
esac
STUB
cat > "$LAB/bin/date" <<'STUB'
#!/usr/bin/env bash
if [[ "${1:-}" == '+%H %M' ]]; then
  cat "$TEST_LAB/clock"
else
  exec "$TEST_REAL_DATE" "$@"
fi
STUB
cat > "$LAB/bin/find" <<'STUB'
#!/usr/bin/env bash
printf 'find called\n' >> "$TEST_LAB/calls"
STUB
cat > "$LAB/bin/logger" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
cat > "$LAB/bin/flock" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
chmod +x "$LAB/bin/"*
export PATH="$LAB/bin:$PATH"

configure() {
  cp "$LAB/base.conf" "$LAB/test.conf"
  printf '\nSCREENREC_DIR="%s/videos"\n' "$LAB" >> "$LAB/test.conf"
  printf 'SCREENREC_CLEANUP_HOUR="%s"\nSCREENREC_CLEANUP_MINUTE="%s"\n' \
    "$1" "$2" >> "$LAB/test.conf"
}
validate() {
  "$LAB/scripts/check-env.sh" --config "$LAB/test.conf" --config-only > "$LAB/output" 2>&1
}
expect_invalid() {
  local status=0
  validate || status=$?
  [[ "$status" == 10 ]] || { cat "$LAB/output"; echo "Expected config error 10, got $status"; exit 1; }
}
cleanup() {
  "$LAB/scripts/cleanup.sh" --config "$LAB/test.conf" "$@" > "$LAB/output" 2>&1 \
    || { cat "$LAB/output"; exit 1; }
}

for value in 24 -1 abc ''; do
  configure "$value" 0
  expect_invalid
done
for value in 60 -1 abc ''; do
  configure 3 "$value"
  expect_invalid
done
for pair in '0 0' '23 59' '08 09'; do
  read -r hour minute <<< "$pair"
  configure "$hour" "$minute"
  validate
done

printf '08 09\n' > "$LAB/clock"
configure 8 10
cleanup --scheduled
[[ ! -e "$LAB/calls" ]] || exit 1

# Live config edits are picked up by the next invocation without reinstall.
configure 08 09
cleanup --scheduled
[[ $(wc -l < "$LAB/calls") == 1 ]] || exit 1

configure 8 10
cleanup --scheduled
[[ $(wc -l < "$LAB/calls") == 1 ]] || exit 1

# Login/manual cleanup bypasses the daily gate; dry-run still works.
cleanup --dry-run
[[ $(wc -l < "$LAB/calls") == 2 ]] || exit 1

# Older configs without schedule keys retain the original 03:00 default.
sed '/^SCREENREC_CLEANUP_\(HOUR\|MINUTE\)=/d' "$LAB/base.conf" > "$LAB/test.conf"
printf '\nSCREENREC_DIR="%s/videos"\n' "$LAB" >> "$LAB/test.conf"
printf '03 00\n' > "$LAB/clock"
validate
cleanup --scheduled
[[ $(wc -l < "$LAB/calls") == 3 ]] || exit 1
printf 'PASS: validation, boundaries, leading zeros, schedule changes, manual cleanup, legacy defaults\n'
