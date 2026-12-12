"""Stable NobleHost entry that refreshes and runs the published panel launcher."""
import os
from pathlib import Path
import runpy
import urllib.request

REPOSITORY = "ruoxinzhi/ifz-lobby"
ENTRY_URL = "https://raw.githubusercontent.com/%s/deploy/deploy/panel_start.py" % REPOSITORY
MAX_BYTES = 128 * 1024


def download():
    request = urllib.request.Request(ENTRY_URL, headers={"User-Agent": "IFZ-Panel-Root/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("panel entry exceeds its size limit")
    return body


def refresh(root):
    target = Path(root).resolve() / "deploy" / "panel_start.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        body = download()
    except OSError:
        if not target.is_file():
            raise
        body = target.read_bytes()

    compile(body, str(target), "exec")
    if target.is_file() and target.read_bytes() == body:
        return False

    temporary = target.with_name(target.name + ".download")
    temporary.write_bytes(body)
    os.replace(temporary, target)
    return True


def main():
    root = Path(os.environ.get("IFZ_INSTALL_ROOT") or Path(__file__).resolve().parent).resolve()
    root.mkdir(parents=True, exist_ok=True)
    changed = refresh(root)
    if changed:
        print("[panel-root] refreshed deploy/panel_start.py", flush=True)
    os.environ.setdefault("IFZ_INSTALL_ROOT", str(root))
    runpy.run_path(str(root / "deploy" / "panel_start.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    main()
