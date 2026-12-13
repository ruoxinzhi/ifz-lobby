"""Release package validation, rollback and persistent-data boundaries."""
import copy
import hashlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import release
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
        config = json.loads(contents["config/nodes.json"])
        config["nodes"] = {"noble": {"port": 30811}, "noble02": {"port": 31037},
                           "altara01": {"port": 26475, "ssh_port": 25380}}
        contents["config/nodes.json"] = json.dumps(config).encode()
        contents["servers.json"] = json.dumps({"servers": [
            "http://host.noblehost.cc:30811", "http://5.175.222.202:31037",
            "http://sg-sgp05.altare.global:26475"]}).encode()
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
        self.assertEqual(canonical_node("sgp01", json.loads(contents["config/nodes.json"])),
                         "altara01")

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
        config["nodes"]["altara01"]["port"] = 25380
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

    def test_retired_altara_identity_maps_to_the_current_profile(self):
        config = json.loads(self.files["config/nodes.json"])
        self.assertEqual(canonical_node("sgp01", config), "altara01")
        self.assertEqual(canonical_node("altara01", config), "altara01")
        with self.assertRaises(ValueError):
            canonical_node("de3", config)

    def test_accept_and_reject_preserve_the_last_good_release_and_live_data(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "altara01", "a" * 40)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
