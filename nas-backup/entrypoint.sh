#!/bin/bash
# Default: the sidecar worker (transfers) and the web page run in this container.
# If the container exits because either process has stopped, Docker restarts it.
# Any other arguments run the command line tool instead: check, plan, run, loop.
set -eu
if [ "$#" -gt 0 ] && [ "$1" != "serve" ]; then
  exec python3 /opt/nas-backup/nas_backup.py "$@"
fi
python3 /opt/nas-backup/worker.py &
python3 /opt/nas-backup/web.py &
wait -n
exit $?
