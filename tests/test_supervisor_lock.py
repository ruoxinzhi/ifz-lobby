"""The supervisor must keep its OS lock after acquire_lock returns."""
import importlib.util
import pathlib
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux flock")
class SupervisorLockTest(unittest.TestCase):
    def test_second_supervisor_cannot_take_a_live_instances_lock(self):
        import fcntl

        source = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "supervisor.py"
        spec = importlib.util.spec_from_file_location("supervisor_lock_test", source)
        supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(supervisor)
        with tempfile.TemporaryDirectory(prefix="ifz-lock-test-") as directory:
            supervisor.LOCK = str(pathlib.Path(directory) / "supervisor.lock")
            try:
                self.assertTrue(supervisor.acquire_lock())
                with open(supervisor.LOCK, "a+") as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                holder = getattr(supervisor, "_lock_handle", None)
                if holder is not None:
                    holder.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
