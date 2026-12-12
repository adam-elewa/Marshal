#!/usr/bin/env bash
# Optional: start Marshal with a resolved PUBLIC_BASE.
# Networking/VPN/tunnel setup is outside this repo — see README.md in this folder.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "${ROOT}"

export PATH="${HOME}/.local/bin:${PATH}"
# shellcheck disable=SC1091
source "${HOME}/.marshal/env.sh" 2>/dev/null || true

# This helper is for reaching Marshal from other devices (Tailscale / tunnel), so it
# listens on all interfaces. Every request still needs the token (`marshal token`).
HOST="${MARSHAL_HOST:-0.0.0.0}"
PORT="${MARSHAL_PORT:-7340}"
export MARSHAL_PORT="${PORT}"

if [[ -z "${MARSHAL_PUBLIC_BASE:-}" ]]; then
  # shellcheck disable=SC1091
  export MARSHAL_PUBLIC_BASE="$("$(dirname "$0")/public_base.sh")"
fi

echo "PUBLIC_BASE=${MARSHAL_PUBLIC_BASE}"
echo "Listening on ${HOST}:${PORT}"
exec uv run marshal serve --host "${HOST}" --port "${PORT}"
