"""Cross-platform server provisioning behavior."""
import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "deploy" / "provision.py"


def load_provision():
    if not PROVISION.is_file():
        raise AssertionError("deploy/provision.py is missing")
    spec = importlib.util.spec_from_file_location("ifz_provision", PROVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProvisioningTests(unittest.TestCase):
    def test_first_no_autostart_install_keeps_runtime_report_fields(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-first-") as directory:
            root = Path(directory) / "root"

            def install(install_root, node, python):
                install_root = Path(install_root)
                revision = "c" * 40
                release_root = install_root / ".deploy" / "releases" / revision
                release_root.mkdir(parents=True)
                (install_root / ".deploy" / "state.json").write_text(
                    json.dumps({"schema": 1, "current": revision}), encoding="utf-8")
                (install_root / ".node.json").write_text(
                    json.dumps({"node": node}), encoding="utf-8")
                (install_root / "main.py").write_text("# entry\n", encoding="utf-8")
                (release_root / "main.py").write_text("# release\n", encoding="utf-8")
                (release_root / "release.json").write_text("{}\n", encoding="utf-8")

            output = io.StringIO()
            with mock.patch.object(provision, "selected_python", return_value=Path(sys.executable)), \
                 mock.patch.object(provision, "python_supported", return_value=True), \
                 mock.patch.object(provision, "check_disk_space"), \
                 mock.patch.object(provision, "install_release", side_effect=install), \
                 contextlib.redirect_stdout(output):
                code = provision.main([
                    "--platform", "linux", "--root", str(root), "--node", "noble",
                    "--python", sys.executable, "--no-autostart", "--json",
                ])

            report = json.loads(output.getvalue())
            self.assertEqual(code, 0)
            self.assertTrue(report["installed"])
            self.assertEqual(report["service"], "disabled")
            self.assertFalse(report["autostart"])
            self.assertEqual(report["platform"], "linux")
            self.assertEqual(report["release"], "c" * 40)

    def test_linux_service_runs_the_stable_entry_and_restarts_after_failure(self):
        provision = load_provision()
        unit = provision.systemd_unit(
            "/srv/ifz lobby",
            "/usr/bin/python3",
            user="root",
            service_name="ifz-lobby",
        )
        self.assertIn("WorkingDirectory=/srv/ifz\\x20lobby", unit)
        self.assertIn(
            "ExecStart=/usr/bin/python3 -u -B /srv/ifz\\x20lobby/main.py", unit
        )
        self.assertEqual(
            provision.systemd_escape_path("/srv/100%/cash$dir"),
            "/srv/100%%/cash$dir",
        )
        self.assertEqual(
            provision.systemd_exec_path("/srv/100%/cash$dir"),
            "/srv/100%%/cash$$dir",
        )
        self.assertIn("Restart=always", unit)
        self.assertIn("WantedBy=multi-user.target", unit)

    def test_windows_task_starts_the_immutable_bootstrap_at_boot_as_system(self):
        provision = load_provision()
        root = Path(r"C:\Program Data\IFZ-Lobby")
        command = provision.windows_task_command(root, r"C:\Python312\python.exe")
        self.assertEqual(command[:2], ["schtasks", "/Create"])
        self.assertIn("ONSTART", command)
        self.assertIn("SYSTEM", command)
        self.assertIn("HIGHEST", command)
        self.assertIn("/F", command)
        launcher = command[command.index("/TR") + 1]
        self.assertIn(r"C:\Program Data\IFZ-Lobby\run-ifz-lobby.cmd", launcher)
        self.assertTrue(launcher.startswith('"'))
        self.assertTrue(launcher.endswith('"'))

    def test_windows_launcher_sets_root_and_invokes_main_with_the_selected_python(self):
        provision = load_provision()
        root = Path(r"C:\Program Data\IFZ-Lobby")
        text = provision.windows_launcher(root, r"C:\Python312\python.exe")
        self.assertIn(r'cd /d "C:\Program Data\IFZ-Lobby"', text)
        self.assertIn(r'set "IFZ_INSTALL_ROOT=C:\Program Data\IFZ-Lobby"', text)
        self.assertIn(
            r'"C:\Python312\python.exe" -u -B "C:\Program Data\IFZ-Lobby\main.py"',
            text,
        )

    def test_existing_node_is_resumed_and_a_different_node_is_rejected(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory)
            (root / "config").mkdir()
            shutil.copyfile(ROOT / "config" / "nodes.json", root / "config" / "nodes.json")
            (root / ".deploy").mkdir()
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "a" * 40}), encoding="utf-8"
            )
            release_root = root / ".deploy" / "releases" / ("a" * 40)
            release_root.mkdir(parents=True)
            (release_root / "main.py").write_text("# release\n", encoding="utf-8")
            (release_root / "release.json").write_text("{}\n", encoding="utf-8")
            (root / "main.py").write_text("# projected\n", encoding="utf-8")
            (root / ".node.json").write_text(
                json.dumps({"node": "noble"}), encoding="utf-8"
            )
            value = provision.resolve_deployment(root, "noble")
            self.assertEqual(value["node"], "noble")
            self.assertEqual(value["port"], 30811)
            self.assertTrue(value["installed"])
            with self.assertRaisesRegex(ValueError, "different node"):
                provision.resolve_deployment(root, "altara01")

    def test_dry_run_reports_declared_parameters_without_creating_the_target(self):
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "not-created"
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(PROVISION),
                    "--dry-run",
                    "--json",
                    "--platform",
                    "linux",
                    "--root",
                    str(root),
                    "--node",
                    "noble",
                    "--python",
                    sys.executable,
                    "--no-autostart",
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["node"], "noble")
            self.assertEqual(data["port"], 30811)
            self.assertFalse(data["installed"])
            self.assertFalse(data["autostart"])
            self.assertFalse(root.exists())

    def test_systemd_registration_writes_the_unit_and_enables_it(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            base = Path(directory)
            root = base / "lobby"
            system_root = base / "system"
            (root / "config").mkdir(parents=True)
            (root / ".deploy").mkdir()
            (root / "deploy").mkdir()
            shutil.copyfile(ROOT / "config" / "nodes.json", root / "config" / "nodes.json")
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "b" * 40}), encoding="utf-8"
            )
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            (root / "main.py").write_text("# fixture\n", encoding="utf-8")
            (system_root / "run" / "systemd" / "system").mkdir(parents=True)
            (system_root / "etc" / "systemd" / "system").mkdir(parents=True)
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if command[:2] == ["ufw", "status"]:
                    return SimpleNamespace(returncode=0, stdout="Status: active\n", stderr="")
                return SimpleNamespace(returncode=0)

            backend = provision.install_linux_service(
                "/srv/ifz-lobby",
                "/usr/bin/python3",
                system_root=system_root,
                runner=runner,
                autostart=True,
            )
            self.assertEqual(backend, "systemd")
            unit = (system_root / "etc" / "systemd" / "system" / "ifz-lobby.service").read_text(
                encoding="utf-8"
            )
            self.assertIn("/srv/ifz-lobby", unit)
            self.assertIn("/usr/bin/python3", unit)
            self.assertIn(["systemctl", "daemon-reload"], commands)
            self.assertIn(["systemctl", "enable", "ifz-lobby"], commands)
            self.assertIn(["systemctl", "restart", "ifz-lobby"], commands)
            commands.clear()
            provision.install_linux_service(
                "/srv/ifz-lobby",
                "/usr/bin/python3",
                system_root=system_root,
                runner=runner,
                autostart=True,
            )
            self.assertIn(["systemctl", "enable", "ifz-lobby"], commands)
            self.assertIn(["systemctl", "start", "ifz-lobby"], commands)
            self.assertNotIn(["systemctl", "restart", "ifz-lobby"], commands)

    def test_synology_registration_writes_an_rc_d_script_and_starts_it(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            system_root = Path(directory)
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if command[:2] == ["ufw", "status"]:
                    return SimpleNamespace(
                        returncode=0, stdout="Status: active\n", stderr=""
                    )
                return SimpleNamespace(returncode=0)

            backend = provision.install_linux_service(
                "/volume1/ifz lobby",
                "/usr/bin/python3",
                backend="synology",
                system_root=system_root,
                runner=runner,
                autostart=True,
            )
            self.assertEqual(backend, "synology")
            script = system_root / "usr/local/etc/rc.d/S99ifz-lobby.sh"
            body = script.read_text(encoding="utf-8")
            self.assertIn("start)", body)
            self.assertIn("stop)", body)
            self.assertIn("status)", body)
            self.assertIn("/volume1/ifz lobby/main.py", body)
            self.assertIn([str(script), "restart"], commands)

    def test_windows_registration_creates_a_boot_task_and_firewall_rule(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "IFZ Lobby"
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if "show" in command:
                    return SimpleNamespace(returncode=1)
                return SimpleNamespace(returncode=0)

            provision.install_windows_autostart(
                root,
                sys.executable,
                port=31037,
                runner=runner,
            )
            self.assertTrue((root / "run-ifz-lobby.cmd").is_file())
            self.assertTrue(any(command[:2] == ["schtasks", "/Create"] for command in commands))
            self.assertLess(
                commands.index(["schtasks", "/End", "/TN", "IFZ-Lobby"]),
                commands.index(["schtasks", "/Run", "/TN", "IFZ-Lobby"]),
            )
            self.assertIn(["schtasks", "/Run", "/TN", "IFZ-Lobby"], commands)
            self.assertTrue(any(
                command[:4] == ["netsh", "advfirewall", "firewall", "add"]
                and "localport=31037" in command
                for command in commands
            ))

    def test_port_probe_distinguishes_a_free_port_from_a_bound_one(self):
        provision = load_provision()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            self.assertFalse(provision.port_available(port, "127.0.0.1"))
        finally:
            listener.close()
        self.assertTrue(provision.port_available(port, "127.0.0.1"))

    def test_selected_python_must_satisfy_the_server_runtime_contract(self):
        provision = load_provision()
        self.assertTrue(provision.python_supported(sys.executable))
        self.assertFalse(provision.python_supported(
            str(Path("/missing/python"))
            if Path("/missing/python").anchor == "/"
            else r"C:\missing-python.exe"
        ))

    def test_live_run_resumes_an_installed_node_without_network_or_service_changes(self):
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "lobby"
            (root / "config").mkdir(parents=True)
            (root / ".deploy").mkdir()
            shutil.copyfile(ROOT / "config" / "nodes.json", root / "config" / "nodes.json")
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "c" * 40}), encoding="utf-8"
            )
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            (root / "main.py").write_text("# fixture\n", encoding="utf-8")
            release_root = root / ".deploy" / "releases" / ("c" * 40)
            release_root.mkdir(parents=True)
            (release_root / "main.py").write_text("# release\n", encoding="utf-8")
            (release_root / "release.json").write_text("{}\n", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable, "-B", str(PROVISION),
                    "--json", "--platform", "linux", "--root", str(root),
                    "--node", "noble", "--python", sys.executable,
                    "--no-autostart",
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertTrue(data["installed"])
            self.assertEqual(data["service"], "disabled")
            self.assertEqual(data["port"], 30811)

    def test_linux_firewall_opens_the_selected_tcp_port_when_ufw_is_installed(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            system_root = Path(directory)
            ufw = system_root / "usr/sbin/ufw"
            ufw.parent.mkdir(parents=True)
            ufw.write_text("#!/bin/sh\n", encoding="utf-8")
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if command[:2] == ["ufw", "status"]:
                    return SimpleNamespace(
                        returncode=0, stdout="Status: active\n", stderr=""
                    )
                return SimpleNamespace(returncode=0)

            applied = provision.configure_linux_firewall(
                31531, system_root=system_root, runner=runner
            )
            self.assertEqual(applied, ["ufw"])
            self.assertEqual(commands, [
                ["ufw", "status"], ["ufw", "allow", "31531/tcp"]
            ])

    def test_firewall_probe_uses_the_active_daemon_instead_of_an_installed_but_disabled_ufw(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            system_root = Path(directory)
            for relative in ("usr/sbin/ufw", "usr/bin/firewall-cmd"):
                path = system_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\n", encoding="utf-8")
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if command[:2] == ["ufw", "status"]:
                    return SimpleNamespace(
                        returncode=0, stdout="Status: inactive\n", stderr=""
                    )
                if command == ["firewall-cmd", "--state"]:
                    return SimpleNamespace(returncode=0, stdout="running\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            applied = provision.configure_linux_firewall(
                31531, system_root=system_root, runner=runner
            )
            self.assertEqual(applied, ["firewalld"])
            self.assertIn(
                ["firewall-cmd", "--permanent", "--add-port=31531/tcp"], commands
            )
            self.assertNotIn(["ufw", "allow", "31531/tcp"], commands)

    def test_firewall_configures_every_active_supported_daemon(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            system_root = Path(directory)
            for relative in ("usr/sbin/ufw", "usr/bin/firewall-cmd"):
                path = system_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\n", encoding="utf-8")
            commands = []

            def runner(command, **kwargs):
                commands.append(command)
                if command[:2] == ["ufw", "status"]:
                    return SimpleNamespace(returncode=0, stdout="Status: active\n", stderr="")
                if command == ["firewall-cmd", "--state"]:
                    return SimpleNamespace(returncode=0, stdout="running\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            applied = provision.configure_linux_firewall(
                31531, system_root=system_root, runner=runner
            )
            self.assertEqual(applied, ["ufw", "firewalld"])
            self.assertIn(["ufw", "allow", "31531/tcp"], commands)
            self.assertIn(
                ["firewall-cmd", "--permanent", "--add-port=31531/tcp"],
                commands,
            )

    def test_installed_state_without_the_current_release_is_rejected(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory)
            (root / ".deploy").mkdir()
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "d" * 40}), encoding="utf-8"
            )
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                provision.resolve_deployment(root, "noble")

    def test_installed_release_without_its_manifest_is_rejected(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory)
            revision = "d" * 40
            release_dir = root / ".deploy" / "releases" / revision
            release_dir.mkdir(parents=True)
            (release_dir / "main.py").write_text("# current release\n", encoding="utf-8")
            (root / "main.py").write_text("# stable entry\n", encoding="utf-8")
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": revision}), encoding="utf-8"
            )
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                provision.resolve_deployment(root, "noble")

    def test_release_installer_output_is_captured_and_failures_keep_the_detail(self):
        provision = load_provision()
        with mock.patch.object(
            provision.subprocess,
            "run",
            return_value=SimpleNamespace(
                returncode=0, stdout='{"installed": true}\n', stderr=""
            ),
        ) as run:
            provision.install_release(
                Path(tempfile.gettempdir()) / "ifz-install-test",
                "noble",
                sys.executable,
            )
        self.assertTrue(run.call_args.kwargs["capture_output"])

        with mock.patch.object(
            provision.subprocess,
            "run",
            return_value=SimpleNamespace(
                returncode=1, stdout="", stderr="signature mismatch\n"
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "signature mismatch"):
                provision.install_release(
                    Path(tempfile.gettempdir()) / "ifz-install-test",
                    "noble",
                    sys.executable,
                )

    def test_port_conflict_is_checked_before_first_install_mutates_the_root(self):
        provision = load_provision()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("0.0.0.0", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
                root = Path(directory) / "lobby"
                (root / "config").mkdir(parents=True)
                config = json.loads((ROOT / "config" / "nodes.json").read_text(encoding="utf-8"))
                config["nodes"]["noble"]["port"] = port
                (root / "config" / "nodes.json").write_text(
                    json.dumps(config), encoding="utf-8"
                )
                installed = []
                stderr = io.StringIO()
                with mock.patch.object(provision, "is_windows_admin", return_value=True), \
                        mock.patch.object(
                            provision, "install_release",
                            side_effect=lambda *args, **kwargs: installed.append(args),
                        ), \
                        mock.patch.object(
                            provision, "install_windows_autostart",
                            side_effect=AssertionError("service registration must not run"),
                        ), \
                        contextlib.redirect_stderr(stderr):
                    status = provision.main([
                        "--platform", "windows", "--root", str(root),
                        "--node", "noble", "--python", sys.executable,
                    ])
                self.assertEqual(status, 1)
                self.assertEqual(installed, [])
                self.assertFalse((root / ".deploy" / "state.json").exists())
                self.assertIn("already in use", stderr.getvalue())
        finally:
            listener.close()

    def test_health_wait_requires_matching_revision_and_ok_response(self):
        provision = load_provision()
        revision = "e" * 40

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"ok": True, "revision": revision}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://127.0.0.1:9",
                    "http_proxy": "http://127.0.0.1:9",
                    "NO_PROXY": "",
                    "no_proxy": "",
                },
            ):
                result = provision.wait_for_health(
                    server.server_address[1], revision, timeout=2
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["revision"], revision)
            with self.assertRaises(TimeoutError):
                provision.wait_for_health(
                    server.server_address[1], "f" * 40, timeout=0.2
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_main_does_not_report_success_when_the_registered_service_is_unhealthy(self):
        provision = load_provision()
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "lobby"
            (root / "config").mkdir(parents=True)
            (root / ".deploy").mkdir()
            shutil.copyfile(ROOT / "config" / "nodes.json", root / "config" / "nodes.json")
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "f" * 40}), encoding="utf-8"
            )
            release_root = root / ".deploy" / "releases" / ("f" * 40)
            release_root.mkdir(parents=True)
            (release_root / "main.py").write_text("# release\n", encoding="utf-8")
            (release_root / "release.json").write_text("{}\n", encoding="utf-8")
            (root / "main.py").write_text("# projected\n", encoding="utf-8")
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            stderr = io.StringIO()
            with mock.patch.object(provision, "is_windows_admin", return_value=True), \
                    mock.patch.object(provision, "install_windows_autostart", return_value="task-scheduler"), \
                    mock.patch.object(provision, "wait_for_health", side_effect=TimeoutError("not healthy")), \
                    contextlib.redirect_stderr(stderr):
                status = provision.main([
                    "--platform", "windows", "--root", str(root),
                    "--node", "noble", "--python", sys.executable,
                ])
            self.assertEqual(status, 1)
            self.assertIn("health", stderr.getvalue().lower())

    def test_windows_powershell_wrapper_detects_the_supplied_python_for_dry_run(self):
        if sys.platform != "win32":
            self.skipTest("the Windows wrapper is exercised on Windows")
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "not-created"
            result = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(ROOT / "deploy" / "bootstrap.ps1"),
                    "-Node", "noble",
                    "-Root", str(root),
                    "-PythonPath", sys.executable,
                    "-NoAutostart", "-DryRun", "-Json",
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            data = json.loads(result.stdout)
            self.assertEqual(data["node"], "noble")
            self.assertEqual(data["port"], 30811)
            self.assertFalse(data["installed"])
            self.assertFalse(root.exists())

    def test_standalone_wrappers_download_complete_helpers_from_a_pinned_commit(self):
        commit = "b" * 40
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for relative in (
                "deploy/provision.py",
                "deploy/release.py",
                "deploy/install_release.py",
                "config/nodes.json",
            ):
                bundle.writestr(
                    "ifz-lobby-%s/%s" % (commit, relative),
                    (ROOT / relative).read_bytes(),
                )
        archive_body = archive.getvalue()
        requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                if self.path == "/repos/ruoxinzhi/ifz-lobby/git/ref/heads/main":
                    body = json.dumps({"object": {"sha": commit}}).encode("utf-8")
                elif self.path == "/ruoxinzhi/ifz-lobby/zip/" + commit:
                    body = archive_body
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % server.server_address[1]
        try:
            shell = shutil.which("sh")
            if not shell and sys.platform == "win32":
                candidate = Path(r"C:\Program Files\Git\bin\sh.exe")
                if candidate.is_file():
                    shell = str(candidate)
            if shell:
                with tempfile.TemporaryDirectory(prefix="ifz-bootstrap-") as directory:
                    wrapper = Path(directory) / "deploy" / "bootstrap.sh"
                    wrapper.parent.mkdir(parents=True)
                    body = (ROOT / "deploy" / "bootstrap.sh").read_text(encoding="utf-8")
                    body = body.replace("https://api.github.com", base)
                    body = body.replace("https://codeload.github.com", base)
                    wrapper.write_text(body, encoding="utf-8", newline="\n")
                    root = Path(directory) / "root"
                    environment = dict(os.environ)
                    if sys.platform == "win32":
                        raw = Path(sys.executable).as_posix()
                        python_path = "/" + raw[0].lower() + raw[2:]
                    else:
                        python_path = sys.executable
                    environment["IFZ_PYTHON"] = python_path
                    result = subprocess.run(
                        [
                            shell, str(wrapper), "noble", str(root),
                            "--dry-run", "--json", "--platform", "linux",
                            "--no-autostart",
                        ],
                        cwd=directory,
                        env=environment,
                        text=True,
                        capture_output=True,
                        timeout=45,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    self.assertEqual(json.loads(result.stdout)["node"], "noble")
                    self.assertFalse(root.exists())

            if sys.platform == "win32" and shutil.which("powershell.exe"):
                with tempfile.TemporaryDirectory(prefix="ifz-bootstrap-") as directory:
                    wrapper = Path(directory) / "deploy" / "bootstrap.ps1"
                    wrapper.parent.mkdir(parents=True)
                    body = (ROOT / "deploy" / "bootstrap.ps1").read_text(encoding="utf-8")
                    body = body.replace("https://api.github.com", base)
                    body = body.replace("https://codeload.github.com", base)
                    wrapper.write_text(body, encoding="utf-8")
                    root = Path(directory) / "root"
                    result = subprocess.run(
                        [
                            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(wrapper),
                            "-Node", "noble", "-Root", str(root),
                            "-PythonPath", sys.executable,
                            "-NoAutostart", "-DryRun", "-Json",
                        ],
                        cwd=directory,
                        text=True,
                        capture_output=True,
                        timeout=45,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    self.assertEqual(json.loads(result.stdout)["node"], "noble")
                    self.assertFalse(root.exists())
            elif sys.platform == "win32":
                self.skipTest("powershell.exe is unavailable")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertIn(
            "/ruoxinzhi/ifz-lobby/zip/" + commit,
            requested,
        )
        self.assertFalse(any("/zip/main" in path for path in requested))

    def test_posix_wrapper_is_valid_shell_and_forwards_dry_run_parameters(self):
        shell = shutil.which("sh")
        if not shell and sys.platform == "win32":
            candidate = Path(r"C:\Program Files\Git\bin\sh.exe")
            if candidate.is_file():
                shell = str(candidate)
        if not shell:
            self.skipTest("sh is unavailable")
        syntax = subprocess.run(
            [shell, "-n", str(ROOT / "deploy" / "bootstrap.sh")],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "not-created"
            environment = dict(os.environ)
            if sys.platform == "win32":
                python_path = "/" + Path(sys.executable).as_posix()[0].lower() + Path(sys.executable).as_posix()[2:]
            else:
                python_path = sys.executable
            environment["IFZ_PYTHON"] = python_path
            result = subprocess.run(
                [
                    shell, str(ROOT / "deploy" / "bootstrap.sh"),
                    "noble", str(root), "--dry-run", "--json",
                    "--platform", "linux", "--no-autostart",
                ],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            data = json.loads(result.stdout)
            self.assertEqual(data["node"], "noble")
            self.assertEqual(data["port"], 30811)
            self.assertFalse(root.exists())

    def test_posix_installer_prefers_a_versioned_package_and_reuses_portable_python(self):
        shell = shutil.which("sh")
        if not shell and sys.platform == "win32":
            candidate = Path(r"C:\Program Files\Git\bin\sh.exe")
            if candidate.is_file():
                shell = str(candidate)
        if not shell:
            self.skipTest("sh is unavailable")

        def posix_path(value):
            raw = Path(value).resolve().as_posix()
            if sys.platform == "win32":
                return "/" + raw[0].lower() + raw[2:]
            return raw

        real_python = posix_path(sys.executable)
        script = (ROOT / "deploy" / "bootstrap.sh").read_text(encoding="utf-8")
        prefix, separator, _ = script.partition('\nif ! task_python="$(find_python)"; then')
        self.assertEqual(separator, '\nif ! task_python="$(find_python)"; then')

        def write_executable(path, body):
            path.write_text(body.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
            os.chmod(path, 0o755)
            if sys.platform == "win32":
                chmod = shutil.which("chmod")
                if not chmod:
                    for parent in Path(shell).resolve().parents:
                        candidate = parent / "usr" / "bin" / "chmod.exe"
                        if candidate.is_file():
                            chmod = str(candidate)
                            break
                if chmod:
                    subprocess.run(
                        [chmod, "755", posix_path(path)],
                        check=True,
                        timeout=15,
                    )

        def run_installer(preinstall_portable):
            with tempfile.TemporaryDirectory(prefix="ifz-python-install-") as directory:
                base = Path(directory)
                fake_bin = base / "bin"
                fake_bin.mkdir()
                root = base / "root"
                root.mkdir()
                log = base / "apt.log"

                if sys.platform == "win32":
                    standard_bin = "/usr/bin"
                else:
                    standard_bin_path = base / "standard-bin"
                    standard_bin_path.mkdir()
                    for name in ("dirname", "env", "rm", "grep", "mktemp", "chmod"):
                        target = shutil.which(name)
                        self.assertIsNotNone(target, name)
                        write_executable(
                            standard_bin_path / name,
                            "#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(target),
                        )
                    standard_bin = posix_path(standard_bin_path)

                write_executable(fake_bin / "id", "#!/bin/sh\necho 0\n")
                write_executable(fake_bin / "uname", "#!/bin/sh\necho x86_64\n")
                write_executable(
                    fake_bin / "ldd",
                    "#!/bin/sh\necho 'ldd (GNU libc) 2.36'\n",
                )
                write_executable(
                    fake_bin / "apt-get",
                    "#!/bin/sh\n"
                    "printf '%s\\n' \"$*\" >> \"$FAKE_LOG\"\n"
                    "if [ \"${FAKE_APT_INSTALL_PYTHON:-0}\" = 1 ]; then\n"
                    "  case \" $* \" in\n"
                    "    *\" python3.12 \"*)\n"
                    "      printf '%s\\n' '#!/bin/sh' 'exec \"$FAKE_REAL_PYTHON\" \"$@\"' "
                    "> \"$FAKE_BIN_DIR/python3.12\"\n"
                    "      chmod +x \"$FAKE_BIN_DIR/python3.12\"\n"
                    "      ;;\n"
                    "  esac\n"
                    "fi\n"
                    "exit 0\n",
                )

                if preinstall_portable:
                    portable = (
                        root / ".deploy" / "python"
                        / "3.12.16-20261215-x86_64-gnu" / "bin" / "python3"
                    )
                    portable.parent.mkdir(parents=True)
                    write_executable(
                        portable,
                        "#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(real_python),
                    )

                harness = base / "installer.sh"
                harness.write_text(
                    'PATH="$IFZ_TEST_PATH"; export PATH\n'
                    + prefix + "\ninstall_python\n",
                    encoding="utf-8",
                    newline="\n",
                )
                environment = dict(os.environ)
                test_path = posix_path(fake_bin) + ":" + standard_bin
                environment["PATH"] = test_path
                environment["IFZ_TEST_PATH"] = test_path
                environment["IFZ_PYTHON"] = "/nonexistent/python"
                environment.pop("IFZ_PORTABLE_PYTHON", None)
                environment["FAKE_BIN_DIR"] = posix_path(fake_bin)
                environment["FAKE_LOG"] = posix_path(log)
                environment["FAKE_REAL_PYTHON"] = real_python
                environment["FAKE_APT_INSTALL_PYTHON"] = "0" if preinstall_portable else "1"
                result = subprocess.run(
                    [shell, str(harness), "noble", posix_path(root)],
                    cwd=base,
                    env=environment,
                    text=True,
                    capture_output=True,
                    timeout=30,
                )
                return result, log.read_text(encoding="utf-8") if log.exists() else ""

        package_result, package_log = run_installer(preinstall_portable=False)
        self.assertEqual(
            package_result.returncode, 0,
            package_result.stderr + package_result.stdout,
        )
        self.assertIn("python3.12", package_log)
        self.assertTrue(
            package_result.stdout.strip().endswith("python3.12"),
            package_result.stdout + package_result.stderr,
        )

        portable_result, portable_log = run_installer(preinstall_portable=True)
        self.assertEqual(
            portable_result.returncode, 0,
            portable_result.stderr + portable_result.stdout,
        )
        self.assertIn("python3", portable_log)
        self.assertTrue(
            portable_result.stdout.strip().endswith(
                ".deploy/python/3.12.16-20261215-x86_64-gnu/bin/python3"
            ),
            portable_result.stdout + portable_result.stderr,
        )

    def test_posix_wrapper_can_use_a_portable_python_when_the_native_package_is_too_old(self):
        shell = shutil.which("sh")
        if not shell and sys.platform == "win32":
            candidate = Path(r"C:\Program Files\Git\bin\sh.exe")
            if candidate.is_file():
                shell = str(candidate)
        if not shell:
            self.skipTest("sh is unavailable")
        with tempfile.TemporaryDirectory(prefix="ifz-provision-") as directory:
            root = Path(directory) / "lobby"
            (root / "config").mkdir(parents=True)
            (root / ".deploy").mkdir()
            shutil.copyfile(ROOT / "config" / "nodes.json", root / "config" / "nodes.json")
            (root / ".deploy" / "state.json").write_text(
                json.dumps({"schema": 1, "current": "1" * 40}), encoding="utf-8"
            )
            release_root = root / ".deploy" / "releases" / ("1" * 40)
            release_root.mkdir(parents=True)
            (release_root / "main.py").write_text("# release\n", encoding="utf-8")
            (release_root / "release.json").write_text("{}\n", encoding="utf-8")
            (root / "main.py").write_text("# projected\n", encoding="utf-8")
            (root / ".node.json").write_text('{"node":"noble"}', encoding="utf-8")
            if sys.platform == "win32":
                raw = Path(sys.executable).as_posix()
                python_path = "/" + raw[0].lower() + raw[2:]
                false_python = "/c/Program Files/Git/usr/bin/false.exe"
            else:
                python_path = sys.executable
                false_python = shutil.which("false") or "/bin/false"
            environment = dict(os.environ)
            environment["IFZ_PYTHON"] = false_python
            environment["IFZ_PORTABLE_PYTHON"] = python_path
            if sys.platform == "win32":
                environment["PATH"] = "/usr/bin:/ucrt64/bin:/c/Windows/system32"
            result = subprocess.run(
                [
                    shell, str(ROOT / "deploy" / "bootstrap.sh"),
                    "noble", str(root), "--json", "--platform", "linux",
                    "--no-autostart",
                ],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            data = json.loads(result.stdout)
            self.assertEqual(data["node"], "noble")
            self.assertTrue(data["installed"])


if __name__ == "__main__":
    unittest.main()
