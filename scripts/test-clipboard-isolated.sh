#!/usr/bin/env bash
# Exercise real Wayland MIME offers in a disposable virtual KWin desktop.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
for command in dbus-run-session kwin_wayland wl-copy wl-paste cargo python3; do
    command -v "$command" >/dev/null || { echo "Missing $command" >&2; exit 1; }
done
fixture=$(mktemp -d /tmp/fixture.oppo-clipboard.XXXXXXXX)
trap 'rm -rf -- "$fixture"' EXIT
export CARGO_TARGET_DIR="$PWD/work/native-target"
sysroot="$PWD/work/native-sysroot/usr/lib64"
if [[ -d "$sysroot/pkgconfig" ]]; then
    export PKG_CONFIG_PATH="$sysroot/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    export LIBRARY_PATH="$sysroot${LIBRARY_PATH:+:$LIBRARY_PATH}"
fi
cargo test --manifest-path native/Cargo.toml --offline --locked -p oplus-connectd \
    --no-run --message-format=json-render-diagnostics -j "${OPPO_BUILD_JOBS:-2}" >"$fixture/artifacts"
binary=$(python3 - "$fixture/artifacts" <<'PY'
import json, sys
with open(sys.argv[1]) as lines:
    records = list(map(json.loads, lines))
[exe] = [r["executable"] for r in records if r.get("executable") and r.get("profile", {}).get("test")
         and r["target"]["name"] == "oplus-connectd"]
print(exe)
PY
)
test -x "$binary"
unset DISPLAY WAYLAND_DISPLAY WAYLAND_SOCKET DBUS_SESSION_BUS_ADDRESS KDE_FULL_SESSION
export HOME="$fixture" XDG_RUNTIME_DIR="$fixture/run" XDG_CACHE_HOME="$fixture/cache"
export XDG_CONFIG_HOME="$fixture/config" XDG_DATA_HOME="$fixture/data" XDG_STATE_HOME="$fixture/state"
export OPPO_CONFIG_DIR="$fixture/config" OPPO_RUNTIME_DIR="$fixture/run" OPPO_DOWNLOAD_DIR="$fixture/downloads"
mkdir -m 700 "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME" "$OPPO_DOWNLOAD_DIR"
export OPPO_TEST_PRIVATE_WAYLAND=yes OPPO_TEST_CLIP_BINARY="$binary" LIBGL_ALWAYS_SOFTWARE=1
export OPPO_TEST_FILE_OFFERS="$PWD/scripts/test-clipboard-files.py"
export PULSE_SERVER=unix:/dev/null PIPEWIRE_REMOTE=oppo-invalid-test-remote
cat >"$fixture/verify" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
test "$WAYLAND_DISPLAY" = test-wayland
test -S "$XDG_RUNTIME_DIR/test-wayland"
"$OPPO_TEST_CLIP_BINARY" --ignored --exact clipboard::tests::wayland_rich_clipboard_fixture \
    --nocapture | tee "$HOME/result"
grep -q 'test result: ok. 1 passed' "$HOME/result"
python3 -B "$OPPO_TEST_FILE_OFFERS"
touch "$HOME/passed"
SCRIPT
chmod 700 "$fixture/verify"
timeout --kill-after=5 40 dbus-run-session -- kwin_wayland --virtual --socket test-wayland \
    --no-global-shortcuts --no-lockscreen --no-kactivities --exit-with-session "$fixture/verify"
test -e "$fixture/passed"
