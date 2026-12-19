#!/usr/bin/env bash
# Experimental compatibility launch of the original Windows application.
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export WINEPREFIX="$project_root/work/wineprefix"
export XDG_CACHE_HOME="$project_root/work/xdg/cache"
export XDG_CONFIG_HOME="$project_root/work/xdg/config"
export XDG_DATA_HOME="$project_root/work/xdg/data"
mkdir -p "$WINEPREFIX" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$project_root/logs"

if ! command -v wine >/dev/null || ! command -v wineboot >/dev/null; then
    printf '%s\n' '需要 Wine；Fedora 可安装 wine 软件包。' >&2
    exit 1
fi
if [[ "${1:-}" == --stop ]]; then
    exec wineserver -k
fi
if [[ "${1:-}" == --probe ]]; then
    if ! timeout 40s wineboot -u >"$project_root/logs/wineboot.log" 2>&1; then
        cat "$project_root/logs/wineboot.log" >&2
        exit 1
    fi
    printf '%s\n' 'Wine 初始化成功；手机连接与投屏仍需分别验证。'
    exit 0
fi
app_directory="$project_root/work/windows"
if [[ ! -f "$app_directory/O+Connect.exe" ]]; then
    printf '%s\n' '请先运行 python3 tools/inspect_package.py prepare。' >&2
    exit 1
fi
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
    printf '%s\n' '当前进程没有桌面会话，请在 KDE 桌面终端中运行此脚本。' >&2
    exit 1
fi
cd -- "$app_directory"
wine './O+Connect.exe' "$@" >"$project_root/logs/wine-app.log" 2>&1
