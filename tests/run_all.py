"""Run all server regression entry points, including Linux process recovery."""
import os
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    names = ["test_release.py", "test_supervisor_lock.py", "test_lobby.py", "test_admin.py",
             "test_telemetry.py", "test_panel_node.py", "test_cross_module_regressions.py",
             "test_keepalive.py", "test_update_boot.py", "test_provision.py"]
    env = dict(os.environ, PYTHONUTF8="1", IFZ_AUTO_HANDOFF="0", IFZ_AUTOUPDATE_SECS="0",
               IFZ_RELEASE_CHECK_SECS="0")
    failures = []
    for name in names:
        print("Running " + name, flush=True)
        result = subprocess.run([sys.executable, "-u", "-B", str(root / "tests" / name)],
                                cwd=root, env=env, timeout=150)
        if result.returncode:
            failures.append(name)
    print("Server suites: %d passed, %d failed" % (len(names) - len(failures), len(failures)), flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
