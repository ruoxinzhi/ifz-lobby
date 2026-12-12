"""First install and fixed-address validation for the Python-only panel node."""
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import panel_start, release


class PanelNodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.manifest, self.files = release.build_package(ROOT, "a" * 40, 1)

    def tearDown(self):
        self.tmp.cleanup()

    def archive(self):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as output:
            for name, body in self.files.items():
                output.writestr("release/" + name, body)
            output.writestr("release/release.json", json.dumps(self.manifest))
        return result.getvalue()

    def test_published_configuration_accepts_only_the_registered_ip_and_port(self):
        config = release.validate_configuration(self.files)
        self.assertEqual(config["nodes"]["panel01"]["port"], 31037)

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
             mock.patch.object(release, "published_commit", return_value="a" * 40), \
             mock.patch.object(release, "download", return_value=self.archive()):
            installed = panel_start.ensure_installed(self.root)

        self.assertEqual(installed["revision"], "a" * 40)
        self.assertEqual(json.loads((self.root / ".node.json").read_text(encoding="utf-8"))["node"],
                         "panel01")
        self.assertEqual((self.root / "rooms.json").read_bytes(), live_rooms)

    def test_first_start_fetches_the_release_engine_as_python(self):
        engine_source = (ROOT / "deploy" / "release.py").read_bytes()
        with mock.patch.object(panel_start, "download", return_value=engine_source):
            engine = panel_start.load_release(self.root)
        self.assertEqual(engine.REPOSITORY, "ruoxinzhi/ifz-lobby")
        self.assertTrue((self.root / "deploy" / "release.py").is_file())

    def test_panel_entry_refuses_to_repurpose_another_node_installation(self):
        state = self.root / ".deploy" / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text("{}", encoding="utf-8")
        (self.root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            panel_start.ensure_installed(self.root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
