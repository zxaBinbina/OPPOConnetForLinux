#!/usr/bin/env bash
# Run after building the native client once. Use cached dependencies only.
set -euo pipefail
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$project_dir"
test_dir=$(mktemp -d /tmp/oppo-tests-XXXXXXXX)
trap 'rm -rf -- "$test_dir"' EXIT
export OPPO_CONFIG_DIR="$test_dir/config" OPPO_RUNTIME_DIR="$test_dir/run"
export OPPO_DOWNLOAD_DIR="$test_dir/downloads" XDG_RUNTIME_DIR="$test_dir/xdg"
export XDG_CONFIG_HOME="$test_dir/xdg-config" XDG_CACHE_HOME="$test_dir/xdg-cache"
mkdir -m 700 "$OPPO_CONFIG_DIR" "$OPPO_RUNTIME_DIR" "$OPPO_DOWNLOAD_DIR" "$XDG_RUNTIME_DIR"
unset DISPLAY WAYLAND_DISPLAY
export DBUS_SESSION_BUS_ADDRESS="unix:path=$test_dir/no-session-bus"
export PULSE_SERVER="unix:/dev/null" PIPEWIRE_REMOTE="oppo-invalid-test-remote"
export QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software
# A clean XDG cache makes every concurrent media fixture race the first
# registry scan. Initialize the same real registry once before timing streams.
gst-inspect-1.0 fakesink >/dev/null
export CARGO_TARGET_DIR="$project_dir/work/native-target"
native_sysroot="$project_dir/work/native-sysroot"
if [[ -d "$native_sysroot/usr/lib64/pkgconfig" ]]; then
    export PKG_CONFIG_PATH="$native_sysroot/usr/lib64/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    export LIBRARY_PATH="$native_sysroot/usr/lib64${LIBRARY_PATH:+:$LIBRARY_PATH}"
fi
export PYTHONPATH="$project_dir/work/remote-python${PYTHONPATH:+:$PYTHONPATH}"
cargo test --manifest-path native/Cargo.toml --locked --offline -p oplus-connectd -j "${OPPO_BUILD_JOBS:-3}"
python3 -B -m unittest discover -s tests -p 'test_*.py'
npm --offline test
