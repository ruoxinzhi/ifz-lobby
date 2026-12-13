#!/bin/sh
set -eu
task_root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$task_root"
umask 077
setsid -f nohup python3 -u -B "$task_root/main.py" \
    </dev/null >>"$task_root/entry.log" 2>&1
