"""Run the local health guardian and request idle, verified release switches."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release

_stopping = False


def log(root, message):
    text = time.strftime("%Y-%m-%d %H:%M:%S ") + message
    print("[release] " + text, flush=True)
    path = root / "update.log"
    try:
        if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
            os.replace(path, path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    except OSError as exc:
        print("[release] cannot write update.log: " + type(exc).__name__, file=sys.stderr, flush=True)


def health(port, timeout=2.0):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=timeout) as response:
            result = json.load(response)
        return result if isinstance(result, dict) and result.get("ok") is True else None
    except (OSError, ValueError):
        return None


def idle(result):
    return bool(result and result.get("rooms") == 0 and result.get("relay_rooms") == 0
                and result.get("pairs") == 0)


def canonical_node(node, config):
    node = release.canonical_node_identity(config, node)
    release.node_profile(config, node)
    return node


def _signal(signum, frame):
    global _stopping
    _stopping = True


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _kill_orphan(pid):
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    if os.name != "nt":
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.1)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def stop_supervisor(root, proc, revision):
    """Ask the supervisor to stop its child, then verify the acknowledgement."""
    control = root / ".deploy"
    request = control / "stop-supervisor.json"
    ack = control / "stop-supervisor-ack.json"
    heartbeat = _read_json(root / ".supervisor.heartbeat")
    child_pid = (heartbeat.get("child_pid")
                 if heartbeat.get("supervisor_pid") == proc.pid else None)
    _remove(ack)
    release.atomic_json(request, {
        "supervisor_pid": proc.pid, "runner_pid": os.getpid(),
        "revision": revision, "requested_at": time.time(),
    })
    confirmed = False
    if proc.poll() is None:
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    response = _read_json(ack)
    confirmed = (response.get("supervisor_pid") == proc.pid
                 and response.get("stopped") is True)
    if not confirmed and isinstance(child_pid, int):
        _kill_orphan(child_pid)
    _remove(request)
    _remove(ack)
    return confirmed


def confirm_idle_switch(root, proc, revision, candidate, port):
    if not idle(health(port)):
        return False
    quiesce = root / ".deploy/quiesce.json"
    committed = False
    try:
        release.atomic_json(quiesce, {
            "runner_pid": os.getpid(), "supervisor_pid": proc.pid,
            "revision": revision, "requested_at": time.time(),
        })
        if not idle(health(port)):
            return False
        release.request_switch(root, candidate)
        committed = True
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log(root, "switch not committed (%s); keeping current release" % type(exc).__name__)
        return None  # revalidate on the next scheduled release check
    finally:
        if not committed:
            _remove(quiesce)
    return True


def run():
    root = Path(os.environ["IFZ_INSTALL_ROOT"]).resolve()
    revision = os.environ["IFZ_RELEASE_REVISION"]
    directory = release.release_dir(root, revision)
    config = json.loads((directory / "config/nodes.json").read_text(encoding="utf-8"))
    node = canonical_node(json.loads((root / ".node.json").read_text(encoding="utf-8"))["node"],
                          config)
    profile = release.node_profile(config, node)
    common = config["common"]
    port = int(os.environ.get("IFZ_TEST_PORT") or profile["port"])
    interval = int(os.environ.get("IFZ_RELEASE_CHECK_SECS", str(common["check_seconds"])))
    startup_deadline = float(os.environ.get("IFZ_RELEASE_STARTUP_DEADLINE",
                                           str(time.monotonic() + common["startup_seconds"])))
    env = dict(os.environ, IFZ_MANAGED_RUNTIME="1", IFZ_LOBBY_PORT=str(port),
               IFZ_AUTOUPDATE_SECS="0", IFZ_SUPERVISOR_VERSION="2",
               IFZ_DEPLOYMENT_REVISION=revision, IFZ_NODE_ID=node,
               IFZ_RUNNER_PID=str(os.getpid()), IFZ_INSTALL_ROOT=str(root),
               IFZ_LOBBY_DATA=str(root / "rooms.json"),
               IFZ_TELEMETRY_DIR=str(root / "telemetry"),
               IFZ_SERVERS_FILE=str(directory / "servers.json"),
               IFZ_RELAY_SEATS=str(common["relay_seats"]),
               IFZ_LOBBY_MAX=str(common["max_rooms"]),
               IFZ_LOBBY_MAX_PER_IP=str(common["max_rooms_per_ip"]),
               IFZ_NOFILE=str(common["nofile"]),
               IFZ_HEALTH_SECS=str(common["health_seconds"]),
               IFZ_MAX_RSS_MB=str(common["max_rss_mb"]))
    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)
    proc = subprocess.Popen([sys.executable, "-u", "-B", str(directory / "deploy/supervisor.py")],
                            cwd=root, env=env)
    ready = False
    deadline = startup_deadline
    next_check = time.monotonic() + 3
    next_beat = 0
    candidate = None
    failures = 0
    quiesce = root / ".deploy/quiesce.json"
    try:
        while not _stopping:
            if proc.poll() is not None:
                return proc.returncode or 1
            now = time.monotonic()
            if not ready:
                remaining = deadline - now
                if remaining <= 0:
                    log(root, "candidate failed health verification")
                    return 1
                result = health(port, timeout=min(2.0, remaining))
                if time.monotonic() >= deadline:
                    log(root, "candidate failed health verification")
                    return 1
                if result and result.get("revision") == revision:
                    release.atomic_json(root / ".deploy/ready.json",
                                        {"revision": revision, "pid": os.getpid()})
                    ready = True
                    log(root, "ready revision=%s node=%s check=%ss" % (revision[:12], node, interval))
                time.sleep(0.25)
                continue
            if now >= next_beat:
                release.atomic_json(root / ".deploy/runtime.json",
                                    {"revision": revision, "node": node, "pid": os.getpid(),
                                     "supervisor_pid": proc.pid, "check_seconds": interval,
                                     "candidate": candidate["revision"] if candidate else None,
                                     "checked_at": time.time()})
                next_beat = now + 15
            if interval > 0 and now >= next_check and release.load_state(root)["current"] == revision:
                next_check = now + interval
                try:
                    latest = release.fetch_latest(root)
                    if latest:
                        candidate = latest
                        log(root, "staged revision=" + latest["revision"][:12])
                    failures = 0
                except Exception as exc:
                    failures += 1
                    next_check = now + min(900, interval * (2 ** min(failures - 1, 3)))
                    log(root, "update check failed (%s); keeping current release" % type(exc).__name__)
            if candidate:
                switched = confirm_idle_switch(root, proc, revision, candidate["revision"], port)
                if switched:
                    log(root, "idle switch requested " + candidate["revision"][:12])
                    return 75
                if switched is None:
                    candidate = None
            time.sleep(0.5)
    finally:
        stopped = stop_supervisor(root, proc, revision)
        _remove(quiesce)
        if not stopped:
            raise RuntimeError("supervisor did not confirm a clean child shutdown")
    return 0


if __name__ == "__main__":
    sys.exit(run())
