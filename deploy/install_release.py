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
    parser.add_argument("--node", required=True, choices=("noble", "de3", "sgp01"))
    options = parser.parse_args()
    root = Path(options.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / ".deploy/state.json").exists():
        raise ValueError("already installed; the running updater manages subsequent releases")
    pointer = json.loads(release.download("https://api.github.com/repos/%s/git/ref/heads/%s" %
                                          (release.REPOSITORY, release.CHANNEL), 65536))
    commit = pointer["object"]["sha"]
    if not release.REVISION.fullmatch(commit):
        raise ValueError("invalid publication commit")
    manifest = release.stage_archive(root, release.download("https://codeload.github.com/%s/zip/%s" %
                                                           (release.REPOSITORY, commit)))
    release.initialize(root, options.node, manifest["revision"])
    print(json.dumps({"installed": True, "node": options.node, "revision": manifest["revision"]}))


if __name__ == "__main__":
    main()
