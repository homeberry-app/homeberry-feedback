#!/bin/sh
set -eu

umask 077

data_dir="${FEEDBACK_DATA_DIR:-/data}"
runtime_dir="${FEEDBACK_RUNTIME_DIR:-/run/feedback}"
mkdir -p "$data_dir" "$runtime_dir"
chmod 0700 "$data_dir" "$runtime_dir"

if [ -n "${LINEAR_API_TOKEN:-}" ]; then
    printf '%s' "$LINEAR_API_TOKEN" > "$runtime_dir/linear-token"
    chmod 0600 "$runtime_dir/linear-token"
    export LINEAR_TOKEN_FILE="$runtime_dir/linear-token"
fi

if [ -n "${FEEDBACK_LEGACY_TOKENS_JSON:-}" ]; then
    printf '%s' "$FEEDBACK_LEGACY_TOKENS_JSON" > "$runtime_dir/legacy-tokens.json"
    chmod 0600 "$runtime_dir/legacy-tokens.json"
    export FEEDBACK_TOKEN_FILE="$runtime_dir/legacy-tokens.json"
elif [ -n "${FEEDBACK_TOKEN_FILE:-}" ] && [ -r "$FEEDBACK_TOKEN_FILE" ]; then
    :
else
    printf '{}' > "$runtime_dir/legacy-tokens.json"
    chmod 0600 "$runtime_dir/legacy-tokens.json"
    export FEEDBACK_TOKEN_FILE="$runtime_dir/legacy-tokens.json"
fi

set -- python3 /app/service.py --host 0.0.0.0 --port "${PORT:-8796}" --data "$data_dir"
if [ "$(id -u)" -eq 0 ] && id feedback >/dev/null 2>&1; then
    chown -R feedback:feedback "$data_dir" "$runtime_dir"
    chmod 0700 "$data_dir" "$runtime_dir"
    if [ -e "$runtime_dir/linear-token" ]; then
        chmod 0600 "$runtime_dir/linear-token"
        chown feedback:feedback "$runtime_dir/linear-token"
    fi
    if [ -e "$runtime_dir/legacy-tokens.json" ]; then
        chmod 0600 "$runtime_dir/legacy-tokens.json"
        chown feedback:feedback "$runtime_dir/legacy-tokens.json"
    fi
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid="$(id -u feedback)" --regid="$(id -g feedback)" --clear-groups -- "$@"
    fi
    exec su -s /bin/sh -c 'exec "$0" "$@"' -- feedback "$@"
fi

exec "$@"
