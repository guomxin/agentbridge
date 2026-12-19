#!/bin/sh
# One isolated Central and four real text entry points. --six adds OpenClaw.
set -eu
umask 077
cd "$(dirname "$0")/../.."
if [ -z "${NANOBOT_PYTHON:-}" ]; then
    for interpreter in "$HOME"/.local/share/agentbridge-labs/nanobot-0.4.2-*/.venv/bin/python; do
        if [ -x "$interpreter" ]; then NANOBOT_PYTHON=$interpreter; break; fi
    done
fi
test -x "${NANOBOT_PYTHON:?Set NANOBOT_PYTHON for nanobot-ai 0.4.2}"
sdk="${PI_SDK_DIR:-$HOME/.local/share/agentbridge/tools/pi-1.6.0/node_modules/@earendil-works/pi-coding-agent}"
test -f "$sdk/package.json"
node=$(command -v node)
gateway=
for option in "$@"; do
    if [ "$option" = --six ]; then
        gateway=$(realpath "$(command -v openclaw)")
        test -f "$gateway"
    fi
done
exec env -i AB_CONVERSATION_MATRIX=1 AB_MATRIX_OPENCLAW="$gateway" PATH="$(dirname "$node"):/usr/bin:/bin" LANG=en_US.UTF-8 PYTHONDONTWRITEBYTECODE=1 \
    /usr/bin/sandbox-exec -p '(version 1) (allow default) (deny network-outbound) (allow network-outbound (remote ip "localhost:*"))' \
    "$PWD/.venv/bin/python" -B -u -m tests.support.conversation_matrix "$node" "$sdk" "$NANOBOT_PYTHON" "$@"
