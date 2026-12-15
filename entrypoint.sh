#!/bin/sh
set -eu

umask 077

runtime_dir="${FEEDBACK_RUNTIME_DIR:-/run/feedback}"
mkdir -p "$runtime_dir"
chmod 0700 "$runtime_dir"

if [ -n "${LINEAR_API_TOKEN:-}" ]; then
    printf '%s' "$LINEAR_API_TOKEN" > "$runtime_dir/linear-token"
    chmod 600 "$runtime_dir/linear-token"
    export LINEAR_TOKEN_FILE="$runtime_dir/linear-token"
fi

if [ -n "${FEEDBACK_LEGACY_TOKENS_JSON:-}" ]; then
    printf '%s' "$FEEDBACK_LEGACY_TOKENS_JSON" > "$runtime_dir/legacy-tokens.json"
else
    printf '{}' > "$runtime_dir/legacy-tokens.json"
fi
chmod 600 "$runtime_dir/legacy-tokens.json"
export FEEDBACK_TOKEN_FILE="$runtime_dir/legacy-tokens.json"

exec python3 /app/service.py --host 0.0.0.0 --port "${PORT:-8796}" --data "${FEEDBACK_DATA_DIR:-/data}"
