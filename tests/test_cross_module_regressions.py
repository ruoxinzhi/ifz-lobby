"""Regression coverage for state shared by the lobby and its ops client."""
import hashlib
import importlib.util
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from urllib.parse import urlsplit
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

    def request(self, path, payload=None, token=None, method=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Admin-Token"] = token
        request = urllib.request.Request(self.url + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers=headers, method=method or ("POST" if payload is not None else "GET"))
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as response:
            return response.code, json.load(response)

    def test_published_lobby_hosts_are_in_the_client_allowlist(self):
        client = ROOT.parent / "ifz-mod-dev" / "modpack" / "src" / "NetServers.cs"
        if not client.is_file():
            self.skipTest("client source is unavailable")
        source = client.read_text(encoding="utf-8")
        block = source.split("AllowedDomains =", 1)[1].split("};", 1)[0]
        allowed = set(re.findall(r'"([^"]+)"', block))
        panel = re.search(r'ApprovedPanelEndpoint = "([^"]+)"', source).group(1)
        published = json.loads((ROOT / "servers.json").read_text(encoding="utf-8"))["servers"]
        accepted = []
        for url in published:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            exact_panel = "%s://%s" % (parsed.scheme, parsed.netloc) == panel
            domain_ok = any(host == suffix or host.endswith("." + suffix)
                            for suffix in allowed)
            if exact_panel or domain_ok:
                accepted.append(url)
        self.assertEqual(accepted, published)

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

    def test_invalid_persisted_rooms_are_ignored_without_breaking_search(self):
        status, lease = self.request("/api/room", {"name": "healthy", "port": 7779})
        self.assertEqual(status, 200)
        path = Path(self.lobby.DATA)
        saved = json.loads(path.read_text(encoding="utf-8"))
        healthy = saved["rooms"][lease["code"]]
        saved["rooms"]["BROKEN"] = {"name": "missing endpoint", "updated": healthy["updated"]}
        saved["rooms"]["NEG444"] = dict(healthy, name="bad port", port=70000)
        path.write_text(json.dumps(saved), encoding="utf-8")

        self.lobby._rooms.clear()
        self.lobby._load()

        status, listing = self.request("/api/rooms")
        self.assertEqual(status, 200)
        self.assertEqual([room["code"] for room in listing["rooms"]], [lease["code"]])

    def test_reported_player_count_is_clamped_to_room_capacity(self):
        status, lease = self.request(
            "/api/room", {"name": "capped", "port": 7779, "players": -5})
        self.assertEqual(status, 200)
        listed = self.request("/api/rooms")[1]["rooms"]
        self.assertEqual(listed[0]["players"], 1)

        status, _ = self.request(
            "/api/room/" + lease["code"] + "/heartbeat",
            {"token": lease["token"], "players": 999})
        self.assertEqual(status, 200)
        listed = self.request("/api/rooms")[1]["rooms"]
        self.assertEqual(listed[0]["players"], 8)

    def test_failed_heartbeat_does_not_publish_or_later_persist_unconfirmed_route(self):
        _, lease = self.request("/api/room", {"name": "durable", "port": 7779, "relay": "ABC234"})
        code = lease["code"]
        before = dict(self.lobby._rooms[code])
        heartbeat = {"token": lease["token"], "players": 4, "city": "other", "relay": "XYZ234"}
        with mock.patch.object(self.lobby, "_save_locked", return_value=False):
            status, _ = self.request("/api/room/" + code + "/heartbeat", heartbeat)
        self.assertEqual(status, 500)
        room = self.request("/api/rooms")[1]["rooms"][0]
        self.assertEqual((room["players"], room["city"], room["relay"]), (1, "", "ABC234"))
        self.assertEqual(self.lobby._rooms[code], before)
        self.assertEqual(self.request("/api/room", {"name": "another", "port": 7780})[0], 200)
        self.assertEqual(json.loads(Path(self.lobby.DATA).read_bytes())["rooms"][code], before)
        self.assertEqual(self.request("/api/room/" + code + "/heartbeat", heartbeat)[0], 200)
        self.assertEqual(self.lobby._rooms[code]["relay"], "XYZ234")

    def test_room_access_logs_keep_status_without_query_values(self):
        import io
        from contextlib import redirect_stdout
        _, lease = self.request("/api/room", {"name": "log fixture", "port": 7779})
        path = "/api/room/" + lease["code"]
        output = io.StringIO()
        with redirect_stdout(output):
            status, _ = self.request(path + "?token=" + lease["token"], method="DELETE")
        self.assertEqual(status, 200)
        self.assertTrue(path in output.getvalue() and "200" in output.getvalue())
        self.assertFalse("?" in output.getvalue() or lease["token"] in output.getvalue())

    def test_session_detail_renders_untrusted_metadata_as_text(self):
        self.assertIn('$("dmeta").textContent = [', self.lobby.ADMIN_HTML)
        self.assertNotIn('$("dmeta").innerHTML', self.lobby.ADMIN_HTML)

    def test_registration_and_unregister_failures_do_not_claim_success(self):
        with mock.patch.object(self.lobby, "_save_locked", return_value=False):
            status, body = self.request("/api/room", {"name": "not durable", "port": 7779})
        self.assertEqual(status, 500)
        self.assertFalse(body["ok"])
        self.assertEqual(self.lobby._rooms, {})

        status, lease = self.request("/api/room", {"name": "durable", "port": 7779})
        self.assertEqual(status, 200)
        with mock.patch.object(self.lobby, "_save_locked", return_value=False):
            status, body = self.request(
                "/api/room/" + lease["code"] + "?token=" + lease["token"],
                method="DELETE")
        self.assertEqual(status, 500)
        self.assertFalse(body["ok"])
        self.assertIn(lease["code"], self.lobby._rooms)

    def test_quiesce_marker_blocks_new_rooms_and_relays_for_its_runner(self):
        marker = self.root / ".deploy" / "quiesce.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({
            "runner_pid": 4242, "supervisor_pid": 4343,
            "revision": "a" * 40,
        }), encoding="utf-8")
        env = {
            "IFZ_INSTALL_ROOT": str(self.root),
            "IFZ_RUNNER_PID": "4242",
            "IFZ_DEPLOYMENT_REVISION": "a" * 40,
        }
        with mock.patch.dict(os.environ, env):
            status, body = self.request("/api/room", {"name": "blocked", "port": 7779})
            peer = type("Peer", (), {"room": "ABC234", "role": "host"})()
            slot, refusal = self.lobby._claim_relay(peer)
        self.assertEqual(status, 503)
        self.assertFalse(body["ok"])
        self.assertIsNone(slot)
        self.assertEqual(refusal, (503, "lobby switching"))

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

    def test_summary_uses_latest_cumulative_link_stats_once_per_session(self):
        session = "ab" * 8
        payload = lambda direct, epoch: {
            "v": 1, "session": session,
            "env": {"mod": "IFZ.ModPack", "os": "Windows", "game": "fixture",
                    "net": {"epoch": epoch, "direct": direct}},
            "events": [],
        }
        for direct, epoch in ((1, 0), (2, 0), (4, 1)):
            status, _ = self.request("/api/telemetry", payload(direct, epoch))
            self.assertEqual(status, 200)
        summary = self.lobby._tel_summary(1)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["link_direct"], 6)
        self.assertEqual(summary["mod"], {"IFZ.ModPack": 1})
        self.assertIn("sum.link_direct", self.lobby.ADMIN_HTML)

    def test_partial_cumulative_link_samples(self):
        session = "ab" * 8
        for net in ({"epoch": 1, "direct": 2, "relay": 3}, {"epoch": 1, "relay": 4},
                    None, {"epoch": 1, "direct": 3, "relay": 4}):
            self.lobby._tel_store(session, {"env": {"mod": "测试", "net": net}, "events": []})
        summary = self.lobby._tel_summary(1)
        self.assertEqual((summary["link_direct"], summary["link_relay"]), (3, 4))

    def test_epoch_appearing_after_local_counters_does_not_recount(self):
        session = "ab" * 8
        for net in ({"direct": 2, "relay": 3}, None,
                    {"epoch": 7, "direct": 3, "relay": 4},
                    {"epoch": 7, "direct": 4}):
            self.lobby._tel_store(session, {"env": {"mod": "测试", "net": net}, "events": []})
        summary = self.lobby._tel_summary(1)
        self.assertEqual((summary["link_direct"], summary["link_relay"]), (4, 4))

    def test_archive_bytes_count_the_utf8_records_on_disk(self):
        self.lobby._tel_store("ab" * 8, {"env": {"mod": "测试"}, "events": []})
        path = next(Path(self.lobby.TELEMETRY_DIR).rglob("*.jsonl"))
        self.assertEqual(self.lobby._tel_stats["bytes"], path.stat().st_size)

    def test_summary_discards_a_scan_when_telemetry_changes_mid_read(self):
        session = "ab" * 8
        body = {
            "v": 1, "session": session,
            "env": {"mod": "IFZ.ModPack", "net": {"direct": 1}},
            "events": [],
        }
        self.lobby._tel_store(session, body)
        original = self.lobby._tel_absorb_events
        calls = [0]

        def absorb(out, payload):
            original(out, payload)
            calls[0] += 1
            if calls[0] == 1:
                self.lobby._tel_store("cd" * 8, dict(body, session="cd" * 8))

        with mock.patch.object(self.lobby, "_tel_absorb_events", side_effect=absorb):
            summary = self.lobby._tel_summary(1)
        self.assertEqual(summary["sessions"], 2)
        self.assertGreaterEqual(calls[0], 2)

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

    def test_relay_fin_preserves_reverse_traffic_and_releases_the_seat(self):
        def wait_for_seat(hosts):
            deadline = time.monotonic() + 2
            while True:
                state = self.request("/api/relay?room=ABC234")[1]
                if (state["hosts"], state["free"], state["guests"]) == (hosts, hosts, 0):
                    return
                if time.monotonic() >= deadline:
                    self.fail("relay seat did not settle: %r" % state)
                time.sleep(.01)

        def connect(role):
            client = socket.create_connection(self.server.server_address, timeout=3)
            self.addCleanup(client.close)
            client.sendall(b"CONNECT /relay?room=ABC234&role=" + role + b" HTTP/1.1\r\nHost: localhost\r\n\r\n")
            response = b""
            while not response.endswith(b"\r\n\r\n"):
                block = client.recv(2048)
                self.assertTrue(block)
                response += block
            self.assertTrue(response.startswith(b"HTTP/1.1 200 "), response)
            return client

        host = connect(b"host")
        # The host advertises its slot only after flushing the 200 response.
        wait_for_seat(1)
        guest = connect(b"guest")
        payload = bytes(range(256)) * 1025
        host.sendall(payload)
        host.shutdown(socket.SHUT_WR)
        with guest.makefile("rb") as stream:
            self.assertEqual(stream.read(), payload)
        # FIN ends only the host's send side. A last peer frame is still valid.
        guest.sendall(b"last reply")
        guest.shutdown(socket.SHUT_WR)
        with host.makefile("rb") as stream:
            self.assertEqual(stream.read(), b"last reply")
        wait_for_seat(0)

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
