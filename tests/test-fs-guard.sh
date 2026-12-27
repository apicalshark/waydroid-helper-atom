#!/usr/bin/env bash
set -euo pipefail

# Automated tests for runtime/AppRun FS guard, WAYDROID_AIO_HOME resolution,
# slot lookup, and Launcher-first vs direct --instance routing.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
APPRUN="$REPO_ROOT/runtime/AppRun"

TMPDIR_TEST="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_TEST"' EXIT

PASS_COUNT=0
FAIL_COUNT=0

pass() {
    PASS_COUNT=$((PASS_COUNT + 1))
    printf '  [PASS] %s\n' "$1"
}

fail() {
    FAIL_COUNT=$((FAIL_COUNT + 1))
    printf '  [FAIL] %s\n' "$1" >&2
}

# Create mock bin directory for stat & findmnt
MOCK_BIN="$TMPDIR_TEST/mock-bin"
mkdir -p "$MOCK_BIN"

cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
printf '%s\n' "${MOCK_FS_TYPE:-ext4}"
EOF
chmod +x "$MOCK_BIN/stat"

cat > "$MOCK_BIN/findmnt" <<'EOF'
#!/bin/sh
printf '%s\n' "${MOCK_MOUNT_OPTS:-rw,relatime}"
EOF
chmod +x "$MOCK_BIN/findmnt"

run_fs_guard() {
    local fs_type="$1"
    local mount_opts="$2"
    local target="$TMPDIR_TEST/fs-target"
    mkdir -p "$target"
    PATH="$MOCK_BIN:$PATH" \
    MOCK_FS_TYPE="$fs_type" \
    MOCK_MOUNT_OPTS="$mount_opts" \
    WAYDROID_AIO_NO_GUI=1 \
    WAYDROID_AIO_SOURCE_ONLY=1 \
    sh -c '. "$1"; check_posix_fs "$2"' _ "$APPRUN" "$target" >/dev/null 2>&1
}

printf 'Running FS guard tests...\n'

for allowed_fs in "ext2/ext3" "ext4" "btrfs" "xfs" "f2fs" "zfs" "tmpfs" "overlayfs"; do
    if run_fs_guard "$allowed_fs" "rw,relatime"; then
        pass "Allows POSIX filesystem: $allowed_fs"
    else
        fail "Expected $allowed_fs on rw,relatime to be allowed"
    fi
done

for rejected_fs in "fuseblk" "ntfs" "vfat" "exfat" "msdos" "fuse" "cifs" "unknown"; do
    if ! run_fs_guard "$rejected_fs" "rw,relatime"; then
        pass "Rejects non-POSIX filesystem: $rejected_fs"
    else
        fail "Expected $rejected_fs to be rejected"
    fi
done

if ! run_fs_guard "ext4" "rw,noexec,relatime"; then
    pass "Rejects noexec mount on ext4"
else
    fail "Expected noexec mount to be rejected"
fi

if ! run_fs_guard "btrfs" "rw,nodev,relatime"; then
    pass "Rejects nodev mount on btrfs"
else
    fail "Expected nodev mount to be rejected"
fi

printf 'Running WAYDROID_AIO_HOME resolution tests...\n'

# 1. Explicit env override
resolved=$(
    WAYDROID_AIO_HOME="/custom/aio-home" \
    APPIMAGE="$TMPDIR_TEST/Waydroid-AIO.AppImage" \
    WAYDROID_AIO_SOURCE_ONLY=1 \
    sh -c '. "$1"; resolve_aio_home' _ "$APPRUN"
)
if [[ "$resolved" == "/custom/aio-home" ]]; then
    pass "WAYDROID_AIO_HOME env override takes precedence"
else
    fail "Expected /custom/aio-home, got '$resolved'"
fi

# 2. Sibling waydroid-aio.portable directory
mkdir -p "$TMPDIR_TEST/portable-case/waydroid-aio.portable"
# shellcheck disable=SC2016
resolved=$(
    env -u WAYDROID_AIO_HOME \
    APPIMAGE="$TMPDIR_TEST/portable-case/Waydroid-AIO.AppImage" \
    XDG_DATA_HOME="$TMPDIR_TEST/xdg-data" \
    WAYDROID_AIO_SOURCE_ONLY=1 \
    sh -c '. "$1"; resolve_aio_home' _ "$APPRUN"
)
if [[ "$resolved" == "$TMPDIR_TEST/portable-case/waydroid-aio.portable" ]]; then
    pass "Sibling waydroid-aio.portable directory detected"
else
    fail "Expected sibling portable dir, got '$resolved'"
fi

# 3. Default XDG_DATA_HOME fallback
# shellcheck disable=SC2016
resolved=$(
    env -u WAYDROID_AIO_HOME -u APPIMAGE \
    XDG_DATA_HOME="$TMPDIR_TEST/xdg-data" \
    WAYDROID_AIO_SOURCE_ONLY=1 \
    sh -c '. "$1"; resolve_aio_home' _ "$APPRUN"
)
if [[ "$resolved" == "$TMPDIR_TEST/xdg-data/waydroid-aio" ]]; then
    pass "Default XDG_DATA_HOME/waydroid-aio fallback works"
else
    fail "Expected $TMPDIR_TEST/xdg-data/waydroid-aio, got '$resolved'"
fi

printf 'Running AppRun end-to-end routing tests...\n'

# Build a fake AppDir to test Launcher-first (no pkexec) and --instance (single pkexec)
FAKE_APPDIR="$TMPDIR_TEST/FakeAppDir"
mkdir -p "$FAKE_APPDIR/bin" "$FAKE_APPDIR/share/dbus-1/system.d"
cp "$REPO_ROOT/runtime/dbus/id.waydro.Container.conf" "$FAKE_APPDIR/share/dbus-1/system.d/id.waydro.Container.conf"

HELPER_LOG="$TMPDIR_TEST/helper.log"
PKEXEC_LOG="$TMPDIR_TEST/pkexec.log"

cat > "$FAKE_APPDIR/bin/waydroid-aio" <<EOF
#!/bin/sh
printf 'ARGS=%s\nHOME=%s\nPOOL=%s\nINST=%s\nDIR=%s\nSLOT=%s\nAPPDIR_ENV=%s\n' \
    "\$*" "\$WAYDROID_AIO_HOME" "\$WAYDROID_AIO_IMAGE_POOL" \
    "\$WAYDROID_AIO_INSTANCE" "\$WAYDROID_AIO_INSTANCE_DIR" "\$WAYDROID_AIO_SLOT" \
    "\${WAYDROID_AIO_APPDIR:-}" > "$HELPER_LOG"
EOF
chmod +x "$FAKE_APPDIR/bin/waydroid-aio"

cat > "$FAKE_APPDIR/bin/waydroid" <<'EOF'
#!/bin/sh
echo "Session: STOPPED"
echo "Container service: STOPPED"
EOF
chmod +x "$FAKE_APPDIR/bin/waydroid"

ln -sf "$(command -v python3)" "$FAKE_APPDIR/bin/python3"

cat > "$MOCK_BIN/pkexec" <<EOF
#!/bin/sh
printf '%s\n' "\$*" > "$PKEXEC_LOG"
EOF
chmod +x "$MOCK_BIN/pkexec"

AIO_TEST_HOME="$TMPDIR_TEST/aio-home"
mkdir -p "$AIO_TEST_HOME"
cat > "$AIO_TEST_HOME/instances.json" <<'EOF'
{
  "instances": [
    {"id": "default", "slot": 0},
    {"id": "inst-1", "slot": 1}
  ]
}
EOF

# Test Launcher-first (no --instance): must NOT call pkexec
rm -f "$HELPER_LOG" "$PKEXEC_LOG"
PATH="$MOCK_BIN:$PATH" \
MOCK_FS_TYPE="ext4" \
MOCK_MOUNT_OPTS="rw,relatime" \
APPDIR="$FAKE_APPDIR" \
WAYDROID_AIO_HOME="$AIO_TEST_HOME" \
WAYDROID_AIO_NO_GUI=1 \
"$APPRUN"

if [[ ! -f "$PKEXEC_LOG" ]] && [[ -f "$HELPER_LOG" ]]; then
    pass "Launcher-first mode skips pkexec and launches waydroid-aio"
else
    fail "Launcher-first mode unexpectedly invoked pkexec or failed to launch waydroid-aio"
fi

if grep -q "APPDIR_ENV=$FAKE_APPDIR" "$HELPER_LOG"; then
    pass "Launcher-first mode exports WAYDROID_AIO_APPDIR"
else
    fail "WAYDROID_AIO_APPDIR missing in waydroid-aio env"
fi

if grep -q "POOL=$AIO_TEST_HOME/images" "$HELPER_LOG"; then
    pass "Launcher-first mode exports WAYDROID_AIO_IMAGE_POOL"
else
    fail "WAYDROID_AIO_IMAGE_POOL missing in helper env"
fi

# Test direct --instance inst-1: must invoke pkexec with ensure-instance & --slot 1 (when binder exists)
if [[ -e /dev/binderfs/binder-control ]] || [[ -e /dev/binder ]] || grep -qw binder /proc/filesystems 2>/dev/null; then
    rm -f "$HELPER_LOG" "$PKEXEC_LOG"
    PATH="$MOCK_BIN:$PATH" \
    MOCK_FS_TYPE="ext4" \
    MOCK_MOUNT_OPTS="rw,relatime" \
    APPDIR="$FAKE_APPDIR" \
    WAYDROID_AIO_HOME="$AIO_TEST_HOME" \
    WAYDROID_AIO_NO_GUI=1 \
    "$APPRUN" --instance inst-1

    if [[ -f "$PKEXEC_LOG" ]] && grep -q "ensure-instance --appdir $FAKE_APPDIR --aio-home $AIO_TEST_HOME --instance inst-1 --slot 1" "$PKEXEC_LOG"; then
        pass "Direct --instance mode invokes pkexec waydroid-aio-bridge ensure-instance with slot 1"
    else
        fail "Unexpected pkexec invocation: $(cat "$PKEXEC_LOG" 2>/dev/null || echo '<none>')"
    fi
else
    # Verify slot resolution via instances.json directly when host lacks binder
    slot=$(
        APPDIR="$FAKE_APPDIR" \
        WAYDROID_AIO_SOURCE_ONLY=1 \
        sh -c '. "$1"; resolve_instance_slot "$2" "inst-1"' _ "$APPRUN" "$AIO_TEST_HOME"
    )
    if [[ "$slot" == "1" ]]; then
        pass "resolve_instance_slot resolves inst-1 -> slot 1 from instances.json (host binder absent, skipped bridge launch)"
    else
        fail "Expected slot 1 for inst-1, got '$slot'"
    fi
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
if (( FAIL_COUNT > 0 )); then
    exit 1
fi
