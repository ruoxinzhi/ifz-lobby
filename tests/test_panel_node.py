"""First install and fixed-address validation for the Python-only panel node."""
import io
import hashlib
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import panel_start, release, runner


def load_root_panel_entry():
    path = ROOT / "panel_start.py"
    spec = importlib.util.spec_from_file_location("ifz_lobby_panel_root", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PanelNodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.manifest, self.files = release.build_package(ROOT, "a" * 40, 1)

    def tearDown(self):
        self.tmp.cleanup()

    def archive(self, manifest=None, contents=None):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as output:
            for name, body in (contents or self.files).items():
                output.writestr("release/" + name, body)
            output.writestr("release/release.json", json.dumps(manifest or self.manifest))
        return result.getvalue()

    def configured_package(self):
        contents = dict(self.files)
        config = json.loads(contents["config/nodes.json"])
        config["nodes"] = {
            "core": {"port": 30811},
            "panel-v2": {"port": 31037},
            "asia": {"port": 26475, "ssh_port": 25380},
            "west-container": {"port": 28068, "region": "west"},
        }
        config["common"]["node_profiles"] = {
            "noble": "core", "noble02": "panel-v2", "altara01": "asia",
            "west-edge": "west-container"}
        config["common"]["node_aliases"] = {"sgp-legacy": "altara01"}
        config["common"]["node_urls"] = {
            "noble": "http://host.noblehost.cc:30811",
            "noble02": "http://5.175.222.202:31037",
            "altara01": "http://sg-sgp05.altare.global:26475",
            "west-edge": "https://west.nodaroo.fun:28068"}
        config["common"]["panel_node"] = "noble02"
        contents["config/nodes.json"] = json.dumps(config).encode("utf-8")
        servers = json.loads(contents["servers.json"])
        servers["servers"] = list(config["common"]["node_urls"].values())
        contents["servers.json"] = json.dumps(servers).encode("utf-8")
        manifest = json.loads(json.dumps(self.manifest))
        for name in ("config/nodes.json", "servers.json"):
            body = contents[name]
            manifest["files"][name] = {
                "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        return manifest, contents

    def test_published_configuration_accepts_only_the_registered_ip_and_port(self):
        config = release.validate_configuration(self.files)
        self.assertIn("panel_start.py", self.manifest["files"])
        self.assertIn("deploy/panel_start.py", self.manifest["files"])
        self.assertEqual(
            set(config["nodes"]),
            {"noble", "noble02", "altara01", "windows", "linuxs"},
        )
        self.assertEqual(config["nodes"]["noble02"]["port"], 31037)
        self.assertEqual(config["nodes"]["altara01"]["port"], 26475)
        self.assertEqual(config["nodes"]["windows"]["port"], 31037)
        self.assertEqual(config["nodes"]["linuxs"]["port"], 31037)

        for endpoint in ("http://5.175.222.203:31037", "http://5.175.222.202:31038"):
            with self.subTest(endpoint=endpoint):
                files = dict(self.files)
                servers = json.loads(files["servers.json"])
                servers["servers"][-1] = endpoint
                files["servers.json"] = json.dumps(servers).encode("utf-8")
                with self.assertRaises(ValueError):
                    release.validate_configuration(files)

    def test_first_start_installs_verified_panel_profile_without_replacing_rooms(self):
        live_rooms = b'{"rooms":["existing"]}'
        (self.root / "rooms.json").write_bytes(live_rooms)
        with mock.patch.object(panel_start, "load_release", return_value=release), \
             mock.patch.object(release, "published_commit", return_value="b" * 40), \
             mock.patch.object(release, "download", return_value=self.archive()):
            installed = panel_start.ensure_installed(self.root)

        self.assertEqual(installed["revision"], "a" * 40)
        self.assertFalse(release.release_dir(self.root, "b" * 40).exists())
        self.assertEqual(json.loads((self.root / ".node.json").read_text(encoding="utf-8"))["node"],
                         "noble02")
        self.assertEqual((self.root / "rooms.json").read_bytes(), live_rooms)

    def test_first_start_resolves_panel_identity_from_configuration(self):
        manifest, contents = self.configured_package()
        config = release.validate_configuration(contents)
        self.assertEqual(runner.canonical_node("noble02", config), "noble02")
        self.assertEqual(release.node_profile(config, "noble02"), config["nodes"]["panel-v2"])
        with mock.patch.object(panel_start, "load_release", return_value=release), \
             mock.patch.object(release, "published_commit", return_value="b" * 40), \
             mock.patch.object(release, "download", return_value=self.archive(manifest, contents)):
            installed = panel_start.ensure_installed(self.root)

        self.assertEqual(installed["revision"], "a" * 40)
        self.assertEqual(json.loads((self.root / ".node.json").read_text(encoding="utf-8"))["node"],
                         "noble02")
        self.assertEqual(release.load_state(self.root)["current"], "a" * 40)

    def test_first_start_uses_manifest_revision_not_deploy_branch_commit(self):
        published_revision = "a" * 40
        source_revision = "b" * 40
        self.manifest["revision"] = source_revision
        with mock.patch.object(panel_start, "load_release", return_value=release), \
             mock.patch.object(release, "published_commit", return_value=published_revision), \
             mock.patch.object(release, "download", return_value=self.archive()):
            installed = panel_start.ensure_installed(self.root)

        self.assertEqual(installed["revision"], source_revision)
        self.assertEqual(release.load_state(self.root)["current"], source_revision)

    def test_first_start_fetches_the_release_engine_as_python(self):
        engine_source = (ROOT / "deploy" / "release.py").read_bytes()
        with mock.patch.object(panel_start, "download", return_value=engine_source):
            engine = panel_start.load_release(self.root)
        self.assertEqual(engine.REPOSITORY, "ruoxinzhi/ifz-lobby")
        self.assertTrue((self.root / "deploy" / "release.py").is_file())

    def test_first_start_refreshes_a_stale_release_engine(self):
        engine_path = self.root / "deploy" / "release.py"
        engine_path.parent.mkdir(parents=True)
        engine_path.write_bytes(b"stale_engine = True\n")
        current_engine = (ROOT / "deploy" / "release.py").read_bytes()
        with mock.patch.object(panel_start, "download", return_value=current_engine):
            engine = panel_start.load_release(self.root)

        self.assertEqual(engine.REPOSITORY, "ruoxinzhi/ifz-lobby")
        self.assertEqual(engine_path.read_bytes(), current_engine)

    def test_root_panel_entry_refreshes_an_existing_deploy_entry(self):
        self.assertTrue((ROOT / "panel_start.py").is_file())
        entry = load_root_panel_entry()
        target = self.root / "deploy" / "panel_start.py"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"stale_entry = True\n")
        current_entry = (ROOT / "deploy" / "panel_start.py").read_bytes()

        with mock.patch.object(entry, "download", return_value=current_entry):
            changed = entry.refresh(self.root)

        self.assertTrue(changed)
        self.assertEqual(target.read_bytes(), current_entry)

    def test_root_panel_entry_uses_valid_local_entry_when_network_is_unavailable(self):
        self.assertTrue((ROOT / "panel_start.py").is_file())
        entry = load_root_panel_entry()
        target = self.root / "deploy" / "panel_start.py"
        target.parent.mkdir(parents=True)
        current_entry = (ROOT / "deploy" / "panel_start.py").read_bytes()
        target.write_bytes(current_entry)

        with mock.patch.object(entry, "download", side_effect=OSError("offline")):
            changed = entry.refresh(self.root)

        self.assertFalse(changed)
        self.assertEqual(target.read_bytes(), current_entry)

    def test_release_engine_network_failure_can_use_a_valid_local_copy(self):
        engine_path = self.root / "deploy" / "release.py"
        engine_path.parent.mkdir(parents=True)
        engine_source = (ROOT / "deploy" / "release.py").read_bytes()
        engine_path.write_bytes(engine_source)
        with mock.patch.object(panel_start, "download", side_effect=OSError("offline")):
            engine = panel_start.load_release(self.root)

        self.assertEqual(engine.REPOSITORY, "ruoxinzhi/ifz-lobby")
        self.assertEqual(engine_path.read_bytes(), engine_source)

    def test_panel_entry_refuses_to_repurpose_another_node_installation(self):
        release.stage_archive(self.root, self.archive())
        release.initialize(self.root, "noble", "a" * 40)
        with mock.patch.object(panel_start, "load_release", return_value=release), \
             self.assertRaises(ValueError):
            panel_start.ensure_installed(self.root)

    def test_retired_identity_aliases_are_loaded_from_release_configuration(self):
        _manifest, contents = self.configured_package()
        config = release.validate_configuration(contents)
        self.assertEqual(runner.canonical_node("sgp-legacy", config), "altara01")

    def test_release_rejects_aliases_that_do_not_resolve_to_a_stable_identity(self):
        manifest, contents = self.configured_package()
        config = json.loads(contents["config/nodes.json"])
        config["common"]["node_aliases"]["orphan"] = "missing-node"
        contents["config/nodes.json"] = json.dumps(config).encode("utf-8")
        manifest["files"]["config/nodes.json"] = {
            "bytes": len(contents["config/nodes.json"]),
            "sha256": hashlib.sha256(contents["config/nodes.json"]).hexdigest()}

        with self.assertRaisesRegex(ValueError, "identity aliases"):
            release.validate_configuration(contents)

    def test_existing_legacy_panel_keeps_its_identity_until_config_migration(self):
        contents = dict(self.files)
        config = json.loads(contents["config/nodes.json"])
        for name in ("panel_node", "node_profiles", "node_urls"):
            config["common"].pop(name, None)
        contents["config/nodes.json"] = json.dumps(config).encode("utf-8")
        manifest = json.loads(json.dumps(self.manifest))
        body = contents["config/nodes.json"]
        manifest["files"]["config/nodes.json"] = {
            "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        release.stage_archive(self.root, self.archive(manifest, contents))
        release.initialize(self.root, "noble02", "a" * 40)

        with mock.patch.object(panel_start, "load_release", return_value=release):
            self.assertIsNone(panel_start.ensure_installed(self.root))
        self.assertEqual(json.loads((self.root / ".node.json").read_text(encoding="utf-8"))["node"],
                         "noble02")


if __name__ == "__main__":
    unittest.main(verbosity=2)
