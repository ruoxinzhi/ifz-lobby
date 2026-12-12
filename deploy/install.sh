#!/bin/sh
set -eu
task_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec sh "$task_dir/bootstrap.sh" "$@"
