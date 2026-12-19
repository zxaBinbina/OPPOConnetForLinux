#!/usr/bin/env bash
# Desktop-side probe, needed when the agent's execution sandbox blocks Wine.
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export WINEPREFIX="$project_root/work/wineprefix"
export XDG_CACHE_HOME="$project_root/work/xdg/cache"
export XDG_CONFIG_HOME="$project_root/work/xdg/config"
export XDG_DATA_HOME="$project_root/work/xdg/data"
export WINEDEBUG=-all
export WINEDLLOVERRIDES="winemenubuilder.exe=d${WINEDLLOVERRIDES:+;$WINEDLLOVERRIDES}"
mkdir -p "$WINEPREFIX" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$project_root/logs"
cd -- "$project_root"

for executable in python3 wine wineboot timeout; do
    if ! command -v "$executable" >/dev/null; then
        printf '缺少依赖：%s\n' "$executable" >&2
        exit 1
    fi
done
runtime="$project_root/work/windows/daemon/generic-agent/node-runtime/bin/node.exe"
if [[ ! -f "$runtime" ]]; then
    printf '%s\n' '请先运行 python3 tools/inspect_package.py prepare。' >&2
    exit 1
fi

probe_stage=environment
record_status() {
    python3 - "$project_root/logs/host-probe-status.json" "$probe_stage" "$1" <<'PY'
import json,sys,datetime
with open(sys.argv[1], 'w') as output:
    json.dump({'stage':sys.argv[2], 'status':sys.argv[3],
               'time':datetime.datetime.now(datetime.timezone.utc).isoformat()}, output, indent=2)
    output.write('\n')
PY
}
trap 'probe_exit=$?; if [[ $probe_exit != 0 ]]; then record_status failed; fi' EXIT
record_status running

printf '%s\n' '检查桌面运行环境…'
if ! python3 tools/inspect_package.py doctor > logs/host-environment.json 2> logs/host-environment.err; then
    cat logs/host-environment.json logs/host-environment.err >&2
    exit 1
fi
printf '%s\n' '初始化项目专用 Wine 环境…'
probe_stage=wineboot
record_status running
if [[ ! -f "$WINEPREFIX/system.reg" ]]; then
    if ! timeout 40s wineboot -i > logs/host-wineboot.log 2>&1; then
        if [[ ! -f "$WINEPREFIX/system.reg" ]]; then
            tail -25 logs/host-wineboot.log >&2
            exit 1
        fi
        printf '%s\n' '首次初始化等待超时，但注册表已生成；继续测试 Windows Node。'
    fi
else
    printf '%s\n' '已有 Wine 注册表，跳过重复更新。'
fi

if [[ "$(readlink -f "$WINEPREFIX/dosdevices/z:")" != / ]]; then
    printf '%s\n' '项目 Wine 环境缺少默认 Z: 映射，无法定位诊断文件。' >&2
    exit 1
fi
windows_path() {
    python3 -c 'import sys; print("Z:"+sys.argv[1].replace("/",chr(92)))' "$1"
}
probe_windows="$(windows_path "$project_root/tools/probe-native.cjs")"
bridge_windows="$(windows_path "$project_root/work/windows/resources/neon-bridge/index.node")"
report_windows="$(windows_path "$project_root/logs/host-native-bridge.json")"
printf '%s\n' '测试原版 Windows Node 与原生桥…'
probe_stage=native_bridge
record_status running
if ! timeout 45s wine "$runtime" "$probe_windows" "$bridge_windows" "$report_windows" > logs/host-native-bridge.log 2>&1; then
    tail -25 logs/host-native-bridge.log >&2
    printf '%s\n' '测试失败，结果已写入项目的 logs 目录。' >&2
    exit 1
fi
record_status completed
printf '%s\n' '探测完成。此操作没有发起手机配对，也没有启动原版主界面。'
printf '结果：%s\n' "$project_root/logs/host-native-bridge.json"
