#!/usr/bin/env bash
set -euo pipefail
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" && -z "${QT_QPA_PLATFORM:-}" ]]; then
  exec python3 "$project_dir/tools/run_desktop.py" "$project_dir/scripts/run-native.sh" "$@"
fi
if [[ "${1:-}" == --diagnostic ]]; then
  shift
  exec python3 "$project_dir/src/native_client.py" "$@"
fi
if [[ ! -f "$project_dir/dist/native-assets/devices.png" ]]; then
  python3 "$project_dir/tools/build_native_assets.py"
fi
exec python3 "$project_dir/src/quick_client.py" "$@"
