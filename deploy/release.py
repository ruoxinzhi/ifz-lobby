"""Validated, immutable application bundles. Live data is never part of a bundle."""
import hashlib
import ipaddress
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import zipfile

LEGACY_FILES = (
    "main.py", "lobby_server.py", "servers.json", "requirements.txt", "config/nodes.json",
    "deploy/bootstrap.py", "deploy/runner.py", "deploy/release.py", "deploy/supervisor.py",
    "deploy/start.sh", "deploy/bootstrap.sh", "deploy/install.sh", "deploy/update.sh",
    "deploy/ifz-lobby.service", "deploy/install_release.py", "deploy/build_release.py",
    "deploy/profile-hook.sh", "tools/admin.html",
)
PANEL_FILES = ("panel_start.py", "deploy/panel_start.py")
FILES = LEGACY_FILES + PANEL_FILES
SUPPORTED_FILE_SETS = (frozenset(LEGACY_FILES), frozenset(LEGACY_FILES + PANEL_FILES))
REVISION = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY = "ruoxinzhi/ifz-lobby"
CHANNEL = "deploy"
MAX_ARCHIVE = 4 * 1024 * 1024
MAX_CONTENT = 2 * 1024 * 1024
NODE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def digest(body):
    return hashlib.sha256(body).hexdigest()


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def release_dir(root, revision):
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("invalid release revision")
    return Path(root) / ".deploy" / "releases" / revision


def node_profiles(config):
    nodes = config.get("nodes")
    common = config.get("common")
    if not isinstance(nodes, dict) or not nodes or not isinstance(common, dict):
        raise ValueError("invalid node profiles")
    mapping = common.get("node_profiles")
    if mapping is None:
        mapping = {name: name for name in nodes}
    if not isinstance(mapping, dict) or len(mapping) != len(nodes):
        raise ValueError("invalid node identity map")
    claimed = set()
    for identity, profile in mapping.items():
        if (not isinstance(identity, str) or not NODE_ID.fullmatch(identity)
                or not isinstance(profile, str) or profile not in nodes or profile in claimed):
            raise ValueError("invalid node identity map")
        claimed.add(profile)
    if claimed != set(nodes):
        raise ValueError("node identity map does not cover every profile")
    return mapping


def node_profile(config, identity):
    identity = canonical_node_identity(config, identity)
    mapping = node_profiles(config)
    profile = mapping.get(identity)
    if profile is None:
        raise ValueError("unknown node identity")
    return config["nodes"][profile]


def node_aliases(config):
    mapping = node_profiles(config)
    common = config["common"]
    aliases = common.get("node_aliases")
    if aliases is None:
        aliases = {"sgp01": "altara01"} if "altara01" in mapping and "sgp01" not in mapping else {}
    if not isinstance(aliases, dict):
        raise ValueError("invalid node identity aliases")
    identities = set(mapping)
    for alias, target in aliases.items():
        if (not isinstance(alias, str) or not NODE_ID.fullmatch(alias)
                or alias in identities
                or not isinstance(target, str) or target not in identities):
            raise ValueError("invalid node identity aliases")
    return aliases


def canonical_node_identity(config, identity):
    mapping = node_profiles(config)
    aliases = node_aliases(config)
    if not isinstance(identity, str):
        raise ValueError("unknown node identity")
    if identity in mapping:
        return identity
    target = aliases.get(identity)
    if target is None:
        raise ValueError("unknown node identity")
    return target


def panel_node_identity(config):
    identity = config.get("common", {}).get("panel_node")
    if not isinstance(identity, str) or identity not in node_profiles(config):
        raise ValueError("deployment config has no valid panel node identity")
    return identity


def _endpoint_port(value):
    if not isinstance(value, str) or not value or len(value) > 200:
        raise ValueError("invalid discovery endpoint")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid discovery endpoint") from exc
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or port is None or not 1 <= port <= 65535):
        raise ValueError("invalid discovery endpoint")
    host = parsed.hostname.rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if any(not label or len(label) > 63 or label[0] == "-" or label[-1] == "-"
               or not re.fullmatch(r"[a-zA-Z0-9-]+", label) for label in labels):
            raise ValueError("invalid discovery endpoint")
    return port


def validate_configuration(contents):
    config = json.loads(contents["config/nodes.json"])
    if (config.get("schema") != 1 or config.get("repository") != REPOSITORY
            or config.get("channel") != CHANNEL):
        raise ValueError("unsupported deployment source")
    common = config["common"]
    nodes = config["nodes"]
    if not isinstance(nodes, dict) or not nodes:
        raise ValueError("invalid node profiles")
    bounds = {"check_seconds": (30, 3600), "startup_seconds": (10, 120),
              "health_seconds": (3, 120), "max_rss_mb": (64, 4096),
              "relay_seats": (7, 7), "max_rooms": (1, 1000),
              "max_rooms_per_ip": (1, 120), "nofile": (1024, 1048576)}
    for name, (low, high) in bounds.items():
        value = common.get(name)
        if type(value) is not int or not low <= value <= high:
            raise ValueError("invalid deployment setting: " + name)
    identities = node_profiles(config)
    node_aliases(config)
    reverse = {profile: identity for identity, profile in identities.items()}
    for name, node in nodes.items():
        if not isinstance(name, str) or not NODE_ID.fullmatch(name) or not isinstance(node, dict):
            raise ValueError("invalid node profile")
        enabled = node.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("invalid node profile")
        port = node.get("port")
        ssh_port = node.get("ssh_port")
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("invalid or conflicting service port")
        if ssh_port is not None and (type(ssh_port) is not int or not 1 <= ssh_port <= 65535
                                     or port == ssh_port):
            raise ValueError("invalid or conflicting SSH port")

    server_data = json.loads(contents["servers.json"])
    servers = server_data.get("servers") if isinstance(server_data, dict) else None
    active = [name for name, node in nodes.items() if node.get("enabled", True)]
    if (not isinstance(servers, list) or len(servers) != len(active)
            or any(not isinstance(server, str) for server in servers)
            or len(set(servers)) != len(servers)):
        raise ValueError("discovery endpoints do not match the node profiles")
    ordered_identities = [reverse[name] for name in active]
    node_urls = common.get("node_urls")
    if node_urls is None:
        # Older packages only stored ports in nodes.json; retain their ordered
        # endpoint list while validating that every endpoint still matches a node.
        for name, server in zip(active, servers):
            if _endpoint_port(server) != nodes[name]["port"]:
                raise ValueError("discovery endpoint port does not match its node profile")
    else:
        if not isinstance(node_urls, dict) or set(node_urls) != set(identities):
            raise ValueError("discovery URL map does not match the node identities")
        expected_servers = [node_urls[identity] for identity in ordered_identities]
        if servers != expected_servers:
            raise ValueError("discovery endpoints do not match the node URL map")
        for identity, server in node_urls.items():
            if _endpoint_port(server) != node_profile(config, identity)["port"]:
                raise ValueError("discovery endpoint port does not match its node profile")
    panel_node = common.get("panel_node")
    if panel_node is not None:
        panel_node_identity(config)
    return config


def package_files(manifest):
    files = manifest.get("files")
    if not isinstance(files, dict) or frozenset(files) not in SUPPORTED_FILE_SETS:
        raise ValueError("release file allowlist mismatch")
    return files


def validate_package(manifest, contents):
    if (manifest.get("schema") != 1 or manifest.get("repository") != REPOSITORY
            or not REVISION.fullmatch(str(manifest.get("revision", "")))
            or type(manifest.get("sequence")) is not int or manifest["sequence"] < 1):
        raise ValueError("invalid release identity")
    files = package_files(manifest)
    if set(contents) != set(files):
        raise ValueError("release file allowlist mismatch")
    total = 0
    for name in files:
        body = contents[name]
        entry = manifest["files"][name]
        total += len(body)
        if (len(body) != entry.get("bytes") or digest(body) != entry.get("sha256")
                or len(body) > MAX_CONTENT or total > MAX_CONTENT):
            raise ValueError("release content mismatch: " + name)
        if name.endswith(".py"):
            try:
                compile(body, name, "exec")
            except (SyntaxError, ValueError) as exc:
                raise ValueError("invalid Python in " + name) from exc
        if name.endswith(".json"):
            json.loads(body)
    validate_configuration(contents)
    return manifest


def build_package(source, revision, sequence):
    source = Path(source)
    contents = {name: (source / name).read_bytes().replace(b"\r\n", b"\n") for name in FILES}
    manifest = {"schema": 1, "repository": REPOSITORY, "revision": revision,
                "sequence": sequence,
                "files": {name: {"bytes": len(body), "sha256": digest(body)}
                          for name, body in contents.items()}}
    validate_package(manifest, contents)
    return manifest, contents


def stage_archive(root, archive):
    if len(archive) > MAX_ARCHIVE:
        raise ValueError("release archive is too large")
    contents = {}
    manifest = None
    prefix = None
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            for entry in package.infolist():
                path = PurePosixPath(entry.filename)
                if path.is_absolute() or ".." in path.parts or "\\" in entry.filename:
                    raise ValueError("unsafe release archive path")
                if entry.is_dir():
                    continue
                if len(path.parts) < 2:
                    raise ValueError("release archive has no root folder")
                if prefix is None:
                    prefix = path.parts[0]
                if prefix != path.parts[0]:
                    raise ValueError("release archive has multiple roots")
                name = "/".join(path.parts[1:])
                if name not in LEGACY_FILES + PANEL_FILES and name != "release.json":
                    raise ValueError("unexpected release file: " + name)
                total += entry.file_size
                if entry.file_size > MAX_CONTENT or total > MAX_CONTENT:
                    raise ValueError("release expands beyond its size limit")
                if name in contents or name == "release.json" and manifest is not None:
                    raise ValueError("duplicate release archive entry")
                body = package.read(entry)
                if name == "release.json":
                    manifest = json.loads(body)
                else:
                    contents[name] = body
    except (zipfile.BadZipFile, KeyError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid release archive") from exc
    if not isinstance(manifest, dict):
        raise ValueError("missing release manifest")
    validate_package(manifest, contents)
    destination = release_dir(root, manifest["revision"])
    if destination.exists():
        existing = json.loads((destination / "release.json").read_text(encoding="utf-8"))
        if existing != manifest:
            raise ValueError("immutable revision was republished with different contents")
        for name, body in contents.items():
            if (destination / name).read_bytes() != body:
                raise ValueError("installed release has been modified")
        return manifest
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=destination.parent))
    try:
        for name, body in contents.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            if name.endswith(".sh"):
                path.chmod(0o755)
        atomic_json(staging / "release.json", manifest)
        os.replace(staging, destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return manifest


def manifest_at(root, revision):
    return json.loads((release_dir(root, revision) / "release.json").read_text(encoding="utf-8"))


def load_state(root):
    return json.loads((Path(root) / ".deploy" / "state.json").read_text(encoding="utf-8"))


def save_state(root, state):
    atomic_json(Path(root) / ".deploy" / "state.json", state)


def project(root, revision):
    """Project public files for panel startup; runtime always uses immutable files."""
    root = Path(root)
    source = release_dir(root, revision)
    for name in package_files(manifest_at(root, revision)):
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".release-tmp")
        shutil.copyfile(source / name, temporary)
        if name.endswith(".sh"):
            temporary.chmod(0o755)
        os.replace(temporary, destination)


def initialize(root, node, revision):
    root = Path(root)
    config = json.loads((release_dir(root, revision) / "config/nodes.json").read_text())
    node_profile(config, node)
    if (root / ".deploy/state.json").exists():
        raise ValueError("deployment is already initialized")
    project(root, revision)
    atomic_json(root / ".node.json", {"node": node})
    save_state(root, {"schema": 1, "current": revision, "previous": None,
                      "pending": None, "rejected": {}})


def is_candidate(root, manifest):
    state = load_state(root)
    if manifest["revision"] in state.get("rejected", {}) or manifest["revision"] == state["current"]:
        return False
    return manifest["sequence"] > manifest_at(root, state["current"])["sequence"]


def request_switch(root, revision):
    state = load_state(root)
    if not is_candidate(root, manifest_at(root, revision)):
        raise ValueError("candidate is old, current or previously rejected")
    state["pending"] = revision
    save_state(root, state)


def accept(root, revision):
    state = load_state(root)
    if state["pending"] != revision:
        raise ValueError("candidate is no longer pending")
    project(root, revision)
    state.update(previous=state["current"], current=revision, pending=None)
    save_state(root, state)
    try:
        prune(root)
    except Exception as exc:
        return {"committed": True,
                "warning": "release committed, old release cleanup failed: %s: %s"
                           % (type(exc).__name__, str(exc)[:120])}
    return {"committed": True}


def reject(root, revision, reason):
    state = load_state(root)
    state.setdefault("rejected", {})[revision] = str(reason)[:200]
    state["rejected"] = dict(list(state["rejected"].items())[-12:])
    state["pending"] = None
    project(root, state["current"])
    save_state(root, state)


def prune(root):
    state = load_state(root)
    parent = (Path(root) / ".deploy/releases").resolve()
    protected = {state.get(key) for key in ("current", "previous", "pending")}
    directories = [path for path in parent.iterdir()
                   if REVISION.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
                   and (path / "release.json").is_file()]
    directories.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    protected.update(path.name for path in directories[:3])
    for path in directories:
        if path.name not in protected and path.resolve().parent == parent:
            shutil.rmtree(path)


def download(url, limit=MAX_ARCHIVE):
    request = urllib.request.Request(url, headers={"User-Agent": "IFZ-Release/1", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("download exceeds its limit")
    return body


def published_commit():
    try:
        pointer = json.loads(download("https://api.github.com/repos/%s/git/ref/heads/%s" %
                                      (REPOSITORY, CHANNEL), 65536))
        commit = pointer.get("object", {}).get("sha", "")
    except (OSError, urllib.error.URLError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        # Shared hosting can exhaust anonymous API quotas. Git's HTTPS reference
        # advertisement supplies the same immutable commit without a server token.
        body = download("https://github.com/%s.git/info/refs?service=git-upload-pack" %
                        REPOSITORY, 65536)
        if not body.startswith(b"001e# service=git-upload-pack\n0000"):
            raise ValueError("invalid Git reference advertisement")
        offset = 0
        commit = ""
        while offset < len(body):
            if offset + 4 > len(body):
                raise ValueError("truncated Git reference packet")
            size = int(body[offset:offset + 4], 16)
            if size == 0:
                offset += 4
                continue
            if size < 4 or offset + size > len(body):
                raise ValueError("invalid Git reference packet size")
            line = body[offset + 4:offset + size].split(b"\0", 1)[0].rstrip(b"\n")
            offset += size
            if line[41:] == ("refs/heads/" + CHANNEL).encode("ascii"):
                if commit or line[40:41] != b" ":
                    raise ValueError("ambiguous Git publication reference")
                commit = line[:40].decode("ascii")
    if not REVISION.fullmatch(commit):
        raise ValueError("invalid published Git commit")
    return commit


def fetch_latest(root):
    commit = published_commit()
    manifest = json.loads(download("https://raw.githubusercontent.com/%s/%s/release.json" %
                                   (REPOSITORY, commit), 65536))
    if not is_candidate(root, manifest):
        return None
    archive = download("https://codeload.github.com/%s/zip/%s" % (REPOSITORY, commit))
    staged = stage_archive(root, archive)
    if staged != manifest:
        raise ValueError("release manifest changed while downloading")
    return staged
