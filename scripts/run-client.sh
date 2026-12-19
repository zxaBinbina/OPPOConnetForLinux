#!/usr/bin/env bash
# Start the compatibility copy and its connection service in the dedicated prefix.
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export WINEPREFIX="$project_root/work/wineprefix"
export XDG_CACHE_HOME="$project_root/work/xdg/cache"
export XDG_CONFIG_HOME="$project_root/work/xdg/config"
export XDG_DATA_HOME="$project_root/work/xdg/data"
export WINEDEBUG=-all,err+all
runtime="$project_root/work/gui-runtime"
if [[ "${1:-}" == --restart ]]; then
    wineserver -k || true
    timeout 10s wineserver -w || true
    shift
fi
if [[ $# -gt 0 ]]; then
    printf '%s\n' '用法：scripts/run-client.sh [--restart]' >&2
    exit 2
fi
if [[ ! -f "$runtime/resources/app.asar" ]]; then
    printf '%s\n' '请先运行 python3 tools/build_compat.py 和 python3 tools/build_gui_runtime.py。' >&2
    exit 1
fi
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
    printf '%s\n' '请在 KDE 桌面终端启动客户端。' >&2
    exit 1
fi
mkdir -p "$project_root/logs" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME"
exec 9>"$project_root/work/client-launch.lock"
if ! flock -n 9; then
    printf '%s\n' '实验客户端已经在运行。'
    exit 0
fi
cleanup() {
    wineserver -k || true
}
trap cleanup EXIT
cd -- "$runtime/daemon"
wine ./devicespace.exe > "$project_root/logs/client-service.log" 2>&1 &
service_launcher_pid=$!
sleep 2
if ! kill -0 "$service_launcher_pid" 2>/dev/null; then
    printf '%s\n' '连接服务启动器已退出，请查看 logs/client-service.log。' >&2
fi
cd -- "$runtime"
printf '%s\n' '启动实验版 OPPO 互联。退出客户端后，将停止此项目 Wine 环境中的后台服务。'
node "$project_root/src/launch-client.cjs"
