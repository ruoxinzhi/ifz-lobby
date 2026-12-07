"""Real Linux process tests: a broken publication rolls back, a good one switches."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

from release_fixture import release, stage


@unittest.skipUnless(sys.platform.startswith("linux"), "process integration requires Linux")
class UpdateBootTest(unittest.TestCase):
    def test_failed_runner_rolls_back_and_next_healthy_release_is_adopted(self):
        with tempfile.TemporaryDirectory(prefix="ifz-deploy-test-") as temporary:
            root = Path(temporary)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            stage(root, "a" * 40, 1)
            release.initialize(root, "noble", "a" * 40)
            (root / "admin.token").write_bytes(b"preserved-admin-token")
            (root / "telemetry").mkdir()
            (root / "telemetry/original.txt").write_bytes(b"preserved-telemetry")
            env = dict(os.environ, IFZ_INSTALL_ROOT=str(root), IFZ_LOBBY_PORT=str(port),
                       IFZ_TEST_PORT=str(port), IFZ_RELEASE_CHECK_SECS="0", IFZ_AUTO_HANDOFF="0")
            with (root / "test.log").open("wb") as log:
                process = subprocess.Popen([sys.executable, "-u", "-B", str(root / "main.py")],
                                           cwd=root, env=env, stdout=log, stderr=log,
                                           start_new_session=True)
                try:
                    def wait(predicate):
                        deadline = time.monotonic() + 55
                        while time.monotonic() < deadline:
                            self.assertIsNone(process.poll(), (root / "test.log").read_text())
                            if predicate():
                                return
                            time.sleep(0.2)
                        self.fail((root / "test.log").read_text())

                    def health():
                        try:
                            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port,
                                                        timeout=1) as response:
                                return json.load(response)
                        except (OSError, ValueError):
                            return {}

                    def ready_for(revision):
                        try:
                            marker = json.loads((root / ".deploy/ready.json").read_text())
                        except (OSError, ValueError):
                            return False
                        return (marker.get("revision") == revision
                                and health().get("revision") == revision)

                    wait(lambda: ready_for("a" * 40))
                    stage(root, "b" * 40, 2,
                          {"deploy/runner.py": b"raise RuntimeError('bad publication')\n"})
                    release.request_switch(root, "b" * 40)
                    ready = json.loads((root / ".deploy/ready.json").read_text())
                    os.kill(ready["pid"], signal.SIGTERM)
                    wait(lambda: "b" * 40 in release.load_state(root)["rejected"]
                         and ready_for("a" * 40))
                    self.assertEqual((root / "admin.token").read_bytes(), b"preserved-admin-token")
                    self.assertEqual((root / "telemetry/original.txt").read_bytes(), b"preserved-telemetry")
                    stage(root, "c" * 40, 3)
                    release.request_switch(root, "c" * 40)
                    ready = json.loads((root / ".deploy/ready.json").read_text())
                    os.kill(ready["pid"], signal.SIGTERM)
                    wait(lambda: release.load_state(root)["current"] == "c" * 40
                         and health().get("revision") == "c" * 40)
                    self.assertEqual(release.load_state(root)["previous"], "a" * 40)
                    self.assertIsNone(release.load_state(root)["pending"])
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
