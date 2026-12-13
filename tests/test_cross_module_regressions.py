"""Regression coverage for state shared by the lobby and its ops client."""
import hashlib
import importlib.util
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


class CrossModuleRegressions(unittest.TestCase):
    lobby_source = ROOT / "lobby_server.py"

    def setUp(self):
        spec = importlib.util.spec_from_file_location("regression_lobby", self.lobby_source)
        self.lobby = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.lobby)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.lobby.DATA = str(self.root / "rooms.json")
        self.lobby.TELEMETRY_DIR = str(self.root / "telemetry")
        self.lobby.ADMIN_TOKEN_ENV = "regression-admin-token"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.lobby.Handler)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.temp.cleanup()

    def request(self, path, payload=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Admin-Token"] = token
        request = urllib.request.Request(self.url + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers=headers, method="POST" if payload is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as response:
            return response.code, json.load(response)

    def test_relay_advertises_only_seats_ready_to_pair(self):
        self.request("/api/room", {"name": "available", "port": 7779, "relay": "ABC234"})
        seat = mock.Mock(accepted=False, paired=False)
        self.lobby._relay_rooms["ABC234"] = {"hosts": [seat, None], "pairs": []}
        for accepted, paired, expected in [(False, False, 0), (True, False, 1), (True, True, 0)]:
            seat.accepted, seat.paired = accepted, paired
            self.assertEqual(self.request("/api/relay?room=ABC234")[1]["free"], expected)
            row = self.request("/api/rooms?q=available")[1]["rooms"][0]
            self.assertEqual(row.get("relay_free"), expected)
            self.assertEqual(self.lobby._gauge()[-1], expected)
        self.lobby._relay_rooms.clear()
        self.assertEqual(self.request("/api/rooms")[1]["rooms"][0]["relay_free"], 0)

    def test_lobby_responses_do_not_hold_shared_locks(self):
        writes = []
        original = self.lobby.Handler.send_response

        def observe(handler, *args, **kwargs):
            writes.append((self.lobby._lock._is_owned(), self.lobby._relay_lock.locked()))
            return original(handler, *args, **kwargs)

        with mock.patch.object(self.lobby.Handler, "send_response", observe):
            self.assertEqual(self.request("/api/rooms")[0], 200)
            self.assertEqual(self.request("/api/room/ABC234/heartbeat", {})[0], 404)
            with mock.patch.object(self.lobby, "MAX_ROOMS", 0):
                self.assertEqual(self.request("/api/room", {"name": "full", "port": 7779})[0], 503)
            with socket.create_connection(self.server.server_address, timeout=2) as client:
                client.sendall(b"CONNECT /relay?room=ABC234&role=guest HTTP/1.1\r\nHost: localhost\r\n\r\n")
                with client.makefile("rb") as response:
                    self.assertIn(b" 404 ", response.readline())
                    response.read()
        self.assertEqual(writes, [(False, False)] * 4)

    def test_heartbeat_updates_relay_without_changing_the_room_code(self):
        _, lease = self.request("/api/room", {"name": "changing", "port": 7779})
        for relay in ("ABC234", None, ""):
            heartbeat = {"token": lease["token"], "players": 2}
            if relay is not None:
                heartbeat["relay"] = relay
            self.assertEqual(self.request("/api/room/" + lease["code"] + "/heartbeat", heartbeat)[0], 200)
            room = self.request("/api/rooms")[1]["rooms"][0]
            self.assertEqual((room["code"], room["relay"]), (lease["code"], "" if relay == "" else "ABC234"))

    def test_heartbeat_timestamp_is_saved_and_reloaded(self):
        status, lease = self.request("/api/room", {"name": "durable", "port": 7779})
        self.assertEqual(status, 200)
        original = json.loads(Path(self.lobby.DATA).read_text(encoding="utf-8"))
        original_time = original["rooms"][lease["code"]]["updated"]
        self.lobby._now = lambda: original_time + 45
        status, _ = self.request("/api/room/" + lease["code"] + "/heartbeat",
                                 {"token": lease["token"], "players": 2})
        self.assertEqual(status, 200)
        saved = json.loads(Path(self.lobby.DATA).read_text(encoding="utf-8"))
        self.assertEqual(saved["rooms"][lease["code"]]["updated"], original_time + 45)
        self.lobby._rooms.clear()
        self.lobby._load()
        self.assertIn(lease["code"], self.lobby._rooms)

    def test_telemetry_batch_delete_is_all_or_none_when_any_snapshot_changed(self):
        sessions = ["ab" * 8, "cd" * 8]
        date = "2026-12-11"
        self.lobby._tel_day = lambda offset=0: date
        folder = Path(self.lobby.TELEMETRY_DIR) / date
        folder.mkdir(parents=True)
        paths = [folder / (session + ".jsonl") for session in sessions]
        for session in sessions:
            self.lobby._tel_store(session, {"session": session, "events": [{"ev": "initial"}]})
        originals = [path.read_bytes() for path in paths]
        request = {"date": date, "files": [
            {"session": session, "sha256": hashlib.sha256(raw).hexdigest()}
            for session, raw in zip(sessions, originals)]}

        status, _ = self.request("/admin/api/telemetry/clean", request)
        self.assertEqual(status, 401)
        self.assertTrue(all(path.exists() for path in paths))

        self.lobby._tel_store(sessions[1], {"session": sessions[1], "events": [{"ev": "appended"}]})
        current_second = paths[1].read_bytes()
        status, result = self.request("/admin/api/telemetry/clean", request,
                                      token="regression-admin-token")
        self.assertEqual(status, 409)
        self.assertEqual(result.get("reason"), "changed")
        self.assertEqual(result.get("changed"), [sessions[1]])
        self.assertEqual(result.get("missing"), [])
        self.assertEqual([path.read_bytes() for path in paths], [originals[0], current_second])

        request["files"][1]["sha256"] = hashlib.sha256(current_second).hexdigest()
        status, result = self.request("/admin/api/telemetry/clean", request,
                                      token="regression-admin-token")
        self.assertEqual(status, 200)
        self.assertEqual(result.get("deleted"), sessions)
        self.assertFalse(any(path.exists() for path in paths))

    def test_telemetry_batch_delete_missing_member_preserves_existing_files(self):
        sessions = ["ef" * 8, "12" * 8]
        date = "2026-12-11"
        self.lobby._tel_day = lambda offset=0: date
        folder = Path(self.lobby.TELEMETRY_DIR) / date
        folder.mkdir(parents=True)
        existing = folder / (sessions[0] + ".jsonl")
        self.lobby._tel_store(sessions[0], {"session": sessions[0], "events": []})
        raw = existing.read_bytes()
        request = {"date": date, "files": [
            {"session": sessions[0], "sha256": hashlib.sha256(raw).hexdigest()},
            {"session": sessions[1], "sha256": "0" * 64}]}
        status, result = self.request("/admin/api/telemetry/clean", request,
                                      token="regression-admin-token")
        self.assertEqual(status, 404)
        self.assertEqual(result.get("reason"), "missing")
        self.assertEqual(result.get("missing"), [sessions[1]])
        self.assertEqual(existing.read_bytes(), raw)

    def test_partial_filesystem_delete_reports_confirmed_effects_and_invalidates_summary(self):
        sessions = ["ab" * 8, "cd" * 8, "ef" * 8]
        date = "2026-12-11"
        self.lobby._tel_day = lambda offset=0: date
        folder = Path(self.lobby.TELEMETRY_DIR) / date
        for session in sessions:
            self.lobby._tel_store(session, {"env": {"mod": "fixture"}, "events": []})
        paths = [folder / (session + ".jsonl") for session in sessions]
        originals = [path.read_bytes() for path in paths]
        payload = {"date": date, "files": [
            {"session": session, "sha256": hashlib.sha256(raw).hexdigest()}
            for session, raw in zip(sessions, originals)]}
        remove = self.lobby.os.remove

        def fail_second(path):
            if Path(path) == paths[1]:
                raise PermissionError("fixture denied")
            return remove(path)

        self.lobby._tel_cache["at"] = 123.0
        with mock.patch.object(self.lobby.os, "remove", side_effect=fail_second):
            status, result = self.request("/admin/api/telemetry/clean", payload,
                                          token="regression-admin-token")
        self.assertEqual(status, 500)
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("reason"), "partial")
        self.assertEqual(result.get("deleted"), [sessions[0]])
        self.assertEqual(result.get("failed"), [sessions[1]])
        self.assertEqual(result.get("pending"), [sessions[2]])
        self.assertFalse(paths[0].exists())
        self.assertEqual([path.read_bytes() for path in paths[1:]], originals[1:])
        self.assertEqual(self.lobby._tel_cache["at"], 0.0)

    def test_prune_waits_for_ongoing_telemetry_operation(self):
        date = "2026-11-01"
        folder = Path(self.lobby.TELEMETRY_DIR) / date
        folder.mkdir(parents=True)
        path = folder / ("ab" * 8 + ".jsonl")
        path.write_bytes(b"old fixture\n")
        self.lobby._tel_day = lambda offset=0: "2026-12-01"
        attempted = threading.Event()
        gate = threading.Lock()

        class ObservedLock:
            def __enter__(self):
                attempted.set()
                gate.acquire()

            def __exit__(self, *_args):
                gate.release()

        self.lobby._tel_lock = ObservedLock()
        gate.acquire()
        worker = threading.Thread(target=self.lobby._tel_prune)
        worker.start()
        try:
            self.assertTrue(attempted.wait(1), "prune did not acquire the shared telemetry lock")
            self.assertTrue(path.exists(), "prune changed files during another telemetry operation")
        finally:
            gate.release()
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(path.exists())

    def test_relay_peer_enables_tcp_nodelay_and_stops_pump_on_send_failure(self):
        def tcp_pair():
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.connect(listener.getsockname())
            server, _ = listener.accept()
            listener.close()
            return server, client

        self.assertTrue(self.lobby.Handler.disable_nagle_algorithm)
        left, right = tcp_pair()
        try:
            peer = self.lobby.RelayPeer(left, ("127.0.0.1", 1), "host", "NODELAY")
            self.assertEqual(left.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 1)
            right.close()
            left.close()
            self.assertFalse(peer.send(b"ping"))
        finally:
            try:
                left.close()
            except OSError:
                pass
            try:
                right.close()
            except OSError:
                pass

        src_a, src_b = tcp_pair()
        dst_a, dst_b = tcp_pair()
        try:
            src_peer = self.lobby.RelayPeer(src_a, ("127.0.0.1", 1), "host", "PUMP")
            dst_peer = self.lobby.RelayPeer(dst_a, ("127.0.0.1", 2), "guest", "PUMP")
            dst_a.close()
            src_b.sendall(b"hello")
            worker = threading.Thread(target=self.lobby._relay_pump, args=(src_peer, dst_peer))
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive(), "relay pump did not exit after destination send failure")
        finally:
            for sock in (src_a, src_b, dst_a, dst_b):
                try:
                    sock.close()
                except OSError:
                    pass


@unittest.skipUnless((ROOT.parent / "ifz-mod-dev/modpack/tools/lobby_server.py").is_file(),
                     "sibling bundled lobby source required")
class BundledCrossModuleRegressions(CrossModuleRegressions):
    lobby_source = ROOT.parent / "ifz-mod-dev/modpack/tools/lobby_server.py"


if __name__ == "__main__":
    unittest.main(verbosity=2)
