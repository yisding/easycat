#!/usr/bin/env bash
# Warn when the journals cannot be saved, and then start the server.
#
# Only a bot with `debug="full"` saves them, so this is a warning and not an error.
set -euo pipefail

data_dir="${EASYCAT_DATA_DIR:-.easycat}"
if ! mkdir -p -m 700 "$data_dir" 2>/dev/null || [ ! -w "$data_dir" ]; then
    echo "warning: cannot write to EASYCAT_DATA_DIR=$data_dir, so journals will not be saved" >&2
    echo "         On the host, give the mounted directory to uid 1000." >&2
fi

exec "$@"
