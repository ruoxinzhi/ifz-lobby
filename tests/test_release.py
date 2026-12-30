"""Release package validation, rollback and persistent-data boundaries."""
import copy
import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import bootstrap
from deploy import release
from deploy import runner
from deploy import supervisor
from deploy.runner import canonical_node, idle


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.manifest, self.files = release.build_package(ROOT, "a" * 40, 1)

    def tearDown(self):
        self.tmp.cleanup()

    def legacy_publication(self):
        names = (
            "main.py", "lobby_server.py", "servers.json", "requirements.txt", "config/nodes.json",
            "deploy/bootstrap.py", "deploy/runner.py", "deploy/release.py", "deploy/supervisor.py",
            "deploy/start.sh", "deploy/bootstrap.sh", "deploy/install.sh", "deploy/update.sh",
            "deploy/ifz-lobby.service", "deploy/install_release.py", "deploy/build_release.py",
            "deploy/profile-hook.sh", "tools/admin.html",
        )
        legacy_nodes = {
            "noble": {"port": 30811},
            "de3": {"port": 28068},
            "sgp01": {"port": 26475, "ssh_port": 25380},
        }
        config = json.loads(self.files["config/nodes.json"])
        config["nodes"] = legacy_nodes
        for key in ("node_profiles", "node_urls", "panel_node", "node_aliases"):
            config["common"].pop(key, None)
        contents = {name: self.files[name] for name in names}
        contents["config/nodes.json"] = json.dumps(config).encode()
        servers = json.loads(contents["servers.json"])
        servers["servers"] = ["http://host.noblehost.cc:30811",
                               "http://de3.nodaroo.fun:28068",
                               "http://sg-sgp05.altare.global:26475"]
        contents["servers.json"] = json.dumps(servers).encode()

        manifest = copy.deepcopy(self.manifest)
        manifest["files"] = {name: {"bytes": len(body),
                                    "sha256": hashlib.sha256(body).hexdigest()}
                             for name, body in contents.items()}
        return manifest, contents

    def test_pre_panel_release_still_stages_and_projects_without_panel_files(self):
        manifest, contents = self.legacy_publication()

        release.stage_archive(self.root, self.archive(manifest, contents))
        release.initialize(self.root, "noble", "a" * 40)

        self.assertEqual(release.load_state(self.root)["current"], "a" * 40)
        self.assertEqual((self.root / "servers.json").read_bytes(), contents["servers.json"])
        self.assertFalse((self.root / "panel_start.py").exists())

    def archive(self, manifest=None, contents=None):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as output:
            for name, body in (contents or self.files).items():
                output.writestr("release/" + name, body)
            output.writestr("release/release.json", json.dumps(manifest or self.manifest))
        return result.getvalue()

    def panel_publication(self):
        contents = dict(self.files)
        for name in ("panel_start.py", "deploy/panel_start.py"):
            contents[name] = (ROOT / name).read_bytes().replace(b"\r\n", b"\n")
        manifest = copy.deepcopy(self.manifest)
        manifest.update(revision="b" * 40, sequence=2)
        manifest["files"] = {name: {"bytes": len(body),
                                    "sha256": hashlib.sha256(body).hexdigest()}
                             for name, body in contents.items()}
        return manifest, contents

    def test_bridge_can_stage_and_activate_the_following_panel_publication(self):
        legacy_manifest, legacy_contents = self.legacy_publication()
        release.stage_archive(self.root, self.archive(legacy_manifest, legacy_contents))
        release.initialize(self.root, "noble", "a" * 40)
        (self.root / "rooms.json").write_bytes(b"preserved live rooms")
        manifest, contents = self.panel_publication()

        release.stage_archive(self.root, self.archive(manifest, contents))
        release.request_switch(self.root, "b" * 40)
        release.accept(self.root, "b" * 40)

        self.assertEqual(release.load_state(self.root)["current"], "b" * 40)
        self.assertEqual((self.root / "panel_start.py").read_bytes(), contents["panel_start.py"])
        self.assertEqual((self.root / "deploy/panel_start.py").read_bytes(),
                         contents["deploy/panel_start.py"])
        self.assertEqual((self.root / "rooms.json").read_bytes(), b"preserved live rooms")

    def test_bridge_rejects_an_incomplete_panel_file_set(self):
        manifest, contents = self.panel_publication()
        del contents["deploy/panel_start.py"]
        del manifest["files"]["deploy/panel_start.py"]
        with self.assertRaises(ValueError):
            release.stage_archive(self.root, self.archive(manifest, contents))
        self.assertFalse(release.release_dir(self.root, "b" * 40).exists())

    def test_panel_publication_can_roll_back_to_a_verified_pre_panel_bundle(self):
        legacy_manifest, legacy_contents = self.legacy_publication()
        release.stage_archive(self.root, self.archive(legacy_manifest, legacy_contents))
        release.initialize(self.root, "noble", "a" * 40)
        manifest, contents = self.panel_publication()
        release.stage_archive(self.root, self.archive(manifest, contents))
        release.request_switch(self.root, "b" * 40)

        release.reject(self.root, "b" * 40, "candidate failed")

        self.assertEqual(release.load_state(self.root)["current"], "a" * 40)
        self.assertEqual((self.root / "servers.json").read_bytes(), legacy_contents["servers.json"])
        self.assertFalse((self.root / "panel_start.py").exists())

    def test_verified_bundle_stages_without_touching_running_files_or_data(self):
        for name, body in {"rooms.json": b"live rooms", "admin.token": b"private token",
                           "main.py": b"old entry"}.items():
            (self.root / name).write_bytes(body)
        staged = release.stage_archive(self.root, self.archive())
        self.assertEqual(staged["revision"], "a" * 40)
        self.assertEqual((self.root / "main.py").read_bytes(), b"old entry")
        self.assertEqual((self.root / "rooms.json").read_bytes(), b"live rooms")
        self.assertEqual((self.root / "admin.token").read_bytes(), b"private token")
        self.assertEqual((release.release_dir(self.root, "a" * 40) / "servers.json").read_bytes(),
                         self.files["servers.json"])

    def test_hash_mismatch_keeps_candidate_out_of_the_release_directory(self):
        contents = dict(self.files, **{"main.py": b"print('tampered')\n"})
        with self.assertRaises(ValueError):
            release.stage_archive(self.root, self.archive(contents=contents))
        self.assertFalse(release.release_dir(self.root, "a" * 40).exists())

    def test_valid_hash_does_not_allow_python_syntax_errors(self):
        contents = dict(self.files, **{"main.py": b"def broken(:\n"})
        manifest = copy.deepcopy(self.manifest)
        manifest["files"]["main.py"] = {"bytes": len(contents["main.py"]),
                                       "sha256": hashlib.sha256(contents["main.py"]).hexdigest()}
        with self.assertRaises(ValueError):
            release.stage_archive(self.root, self.archive(manifest, contents))

    def test_package_cannot_write_secrets_or_escape_the_release_directory(self):
        for forbidden in ("admin.token", "../outside.txt", "rooms.json"):
            with self.subTest(path=forbidden):
                contents = dict(self.files, **{forbidden: b"overwrite"})
                manifest = copy.deepcopy(self.manifest)
                manifest["files"][forbidden] = {"bytes": 9,
                                                "sha256": hashlib.sha256(b"overwrite").hexdigest()}
                with self.assertRaises(ValueError):
                    release.stage_archive(self.root, self.archive(manifest, contents))
        self.assertFalse((self.root.parent / "outside.txt").exists())

    def test_node_configuration_is_validated_before_switching(self):
        contents = dict(self.files)
        config = json.loads(contents["config/nodes.json"])
        config["nodes"]["noble"]["port"] = 31037
        contents["config/nodes.json"] = json.dumps(config).encode()
        manifest = copy.deepcopy(self.manifest)
        manifest["files"]["config/nodes.json"] = {
            "bytes": len(contents["config/nodes.json"]),
            "sha256": hashlib.sha256(contents["config/nodes.json"]).hexdigest()}
        with self.assertRaises(ValueError):
            release.stage_archive(self.root, self.archive(manifest, contents))

    def test_bridge_release_keeps_legacy_altara_identity_runnable(self):
        _manifest, contents = self.legacy_publication()
        config = json.loads(contents["config/nodes.json"])
        self.assertEqual(canonical_node("sgp01", config), "sgp01")
        self.assertEqual(canonical_node("de3", config), "de3")
        with self.assertRaises(ValueError):
            canonical_node("altara01", config)

    def test_temporarily_removed_altara_is_not_an_active_node(self):
        config = json.loads(self.files["config/nodes.json"])
        with self.assertRaises(ValueError):
            canonical_node("sgp01", config)
        with self.assertRaises(ValueError):
            canonical_node("altara01", config)
        with self.assertRaises(ValueError):
            canonical_node("de3", config)

    def test_temporarily_removed_altara_stays_stageable_by_deployed_updaters(self):
        config = json.loads(self.files["config/nodes.json"])
        servers = json.loads(self.files["servers.json"])["servers"]
        active = list(config["nodes"])
        self.assertNotIn("altara01", active)
        self.assertEqual(list(config["common"]["node_profiles"]), active)
        self.assertEqual(list(config["common"]["node_urls"]), active)
        self.assertEqual(servers, [config["common"]["node_urls"][name] for name in active])

    def test_temporarily_removed_altara_keeps_its_recovery_profile(self):
        config = json.loads(self.files["config/nodes.json"])
        self.assertEqual(config["disabled_nodes"]["altara01"], {
            "aliases": ["sgp01"],
            "port": 26475,
            "ssh_port": 25380,
            "url": "http://sg-sgp05.altare.global:26475",
        })

    def test_accept_and_reject_preserve_the_last_good_release_and_live_data(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "noble", "a" * 40)
        (self.root / "rooms.json").write_bytes(b"live rooms")
        (self.root / "admin.token").write_bytes(b"private token")
        changed = copy.deepcopy(self.manifest)
        changed.update(revision="b" * 40, sequence=2)
        release.stage_archive(self.root, self.archive(changed))
        release.request_switch(self.root, "b" * 40)
        self.assertEqual(release.load_state(self.root)["current"], "a" * 40)
        release.reject(self.root, "b" * 40, "health failed")
        state = release.load_state(self.root)
        self.assertEqual(state["current"], "a" * 40)
        self.assertIsNone(state["pending"])
        self.assertFalse(release.is_candidate(self.root, changed))
        good = copy.deepcopy(self.manifest)
        good.update(revision="c" * 40, sequence=3)
        release.stage_archive(self.root, self.archive(good))
        release.request_switch(self.root, "c" * 40)
        release.accept(self.root, "c" * 40)
        self.assertEqual(release.load_state(self.root)["previous"], "a" * 40)
        self.assertEqual((self.root / "rooms.json").read_bytes(), b"live rooms")
        self.assertEqual((self.root / "admin.token").read_bytes(), b"private token")

    def test_old_or_repeated_publications_do_not_replace_the_running_release(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "noble", "a" * 40)
        older = dict(self.manifest, revision="b" * 40, sequence=0)
        self.assertFalse(release.is_candidate(self.root, older))
        self.assertFalse(release.is_candidate(self.root, self.manifest))

    def test_api_rate_limit_still_stages_the_exact_published_git_commit(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "noble", "a" * 40)
        candidate = dict(self.manifest, revision="c" * 40, sequence=2)
        advertisement = (b"001e# service=git-upload-pack\n0000003f"
                         + b"b" * 40 + b" refs/heads/deploy\n0000")
        responses = {
            "https://github.com/ruoxinzhi/ifz-lobby.git/info/refs?service=git-upload-pack": advertisement,
            "https://raw.githubusercontent.com/ruoxinzhi/ifz-lobby/" + "b" * 40 + "/release.json":
                json.dumps(candidate).encode(),
            "https://codeload.github.com/ruoxinzhi/ifz-lobby/zip/" + "b" * 40:
                self.archive(candidate),
        }

        def download(url, limit=release.MAX_ARCHIVE):
            if url.startswith("https://api.github.com/"):
                raise urllib.error.HTTPError(url, 403, "rate limit", {}, None)
            return responses[url]

        with mock.patch.object(release, "download", side_effect=download):
            staged = release.fetch_latest(self.root)
        self.assertEqual(staged["revision"], "c" * 40)
        self.assertEqual((release.release_dir(self.root, "c" * 40) / "main.py").read_bytes(),
                         self.files["main.py"])
        self.assertEqual(release.load_state(self.root)["current"], "a" * 40)

    def test_reference_fallback_rejects_truncated_or_wrong_branch_advertisements(self):
        for advertisement in (b"001e# service=git-upload-pack\n0000003f" + b"b" * 5,
                              b"003d" + b"b" * 40 + b" refs/heads/main\n0000",
                              b"003f" + b"z" * 40 + b" refs/heads/deploy\n0000"):
            def download(url, limit=release.MAX_ARCHIVE):
                if url.startswith("https://api.github.com/"):
                    raise urllib.error.HTTPError(url, 403, "rate limit", {}, None)
                return advertisement

            with self.subTest(advertisement=advertisement), \
                 mock.patch.object(release, "download", side_effect=download), \
                 self.assertRaises(ValueError):
                release.fetch_latest(self.root)

    def test_idle_switch_requires_no_rooms_or_waiting_relay_hosts(self):
        self.assertTrue(idle({"rooms": 0, "relay_rooms": 0, "pairs": 0}))
        for active in ({"rooms": 1, "relay_rooms": 0, "pairs": 0},
                       {"rooms": 0, "relay_rooms": 1, "pairs": 0},
                       {"rooms": 0, "relay_rooms": 1, "pairs": 1}, None, {}):
            self.assertFalse(idle(active))

    def test_idle_switch_rechecks_after_quiesce_and_aborts_on_new_work(self):
        class Process:
            pid = 4321

        with mock.patch.object(
                runner, "health",
                side_effect=[{"rooms": 0, "relay_rooms": 0, "pairs": 0},
                             {"rooms": 1, "relay_rooms": 0, "pairs": 0}]), \
             mock.patch.object(runner.release, "request_switch") as request:
            switched = runner.confirm_idle_switch(
                self.root, Process(), "a" * 40, "b" * 40, 30811)
        self.assertFalse(switched)
        request.assert_not_called()
        self.assertFalse((self.root / ".deploy/quiesce.json").exists())

    def test_switch_failure_reopens_admission_and_keeps_running(self):
        free = {"rooms": 0, "relay_rooms": 0, "pairs": 0, "revision": "a" * 40}
        # A full volume may prevent the failure diagnostic as well as the state write.
        (self.root / "update.log").mkdir()
        with mock.patch.object(runner, "health", return_value=free), \
             mock.patch.object(runner.release, "request_switch", side_effect=OSError("state write failed")):
            self.assertIsNone(runner.confirm_idle_switch(self.root, mock.Mock(pid=4321), "a" * 40, "b" * 40, 30811))
        self.assertFalse((self.root / ".deploy/quiesce.json").exists())

    def test_bootstrap_recovers_when_pending_configuration_is_missing(self):
        release.stage_archive(self.root, self.archive(self.manifest))
        release.initialize(self.root, "noble", "a" * 40)
        state = release.load_state(self.root)
        state["pending"] = "b" * 40
        release.save_state(self.root, state)
        launched = []

        def start(command, **kwargs):
            launched.append(kwargs["env"]["IFZ_RELEASE_REVISION"])
            bootstrap._stopping = True
            return mock.Mock(returncode=0)

        with mock.patch.object(bootstrap, "_stopping", False), \
             mock.patch.object(bootstrap.signal, "signal"), \
             mock.patch.object(bootstrap.subprocess, "Popen", side_effect=start):
            bootstrap.run(self.root)
        self.assertEqual(launched, ["a" * 40])
        self.assertIsNone(release.load_state(self.root)["pending"])
        self.assertIn("b" * 40, release.load_state(self.root)["rejected"])

    def test_runner_stop_waits_for_supervisor_ack_before_fallback(self):
        class Process:
            pid = 7654
            returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                request = self.root_path / ".deploy/stop-supervisor.json"
                self.observed = json.loads(request.read_text(encoding="utf-8"))
                release.atomic_json(
                    self.root_path / ".deploy/stop-supervisor-ack.json",
                    {"supervisor_pid": self.pid, "child_pid": 9999, "stopped": True})
                self.returncode = 0
                return 0

            def terminate(self):
                raise AssertionError("acknowledged supervisor should not be terminated")

        process = Process()
        process.root_path = self.root
        self.assertTrue(runner.stop_supervisor(self.root, process, "a" * 40))
        self.assertEqual(process.observed["supervisor_pid"], 7654)
        self.assertFalse((self.root / ".deploy/stop-supervisor.json").exists())

    def test_supervisor_stop_confirms_child_process_has_exited(self):
        child = supervisor.Child()
        child.proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            with mock.patch.object(supervisor, "HEARTBEAT",
                                   str(self.root / ".supervisor.heartbeat")), \
                 mock.patch.object(supervisor, "INSTALL_ROOT", str(self.root)):
                self.assertTrue(child.stop())
            self.assertIsNotNone(child.proc.poll())
        finally:
            if child.proc.poll() is None:
                child.proc.kill()
                child.proc.wait(timeout=5)

    def test_accept_keeps_commit_when_old_release_cleanup_fails(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "noble", "a" * 40)
        manifest, contents = release.build_package(ROOT, "b" * 40, 2)
        release.stage_archive(self.root, self.archive(manifest, contents))
        release.request_switch(self.root, "b" * 40)
        with mock.patch.object(release, "prune", side_effect=OSError("disk busy")):
            result = release.accept(self.root, "b" * 40)
        state = release.load_state(self.root)
        self.assertEqual(state["current"], "b" * 40)
        self.assertIsNone(state["pending"])
        self.assertNotIn("b" * 40, state.get("rejected", {}))
        self.assertTrue(result["committed"])
        self.assertIn("old release cleanup failed", result["warning"])

    def test_bootstrap_uses_validated_candidate_startup_grace(self):
        config = json.loads(self.files["config/nodes.json"])
        config["common"]["startup_seconds"] = 60
        self.files["config/nodes.json"] = json.dumps(config).encode()
        release.validate_configuration(self.files)
        directory = release.release_dir(self.root, "b" * 40)
        (directory / "config").mkdir(parents=True)
        (directory / "config/nodes.json").write_bytes(self.files["config/nodes.json"])
        (self.root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
        state = {"pending": "b" * 40, "current": "a" * 40}
        clock, killed_at, rejected = [0.0], [], []

        class Process:
            pid = 1234
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                killed_at.append(clock[0])
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        def sleep(seconds):
            clock[0] += seconds

        def reject(*args):
            rejected.append(args)
            bootstrap._stopping = True

        previous_stopping = bootstrap._stopping
        try:
            bootstrap._stopping = False
            with mock.patch.object(bootstrap.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(bootstrap.time, "sleep", side_effect=sleep), \
                 mock.patch.object(bootstrap.subprocess, "Popen", return_value=Process()), \
                 mock.patch.object(bootstrap.signal, "signal"), \
                 mock.patch.object(bootstrap.release, "load_state", return_value=state), \
                 mock.patch.object(bootstrap.release, "reject", side_effect=reject):
                bootstrap.run(self.root)
        finally:
            bootstrap._stopping = previous_stopping
        self.assertEqual(killed_at, [60.0])
        self.assertEqual(len(rejected), 1)

    def test_bootstrap_shares_deadline_and_accepts_ready_just_before_it(self):
        config = json.loads(self.files["config/nodes.json"])
        config["common"]["startup_seconds"] = 60
        directory = release.release_dir(self.root, "b" * 40)
        (directory / "config").mkdir(parents=True)
        (directory / "config/nodes.json").write_text(json.dumps(config), encoding="utf-8")
        state = {"pending": "b" * 40, "current": "a" * 40}
        clock, launched, accepted, rejected = [0.0], [], [], []

        class Process:
            pid = 1234
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

        def launch(*args, **kwargs):
            launched.append(kwargs["env"])
            clock[0] += 1.0
            return Process()

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] >= 59.75:
                ready = self.root / ".deploy/ready.json"
                ready.write_text(json.dumps({"revision": "b" * 40, "pid": 1234}), encoding="utf-8")

        def accept(*args):
            accepted.append(args)
            bootstrap._stopping = True

        def reject(*args):
            rejected.append(args)
            bootstrap._stopping = True

        previous_stopping = bootstrap._stopping
        try:
            bootstrap._stopping = False
            with mock.patch.object(bootstrap.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(bootstrap.time, "sleep", side_effect=sleep), \
                 mock.patch.object(bootstrap.subprocess, "Popen", side_effect=launch), \
                 mock.patch.object(bootstrap.signal, "signal"), \
                 mock.patch.object(bootstrap.release, "load_state", return_value=state), \
                 mock.patch.object(bootstrap.release, "accept", side_effect=accept), \
                 mock.patch.object(bootstrap.release, "reject", side_effect=reject):
                bootstrap.run(self.root)
        finally:
            bootstrap._stopping = previous_stopping
        self.assertEqual(float(launched[0].get("IFZ_RELEASE_STARTUP_DEADLINE", -1)), 60.0)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(rejected, [])

    def test_runner_does_not_accept_health_that_finishes_after_shared_deadline(self):
        directory = release.release_dir(self.root, "b" * 40)
        (directory / "config").mkdir(parents=True)
        config = json.loads(self.files["config/nodes.json"])
        config["common"]["startup_seconds"] = 60
        (directory / "config/nodes.json").write_text(json.dumps(config), encoding="utf-8")
        (self.root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
        clock, timeouts = [59.5], []

        class Process:
            pid = 4321
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

        def delayed_health(_port, timeout=2):
            timeouts.append(timeout)
            clock[0] += 0.75
            runner._stopping = True
            return {"ok": True, "revision": "b" * 40}

        previous_stopping = runner._stopping
        try:
            runner._stopping = False
            with mock.patch.dict(runner.os.environ, {
                    "IFZ_INSTALL_ROOT": str(self.root), "IFZ_RELEASE_REVISION": "b" * 40,
                    "IFZ_RELEASE_STARTUP_DEADLINE": "60.0", "IFZ_RELEASE_CHECK_SECS": "0"}), \
                 mock.patch.object(runner.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(runner.time, "sleep"), \
                 mock.patch.object(runner.subprocess, "Popen", return_value=Process()), \
                 mock.patch.object(runner.signal, "signal"), \
                 mock.patch.object(runner, "stop_supervisor", return_value=True), \
                 mock.patch.object(runner, "health", side_effect=delayed_health):
                result = runner.run()
        finally:
            runner._stopping = previous_stopping
        self.assertEqual(result, 1)
        self.assertFalse((self.root / ".deploy/ready.json").exists())
        self.assertEqual(timeouts, [0.5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
