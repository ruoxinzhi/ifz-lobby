#!/bin/sh
set -eu
task_node="${1:?Specify a stable identity from config/nodes.json}"
task_root="${2:-/opt/ifz-lobby}"
mkdir -p "$task_root/deploy"
cd "$task_root"
if [ ! -f .deploy/state.json ]; then
    python3 - "$task_root" <<'PY'
from pathlib import Path
import sys
import urllib.request
root = Path(sys.argv[1])
for name in ('release.py', 'install_release.py'):
    url = 'https://raw.githubusercontent.com/ruoxinzhi/ifz-lobby/main/deploy/' + name
    with urllib.request.urlopen(url, timeout=20) as response:
        data = response.read(256 * 1024)
    compile(data, name, 'exec')
    (root / 'deploy' / name).write_bytes(data)
PY
    python3 -B deploy/install_release.py --node "$task_node" --root "$task_root"
fi
exec python3 -u -B "$task_root/main.py"
