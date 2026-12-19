#!/usr/bin/env bash
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
python3 "$project_root/tools/build_desktop_entry.py" "$@"
entry_name=oppo-connect-linux.desktop
if [[ "${1:-}" == --compat ]]; then
    entry_name=oppo-connect-wine.desktop
fi
entry="$project_root/dist/$entry_name"
applications_directory="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$applications_directory"
install -m 644 "$entry" "$applications_directory/$entry_name"
if [[ "$entry_name" == oppo-connect-linux.desktop ]]; then
    service_directory="${XDG_DATA_HOME:-$HOME/.local/share}/kio/servicemenus"
    mkdir -p "$service_directory"
    install -m 755 "$project_root/dist/oppo-connect-send.desktop" "$service_directory/oppo-connect-send.desktop"
    if command -v kbuildsycoca6 >/dev/null; then
        kbuildsycoca6 > /dev/null 2>&1 || true
    fi
fi
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$applications_directory"
fi
printf '已安装桌面入口：%s\n' "$applications_directory/$entry_name"
