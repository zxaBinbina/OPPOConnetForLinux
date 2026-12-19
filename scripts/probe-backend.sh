#!/usr/bin/env bash
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export WINEPREFIX="$project_root/work/wineprefix"
export XDG_CACHE_HOME="$project_root/work/xdg/cache"
export XDG_CONFIG_HOME="$project_root/work/xdg/config"
export XDG_DATA_HOME="$project_root/work/xdg/data"
export WINEDEBUG=-all,err+all
export WINEDLLOVERRIDES="winemenubuilder.exe=d${WINEDLLOVERRIDES:+;$WINEDLLOVERRIDES}"
mkdir -p "$project_root/logs"
cd -- "$project_root"
if [[ ! -f "$WINEPREFIX/system.reg" ]]; then
    printf '%s\n' '请先完成 scripts/probe-host.sh 的 Wine 初始化。' >&2
    exit 1
fi
if [[ "$(readlink -f "$WINEPREFIX/dosdevices/z:")" != / ]]; then
    printf '%s\n' '项目 Wine 环境缺少默认 Z: 映射。' >&2
    exit 1
fi
windows_path() {
    python3 -c 'import sys; print("Z:"+sys.argv[1].replace("/",chr(92)))' "$1"
}
runtime="$project_root/work/probe-runtime/O+Connect.exe"
if [[ ! -f "$runtime" ]]; then
    printf '%s\n' '请先运行 python3 tools/build_compat.py 和 python3 tools/build_probe_runtime.py。' >&2
    exit 1
fi
if command -v npm >/dev/null; then
    printf '%s\n' '验证 Linux 端桥接协议与请求处理…'
    if ! npm test > "$project_root/logs/host-tests.log" 2>&1; then
        tail -18 "$project_root/logs/host-tests.log" >&2
        printf '%s\n' '本地测试有失败，继续收集原服务的诊断结果。' >&2
    fi
fi
printf '%s\n' '临时启动原连接服务，测试本地接口与初始化；完成后停止本次测试启动的进程。'
probe_exit=0
timeout --kill-after=5s 55s wine "$runtime" --no-sandbox > "$project_root/logs/host-backend-probe.log" 2>&1 || probe_exit=$?
# The original SDK can spawn additional Windows services and an ADB daemon.
# This dedicated project prefix contains only the test environment.
wineserver -k || true
tail -12 "$project_root/logs/host-backend-probe.log"
printf '测试退出码：%s；结果位于 logs/host-backend.json。\n' "$probe_exit"
exit "$probe_exit"
