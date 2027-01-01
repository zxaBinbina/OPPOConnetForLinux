#!/usr/bin/env bash
set -euo pipefail
data_directory="${XDG_DATA_HOME:-$HOME/.local/share}"
if [[ "${1:-}" == --compat ]]; then
    rm -f -- "$data_directory/applications/oppo-connect-wine.desktop"
elif [[ $# == 0 ]]; then
    project_root=$(cd -- "$(dirname -- "$0")/.." && pwd)
    python3 "$project_root/src/desktop_integration.py" --remove-autostart
    rm -f -- "$data_directory/applications/oppo-connect-linux.desktop"
    rm -f -- "$data_directory/kio/servicemenus/oppo-connect-send.desktop"
else
    printf '%s\n' '用法：scripts/uninstall-desktop.sh [--compat]' >&2
    exit 2
fi
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$data_directory/applications"
fi
if command -v kbuildsycoca6 >/dev/null; then
    kbuildsycoca6 > /dev/null 2>&1 || true
fi
printf '%s\n' '已移除对应的 OPPO 互联桌面入口，项目文件和配对数据保留。'
