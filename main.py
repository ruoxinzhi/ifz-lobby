#!/usr/bin/env python3
"""Panel entry. The bootstrap keeps a healthy immutable release running."""
import os
from pathlib import Path
import runpy
import sys


def main():
    root = Path(__file__).resolve().parent
    os.environ.setdefault("IFZ_INSTALL_ROOT", str(root))
    if not (root / ".deploy/state.json").is_file():
        print("Install a node profile first: sh deploy/bootstrap.sh <noble|noble02|altara01> <directory>", flush=True)
        return 1
    runpy.run_path(str(root / "deploy/bootstrap.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
