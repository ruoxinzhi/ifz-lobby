"""Python-only panel entry: install the published node once, then supervise it."""
import importlib.util
import json
import os
from pathlib import Path
import runpy
import sys
import urllib.error
import urllib.request

REPOSITORY = "ruoxinzhi/ifz-lobby"
RELEASE_ENGINE_URL = "https://raw.githubusercontent.com/%s/deploy/deploy/release.py" % REPOSITORY
PANEL_NODE = "noble02"
MAX_ENGINE_BYTES = 512 * 1024


def download(url, limit=MAX_ENGINE_BYTES):
    request = urllib.request.Request(url, headers={"User-Agent": "IFZ-Panel-Start/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("download exceeds its size limit")
    return body


def load_release(root):
    root = Path(root).resolve()
    path = root / "deploy" / "release.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        body = download(RELEASE_ENGINE_URL)
    except (OSError, urllib.error.URLError):
        if not path.is_file():
            raise
        body = path.read_bytes()
    compile(body, str(path), "exec")
    if not path.is_file() or path.read_bytes() != body:
        temporary = path.with_name(path.name + ".download")
        temporary.write_bytes(body)
        os.replace(temporary, path)

    spec = importlib.util.spec_from_file_location("ifz_lobby_release", path)
    if spec is None or spec.loader is None:
        raise ImportError("could not load the deployment release engine")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if module.REPOSITORY != REPOSITORY or module.CHANNEL != "deploy":
        raise ValueError("deployment release engine does not match this service")
    return module


def ensure_installed(root):
    root = Path(root).resolve()
    state_path = root / ".deploy" / "state.json"
    if state_path.is_file():
        try:
            node = json.loads((root / ".node.json").read_text(encoding="utf-8")).get("node")
        except (OSError, ValueError, AttributeError) as exc:
            raise ValueError("existing deployment has no valid node identity") from exc
        if node != PANEL_NODE:
            raise ValueError("refusing to start a different node installation")
        return None

    release = load_release(root)
    published_commit = release.published_commit()
    archive = release.download("https://codeload.github.com/%s/zip/%s" %
                               (REPOSITORY, published_commit))
    manifest = release.stage_archive(root, archive)
    release.initialize(root, PANEL_NODE, manifest["revision"])
    return manifest


def main():
    root = Path(os.environ.get("IFZ_INSTALL_ROOT") or Path(__file__).resolve().parents[1]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    installed = ensure_installed(root)
    if installed:
        print("[panel-start] installed noble02 revision=%s" % installed["revision"][:12], flush=True)
    runpy.run_path(str(root / "deploy" / "bootstrap.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
