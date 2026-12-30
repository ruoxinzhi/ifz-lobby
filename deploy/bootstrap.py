"""Small stable parent: boot a release, validate readiness, and roll back failures."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release

_stopping = False


def log(message):
    print("[bootstrap] " + message, flush=True)


def stop_process(proc):
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.wait(timeout=5)


def _signal(signum, frame):
    global _stopping
    _stopping = True


def run(root):
    root = Path(root).resolve()
    control = root / ".deploy"
    control.mkdir(exist_ok=True)
    lock_handle = (control / "bootstrap.lock").open("a+")
    if os.name == "posix":
        import fcntl
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another bootstrap is running")
            lock_handle.close()
            return 0
    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)
    backoff = 2
    try:
        while not _stopping:
            state = release.load_state(root)
            revision = state.get("pending") or state["current"]
            candidate = bool(state.get("pending"))
            try:
                directory = release.release_dir(root, revision)
                release_config = json.loads(
                    (directory / "config/nodes.json").read_text(encoding="utf-8"))
                startup_seconds = release_config["common"]["startup_seconds"]
                if type(startup_seconds) is not int or not 10 <= startup_seconds <= 120:
                    raise ValueError("invalid startup deadline")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                if not candidate:
                    raise
                release.reject(root, revision, "candidate configuration unavailable: " + type(exc).__name__)
                log("candidate configuration unavailable; rolled back to " + state["current"][:12])
                continue
            ready = control / "ready.json"
            if ready.exists():
                ready.unlink()
            started = time.monotonic()
            deadline = started + startup_seconds
            env = dict(os.environ, IFZ_INSTALL_ROOT=str(root), IFZ_RELEASE_REVISION=revision,
                       IFZ_RELEASE_STARTUP_DEADLINE=str(deadline))
            log("starting %s%s" % (revision[:12], " candidate" if candidate else ""))
            proc = subprocess.Popen([sys.executable, "-u", "-B", str(directory / "deploy/runner.py")],
                                    cwd=root, env=env, start_new_session=os.name == "posix")
            accepted = False
            try:
                while proc.poll() is None and not _stopping:
                    if not accepted:
                        try:
                            marker = json.loads(ready.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            marker = {}
                        if marker.get("revision") == revision and marker.get("pid") == proc.pid:
                            if candidate:
                                try:
                                    accepted_result = release.accept(root, revision)
                                except Exception as exc:
                                    log("cannot commit candidate (%s)" % type(exc).__name__)
                                    stop_process(proc)
                                    break
                                if accepted_result and accepted_result.get("warning"):
                                    log(accepted_result["warning"])
                            accepted = True
                            backoff = 2
                            log("healthy release " + revision[:12])
                        elif time.monotonic() >= deadline:
                            log("release did not become healthy within %s seconds" % startup_seconds)
                            stop_process(proc)
                            break
                    time.sleep(0.25)
            finally:
                if _stopping:
                    stop_process(proc)
            if _stopping:
                break
            if candidate and not accepted:
                release.reject(root, revision, "runner failed startup or health verification")
                log("rolled back to " + state["current"][:12])
                continue
            if proc.returncode == 75 and release.load_state(root).get("pending"):
                continue
            log("runner exited code=%s; restarting in %ss" % (proc.returncode, backoff))
            until = time.monotonic() + backoff
            while not _stopping and time.monotonic() < until:
                time.sleep(0.25)
            backoff = min(30, backoff * 2)
    finally:
        lock_handle.close()
    return 0


if __name__ == "__main__":
    sys.exit(run(os.environ.get("IFZ_INSTALL_ROOT") or str(Path(__file__).resolve().parents[1])))
