#!/usr/bin/env bash
# Optional interop test. This runs the user's extracted CLI in an isolated
# mount, PID and network namespace, never in the desktop environment.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
package="$PWD/work/windows/resources/generic-agent-ts"
if [[ ! -f "$package/dist/cli.js" ]]; then
    echo "Missing extracted generic-agent-ts package" >&2
    exit 1
fi
exec timeout 40s bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind /usr /usr --symlink usr/lib64 /lib64 --symlink usr/lib /lib --symlink usr/bin /bin \
    --proc /proc --dev /dev --tmpfs /tmp --clearenv --setenv PATH /usr/bin \
    --setenv HOME /tmp --setenv PYTHONPATH /client --setenv QT_QPA_PLATFORM offscreen \
    --ro-bind "$package" /agent --ro-bind "$PWD/src" /client \
    --ro-bind "$PWD/tests/gateway_isolated.py" /probe.py \
    --chdir /tmp -- /usr/bin/python3 -B -u /probe.py
