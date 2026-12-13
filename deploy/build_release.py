"""Build a public, credential-free deployment tree for the validated deploy branch."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release import atomic_json, build_package


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sequence", required=True, type=int)
    options = parser.parse_args()
    output = Path(options.output)
    if output.exists() and any(output.iterdir()):
        raise ValueError("release output must be empty")
    manifest, contents = build_package(Path(__file__).resolve().parents[1],
                                       options.revision, options.sequence)
    output.mkdir(parents=True, exist_ok=True)
    for name, body in contents.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        if name.endswith(".sh"):
            path.chmod(0o755)
    atomic_json(output / "release.json", manifest)
    print(json.dumps({"revision": options.revision, "files": len(contents),
                      "bytes": sum(len(body) for body in contents.values())}))


if __name__ == "__main__":
    main()
