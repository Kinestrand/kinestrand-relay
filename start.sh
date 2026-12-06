#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
exec "${KINESTRAND_RELAY_PYTHON:-python3}" server.py "$@"
