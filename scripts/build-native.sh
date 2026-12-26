#!/usr/bin/env bash
set -euo pipefail
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$project_dir"
python3 tools/prepare_native_deps.py
python3 tools/prepare_remote_deps.py

# A local Fedora devel RPM sysroot is optional; no administrator access needed.
native_sysroot="$project_dir/work/native-sysroot"
if [[ -d "$native_sysroot/usr/lib64/pkgconfig" ]]; then
  export PKG_CONFIG_PATH="$native_sysroot/usr/lib64/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
  export LIBRARY_PATH="$native_sysroot/usr/lib64${LIBRARY_PATH:+:$LIBRARY_PATH}"
fi
export CARGO_TARGET_DIR="$project_dir/work/native-target"
mkdir -p logs dist/native
cargo build --manifest-path native/Cargo.toml --locked --release -p oplus-connectd -j "${OPPO_BUILD_JOBS:-4}" "$@" 2>&1 | tee logs/native-build.log
install -m 755 "$CARGO_TARGET_DIR/release/oplus-connectd" dist/native/oplus-connectd
cp native/oplus-connectd/LICENSE dist/native/LICENSE-backend
cp LICENSE dist/native/LICENSE-project
python3 tools/build_native_assets.py
