"""Build isolated deployment roots from the real source for integration tests."""
import io
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import release


def stage(root, revision, sequence, changes=None):
    manifest, contents = release.build_package(ROOT, revision, sequence)
    for name, body in (changes or {}).items():
        contents[name] = body
        manifest["files"][name] = {"bytes": len(body), "sha256": release.digest(body)}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in contents.items():
            archive.writestr("package/" + name, body)
        archive.writestr("package/release.json", json.dumps(manifest))
    return release.stage_archive(root, output.getvalue())
