#!/bin/sh
# Starts as root just long enough to make the data folder writable,
# then runs the app as PUID:PGID (set these to your NAS media user).
set -e

DATA_DIR="${DATA_DIR:-/data}"
export PUID="${PUID:-1000}" PGID="${PGID:-1000}"
mkdir -p "$DATA_DIR"

if [ "$(id -u)" = "0" ]; then
  chown -R "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || echo "warning: couldn't change owner of $DATA_DIR"
  exec python -c 'import os, sys
os.setgroups([])
os.setgid(int(os.environ["PGID"]))
os.setuid(int(os.environ["PUID"]))
os.execvp(sys.argv[1], sys.argv[1:])' "$@"
fi

exec "$@"
