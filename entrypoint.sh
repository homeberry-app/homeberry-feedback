#!/bin/sh
set -eu

umask 077

if [ -n "${LINEAR_API_TOKEN:-}" ]; then
    printf '%s' "$LINEAR_API_TOKEN" > /tmp/linear-token
    chmod 600 /tmp/linear-token
    export LINEAR_TOKEN_FILE=/tmp/linear-token
fi

if [ -n "${FEEDBACK_LEGACY_TOKENS_JSON:-}" ]; then
    printf '%s' "$FEEDBACK_LEGACY_TOKENS_JSON" > /tmp/legacy-tokens.json
else
    printf '{}' > /tmp/legacy-tokens.json
fi
chmod 600 /tmp/legacy-tokens.json
export FEEDBACK_TOKEN_FILE=/tmp/legacy-tokens.json

exec python3 /app/service.py --host 0.0.0.0 --port "${PORT:-8796}" --data "${FEEDBACK_DATA_DIR:-/data}"
