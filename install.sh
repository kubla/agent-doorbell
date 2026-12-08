#!/bin/sh
set -eu

if ! command -v uv >/dev/null 2>&1; then
    echo "Install uv from https://docs.astral.sh/uv/" >&2
    exit 1
fi

uv tool install --force git+ssh://git@github.com/kubla/agent-doorbell
doorbell install "$@"
