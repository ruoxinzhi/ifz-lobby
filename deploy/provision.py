"""Cross-platform first-run provisioning for an IFZ lobby node."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


HERE = Path(__file__).resolve().parent
SOURCE_ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import release


def systemd_escape_path(value):
    text = linux_path_text(value)
    return (
        text.replace("\\", "\\\\")
        .replace(" ", "\\x20")
        .replace("%", "%%")
    )


def systemd_exec_path(value):
    return systemd_escape_path(value).replace("$", "$$")


def linux_path_text(value):
    text = str(value)
    return text if text.startswith("/") else str(Path(text).resolve())


def systemd_unit(root, python, user="root", service_name="ifz-lobby"):
    root_text = systemd_escape_path(root)
    python_text = systemd_exec_path(python)
    main_text = systemd_exec_path(linux_path_text(root).rstrip("/") + "/main.py")
    return (
        "[Unit]\n"
        "Description=IFZ Lobby + Relay (%s)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "User=%s\n"
        "WorkingDirectory=%s\n"
        "Environment=IFZ_INSTALL_ROOT=%s\n"
        "ExecStart=%s -u -B %s\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    ) % (service_name, user, root_text, root_text, python_text, main_text)


def windows_launcher(root, python):
    root_text = str(Path(root))
    python_text = str(Path(python))
    return (
        "@echo off\r\n"
        'cd /d "%s"\r\n'
        'set "IFZ_INSTALL_ROOT=%s"\r\n'
        'set "PYTHONUTF8=1"\r\n'
        '"%s" -u -B "%s\\main.py" >>"%s\\service.log" 2>&1\r\n'
    ) % (root_text, root_text, python_text, root_text, root_text)


def windows_task_command(root, python, task_name="IFZ-Lobby"):
    command = str(root).rstrip("\\/") + "\\run-ifz-lobby.cmd"
    return [
        "schtasks",
        "/Create",
        "/TN",
        task_name,
        "/SC",
        "ONSTART",
        "/RU",
        "SYSTEM",
        "/RL",
        "HIGHEST",
        "/TR",
        '"%s"' % command,
        "/F",
    ]


def selected_python(value):
    candidate = str(value)
    located = shutil.which(candidate)
    if located:
        return Path(located).resolve()
    path = Path(candidate)
    if path.is_file():
        return path.resolve()
    return None


def python_supported(value):
    executable = selected_python(value)
    if executable is None:
        return False
    try:
        result = subprocess.run(
            [
                str(executable), "-I", "-c",
                "import sys; print('%d.%d' % sys.version_info[:2])",
            ],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        parts = tuple(int(part) for part in result.stdout.strip().split("."))
        return result.returncode == 0 and parts >= (3, 11)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def port_available(port, host="0.0.0.0"):
    if type(port) is not int or not 1 <= port <= 65535:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def wait_for_health(port, revision=None, timeout=45):
    deadline = time.monotonic() + timeout
    last = "no response"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        try:
            remaining = max(0.1, min(2.0, deadline - time.monotonic()))
            with opener.open(
                "http://127.0.0.1:%d/health" % port, timeout=remaining
            ) as response:
                result = json.load(response)
            if result.get("ok") is True and (
                revision is None or result.get("revision") == revision
            ):
                return result
            last = "unexpected health response"
        except (OSError, ValueError, urllib.error.URLError) as error:
            last = str(error)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                "service health check timed out after %ss: %s" % (timeout, last)
            )
        time.sleep(0.25)


def install_release(root, node, python=None):
    python = selected_python(python or sys.executable)
    if python is None:
        raise ValueError("Python interpreter is unavailable")
    result = subprocess.run(
        [
            str(python), "-u", "-B", str(HERE / "install_release.py"),
            "--root", str(Path(root).resolve()), "--node", node,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if len(detail) > 1000:
            detail = detail[-1000:]
        raise RuntimeError(
            "release installer failed%s"
            % (": " + detail if detail else " with exit code %d" % result.returncode)
        )


def resolve_deployment(root, node, source_root=SOURCE_ROOT):
    root = Path(root).resolve()
    state = root / ".deploy" / "state.json"
    installed = state.is_file()
    config_path = root / "config" / "nodes.json"
    if not config_path.is_file():
        config_path = Path(source_root) / "config" / "nodes.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    requested = release.canonical_node_identity(config, node)
    state_data = None
    if installed:
        identity_path = root / ".node.json"
        if not identity_path.is_file():
            raise ValueError("installed deployment is missing .node.json")
        existing = release.canonical_node_identity(
            config, json.loads(identity_path.read_text(encoding="utf-8")).get("node")
        )
        if existing != requested:
            raise ValueError(
                "deployment is already initialized for a different node: %s" % existing
            )
        state_data = json.loads(state.read_text(encoding="utf-8"))
        current = state_data.get("current")
        try:
            immutable = release.release_dir(root, current) / "main.py"
        except ValueError as error:
            raise ValueError("installed deployment has an invalid release revision") from error
        manifest = immutable.parent / "release.json"
        if (not (root / "main.py").is_file() or not immutable.is_file()
                or not manifest.is_file()):
            raise ValueError("installed deployment is incomplete: current release files are missing")
    profile = release.node_profile(config, requested)
    return {
        "installed": installed,
        "root": str(root),
        "node": requested,
        "port": int(profile["port"]),
        "data": str(root / "rooms.json"),
        "telemetry": str(root / "telemetry"),
        "release": state_data.get("current") if installed else None,
        "startup_seconds": int(config.get("common", {}).get("startup_seconds", 35)),
    }


def run_checked(command, **kwargs):
    return subprocess.run(command, check=True, timeout=120, **kwargs)


def write_if_changed(path, body, mode=None):
    path = Path(path)
    encoded = body.encode("utf-8")
    changed = not path.is_file() or path.read_bytes() != encoded
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
            if mode is not None:
                os.chmod(temporary, mode)
            os.replace(temporary, path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    elif mode is not None:
        os.chmod(path, mode)
    return changed


def install_linux_service(
    root,
    python,
    *,
    backend="auto",
    system_root="/",
    service_user="root",
    service_name="ifz-lobby",
    autostart=True,
    runner=None,
):
    if not autostart:
        return "disabled"
    runner = runner or run_checked
    system_root = Path(system_root)
    if backend == "auto":
        if (system_root / "etc/synoinfo.conf").exists():
            backend = "synology"
        elif (system_root / "run/systemd/system").is_dir():
            backend = "systemd"
        elif (system_root / "sbin/openrc-run").exists():
            backend = "openrc"
        elif (system_root / "etc/init.d").is_dir():
            backend = "sysv"
        else:
            raise ValueError("no supported Linux service manager was detected")
    if backend == "systemd":
        path = system_root / "etc/systemd/system" / (service_name + ".service")
        changed = write_if_changed(
            path,
            systemd_unit(root, python, service_user, service_name),
            mode=0o644,
        )
        if changed:
            runner(["systemctl", "daemon-reload"])
        runner(["systemctl", "enable", service_name])
        runner(["systemctl", "restart" if changed else "start", service_name])
        return backend
    if backend == "synology":
        path = system_root / "usr/local/etc/rc.d" / ("S99%s.sh" % service_name)
        changed = write_if_changed(path, init_service_script(root, python, service_name), mode=0o755)
        runner([str(path), "restart" if changed else "start"])
        return backend
    if backend == "openrc":
        path = system_root / "etc/init.d" / service_name
        changed = write_if_changed(path, openrc_script(root, python, service_name), mode=0o755)
        runner(["rc-update", "add", service_name, "default"])
        runner(["rc-service", service_name, "restart" if changed else "start"])
        return backend
    if backend == "sysv":
        path = system_root / "etc/init.d" / service_name
        changed = write_if_changed(path, init_service_script(root, python, service_name), mode=0o755)
        update_rc = system_root / "usr/sbin/update-rc.d"
        chkconfig = system_root / "sbin/chkconfig"
        if update_rc.exists():
            runner([str(update_rc), service_name, "defaults"])
        elif chkconfig.exists():
            runner([str(chkconfig), "--add", service_name])
        else:
            for level, prefix in ((2, "S99"), (3, "S99"), (4, "S99"),
                                  (5, "S99"), (0, "K01"), (1, "K01"), (6, "K01")):
                link = system_root / ("etc/rc%d.d" % level) / (prefix + service_name)
                link.parent.mkdir(parents=True, exist_ok=True)
                if link.is_symlink() or link.exists():
                    link.unlink()
                link.symlink_to(path)
        runner([str(path), "restart" if changed else "start"])
        return backend
    raise ValueError("unsupported Linux service backend: %s" % backend)


def init_service_script(root, python, service_name="ifz-lobby"):
    root_text = shlex.quote(linux_path_text(root))
    python_text = shlex.quote(linux_path_text(python))
    name_text = shlex.quote(service_name)
    return (
        "#!/bin/sh\n"
        "### BEGIN INIT INFO\n"
        "# Provides:          %(name)s\n"
        "# Required-Start:    $network\n"
        "# Required-Stop:     $network\n"
        "# Default-Start:     2 3 4 5\n"
        "# Default-Stop:      0 1 6\n"
        "### END INIT INFO\n"
        "NAME=%(qname)s\n"
        "ROOT=%(root)s\n"
        "PYTHON=%(python)s\n"
        "MAIN=%(main)s\n"
        'PIDFILE="$ROOT/.deploy/$NAME.pid"\n'
        'LOG="$ROOT/service.log"\n'
        'is_running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }\n'
        "start() {\n"
        "  if is_running; then echo \"$NAME already running\"; return 0; fi\n"
        '  cd "$ROOT" || return 1\n'
        '  nohup "$PYTHON" -u -B "$MAIN" >>"$LOG" 2>&1 </dev/null &\n'
        '  echo $! >"$PIDFILE"\n'
        "}\n"
        "stop() {\n"
        "  if ! is_running; then rm -f \"$PIDFILE\"; return 0; fi\n"
        '  pid="$(cat "$PIDFILE")"; kill "$pid" 2>/dev/null || true\n'
        "  i=0; while kill -0 \"$pid\" 2>/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i+1)); done\n"
        '  if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null || true; fi\n'
        '  rm -f "$PIDFILE"\n'
        "}\n"
        'case "$1" in\n'
        "  start) start ;;\n"
        "  stop) stop ;;\n"
        "  restart) stop; start ;;\n"
        "  status) if is_running; then echo \"$NAME running\"; exit 0; else echo \"$NAME stopped\"; exit 1; fi ;;\n"
        "  *) echo \"Usage: $0 {start|stop|restart|status}\"; exit 2 ;;\n"
        "esac\n"
    ) % {
        "name": service_name,
        "qname": name_text,
        "root": root_text,
        "python": python_text,
        "main": shlex.quote(linux_path_text(root).rstrip("/") + "/main.py"),
    }


def openrc_script(root, python, service_name="ifz-lobby"):
    return (
        "#!/sbin/openrc-run\n"
        "name=%(name)s\n"
        "directory=%(root)s\n"
        "command=%(python)s\n"
        'command_args="-u -B %(main)s"\n'
        "command_background=true\n"
        'pidfile="/run/%(name)s.pid"\n'
    ) % {
        "name": service_name,
        "root": shlex.quote(linux_path_text(root)),
        "python": shlex.quote(linux_path_text(python)),
        "main": shlex.quote(linux_path_text(root).rstrip("/") + "/main.py"),
    }


def install_windows_autostart(
    root,
    python,
    *,
    port,
    task_name="IFZ-Lobby",
    runner=None,
):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid TCP port")
    runner = runner or run_checked
    root = Path(root)
    changed = write_if_changed(root / "run-ifz-lobby.cmd", windows_launcher(root, python))
    runner(windows_task_command(root, python, task_name))
    if changed:
        runner(["schtasks", "/End", "/TN", task_name], check=False)
    runner(["schtasks", "/Run", "/TN", task_name])
    rule = "IFZ Lobby TCP %d" % port
    check = runner(
        ["netsh", "advfirewall", "firewall", "show", "rule", "name=" + rule],
        check=False,
    )
    if getattr(check, "returncode", 1) != 0:
        runner([
            "netsh", "advfirewall", "firewall", "add", "rule",
            "name=" + rule, "dir=in", "action=allow",
            "protocol=TCP", "localport=%d" % port, "profile=any",
        ])
    return "task-scheduler"


def check_disk_space(root, minimum=64 * 1024 * 1024):
    candidate = Path(root).resolve()
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    if shutil.disk_usage(candidate).free < minimum:
        raise ValueError("insufficient free disk space for release staging")


def configure_linux_firewall(port, *, system_root="/", runner=None):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid TCP port")
    system_root = Path(system_root)
    runner = runner or run_checked
    ufw = system_root / "usr/sbin/ufw"
    firewalld = system_root / "usr/bin/firewall-cmd"
    ufw_command = str(ufw) if system_root == Path("/") else "ufw"
    firewalld_command = str(firewalld) if system_root == Path("/") else "firewall-cmd"
    configured = []
    if ufw.exists():
        status = runner(
            [ufw_command, "status"], check=False, capture_output=True, text=True
        )
        if "status: active" in (getattr(status, "stdout", "") or "").lower():
            runner([ufw_command, "allow", "%d/tcp" % port])
            configured.append("ufw")
    if firewalld.exists():
        status = runner(
            [firewalld_command, "--state"], check=False, capture_output=True, text=True
        )
        if getattr(status, "returncode", 1) == 0 and "running" in (
            getattr(status, "stdout", "") or ""
        ).lower():
            runner([firewalld_command, "--permanent", "--add-port=%d/tcp" % port])
            runner([firewalld_command, "--reload"])
            configured.append("firewalld")
    return configured


def is_windows_admin():
    if sys.platform != "win32":
        return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def emit_report(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "node=%(node)s root=%(root)s port=%(port)s installed=%(installed)s "
            "service=%(service)s revision=%(release)s" % report
        )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Detect, install and register an IFZ lobby server."
    )
    parser.add_argument("--node", required=True,
                        help="stable node identity declared in config/nodes.json")
    parser.add_argument("--root", help="installation directory")
    parser.add_argument("--python", default=sys.executable,
                        help="Python 3.11+ interpreter used by the service")
    parser.add_argument("--platform", choices=("auto", "linux", "windows"),
                        default="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-autostart", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    options = parse_args(argv)
    try:
        platform = options.platform
        if platform == "auto":
            platform = "windows" if sys.platform == "win32" else "linux"
        if options.root:
            root = Path(options.root)
        elif platform == "windows":
            root = Path("C:/ProgramData/IFZ-Lobby")
        else:
            root = Path("/opt/ifz-lobby")
        python = selected_python(options.python)
        if python is None or not python_supported(python):
            raise ValueError("Python 3.11 or newer is required: %s" % options.python)
        report = resolve_deployment(root, options.node)
        was_installed = report["installed"]
        autostart = not options.no_autostart
        report.update({
            "platform": platform,
            "python": str(python),
            "autostart": autostart,
            "dry_run": options.dry_run,
            "would_install": not was_installed,
            "service": "disabled" if not autostart else "pending",
        })
        runtime = {
            key: report[key]
            for key in ("platform", "python", "autostart", "dry_run",
                        "would_install", "service")
        }
        if options.dry_run:
            emit_report(report, options.json)
            return 0
        check_disk_space(root)
        if autostart:
            if platform == "windows" and sys.platform == "win32" and not is_windows_admin():
                raise ValueError("run PowerShell as Administrator to install the boot task")
            if platform == "linux" and hasattr(os, "geteuid") and os.geteuid() != 0:
                raise ValueError("run the Linux installer as root (or through sudo)")
            if not was_installed and not port_available(report["port"]):
                raise ValueError("TCP port %d is already in use" % report["port"])
        if not was_installed:
            install_release(root, report["node"], python)
            report = resolve_deployment(root, options.node)
            report.update(runtime)
        if autostart:
            if platform == "windows":
                report["service"] = install_windows_autostart(
                    root, python, port=report["port"]
                )
            else:
                report["service"] = install_linux_service(
                    root, python, backend="auto", autostart=True
                )
                report["firewall"] = configure_linux_firewall(report["port"])
            wait_for_health(
                report["port"],
                report["release"],
                timeout=max(5, report.get("startup_seconds", 35) + 10),
            )
            report["health"] = "ok"
        report["installed"] = True
        emit_report(report, options.json)
        return 0
    except Exception as error:
        print("provision failed: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
