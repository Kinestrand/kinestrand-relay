#!/bin/sh
# The data volume is mounted at start, so it has to be made writable here.
# Relay itself runs as the relay user, not as root.
set -eu
data="${KINESTRAND_RELAY_DATA_DIR:-/data}"
mkdir -p "$data"
cd /app
if [ "$(id -u)" = 0 ]; then
  chown -R relay:relay "$data"
  if [ -f "$data/hold" ]; then
    echo "Relay is paused because $data/hold exists. Remove that file and restart the machine."
    exec sleep infinity
  fi
  exec setpriv --reuid=relay --regid=relay --init-groups -- python -u server.py
fi
if [ -f "$data/hold" ]; then
  echo "Relay is paused because $data/hold exists. Remove that file and restart the machine."
  exec sleep infinity
fi
exec python -u server.py
