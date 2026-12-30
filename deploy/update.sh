#!/bin/sh
set -eu
task_root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$task_root"
python3 -B - "$task_root" <<'PY'
from pathlib import Path
import json
import sys
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'deploy'))
import release
manifest = release.fetch_latest(root)
print(json.dumps({'staged': manifest['revision'] if manifest else None,
                  'activation': 'The running updater switches when the node is idle.'}))
PY
