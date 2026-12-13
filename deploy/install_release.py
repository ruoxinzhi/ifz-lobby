"""Install the published release without copying rooms, credentials or telemetry."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/opt/ifz-lobby")
    parser.add_argument("--node", required=True,
                        help="stable node identity declared in config/nodes.json")
    options = parser.parse_args()
    root = Path(options.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / ".deploy/state.json").exists():
        raise ValueError("already installed; the running updater manages subsequent releases")
    commit = release.published_commit()
    manifest = release.stage_archive(root, release.download("https://codeload.github.com/%s/zip/%s" %
                                                           (release.REPOSITORY, commit)))
    release.initialize(root, options.node, manifest["revision"])
    print(json.dumps({"installed": True, "node": options.node, "revision": manifest["revision"]}))


if __name__ == "__main__":
    main()
