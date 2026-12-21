#!/bin/sh
set -eu

task_node="${1:?Specify a stable identity from config/nodes.json}"
shift

if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then
    task_root="$1"
    shift
else
    task_root="${IFZ_ROOT:-/opt/ifz-lobby}"
fi

script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
script_root="$(dirname -- "$script_dir")"

portable_version="3.12.16"
portable_tag="20261215"
portable_staging=""
portable_tmp=""
helper_root=""

privilege=""
if [ "$(id -u)" -ne 0 ] 2>/dev/null; then
    if command -v sudo >/dev/null 2>&1; then
        privilege="sudo"
    fi
fi

as_root() {
    if [ -n "$privilege" ]; then
        "$privilege" "$@"
    else
        "$@"
    fi
}

require_root_access() {
    if [ "$(id -u)" -ne 0 ] 2>/dev/null && [ -z "$privilege" ]; then
        echo "[bootstrap] Root access is required; run as root or install sudo." >&2
        return 1
    fi
}

cleanup_paths() {
    if [ -n "$portable_staging" ]; then
        as_root rm -rf -- "$portable_staging" >/dev/null 2>&1 || true
    fi
    if [ -n "$portable_tmp" ]; then
        rm -rf -- "$portable_tmp" >/dev/null 2>&1 || true
    fi
    if [ -n "$helper_root" ]; then
        rm -rf -- "$helper_root" >/dev/null 2>&1 || true
    fi
}

trap cleanup_paths EXIT
trap 'exit 130' HUP INT TERM

python_supported() {
    [ -n "${1:-}" ] && [ -x "$1" ] &&
        "$1" -I -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
        >/dev/null 2>&1
}

find_python() {
    for candidate in \
        "${IFZ_PYTHON:-}" \
        "${IFZ_PORTABLE_PYTHON:-}" \
        python3.13 python3.12 python3.11 python3 python
    do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            resolved="$candidate"
        elif [ -n "$candidate" ] && command -v "$candidate" >/dev/null 2>&1; then
            resolved="$(command -v "$candidate")"
        else
            continue
        fi
        if python_supported "$resolved"; then
            printf '%s\n' "$resolved"
            return 0
        fi
    done
    return 1
}

download_file() {
    url="$1"
    output="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --retry 3 --retry-delay 2 --connect-timeout 20 --max-time 300 \
            -o "$output" "$url" >&2
    elif command -v wget >/dev/null 2>&1; then
        wget -T 30 -O "$output" "$url" >&2
    elif command -v busybox >/dev/null 2>&1 && busybox wget --help >/dev/null 2>&1; then
        busybox wget -T 30 -O "$output" "$url" >&2
    else
        echo "[bootstrap] curl or wget is required to download portable Python." >&2
        return 1
    fi
}

file_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        set -- $(sha256sum "$1")
        printf '%s\n' "$1"
    elif command -v shasum >/dev/null 2>&1; then
        set -- $(shasum -a 256 "$1")
        printf '%s\n' "$1"
    elif command -v openssl >/dev/null 2>&1; then
        set -- $(openssl dgst -sha256 "$1")
        value=""
        for value in "$@"; do
            :
        done
        printf '%s\n' "$value"
    else
        echo "[bootstrap] sha256sum, shasum or openssl is required to verify Python." >&2
        return 1
    fi
}

install_portable_python() {
    case "$(uname -m 2>/dev/null || true)" in
        x86_64|amd64) portable_arch="x86_64" ;;
        aarch64|arm64) portable_arch="aarch64" ;;
        *)
            echo "[bootstrap] Automatic portable Python is unavailable on this CPU architecture." >&2
            echo "[bootstrap] Install Python 3.11+ or set IFZ_PORTABLE_PYTHON to an existing interpreter." >&2
            return 1
            ;;
    esac

    portable_libc="gnu"
    if [ -f /etc/alpine-release ] ||
        { command -v ldd >/dev/null 2>&1 && ldd --version 2>&1 | grep -qi musl; }
    then
        portable_libc="musl"
    fi

    case "$portable_arch-$portable_libc" in
        x86_64-gnu) portable_sha256="482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad" ;;
        aarch64-gnu) portable_sha256="377068f63325422b75679c9c1b3f9a73d5630ea545b289cfe4bc6b969dfd1c20" ;;
        x86_64-musl) portable_sha256="0bc65be3823c51ce2d078b2c78dde841df212459401ce25a693ae7a61e1256ce" ;;
        aarch64-musl) portable_sha256="0525034afb43d2d55d1b56c6b8067c3d9a56f66998d16112f9063ca44e220a4c" ;;
        *)
            echo "[bootstrap] No pinned portable Python build exists for $portable_arch-$portable_libc." >&2
            return 1
            ;;
    esac

    portable_base="$task_root/.deploy/python"
    portable_final="$portable_base/$portable_version-$portable_tag-$portable_arch-$portable_libc"
    portable_python="$portable_final/bin/python3"

    if [ -x "$portable_python" ] &&
        as_root "$portable_python" -I -c \
            'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
            >/dev/null 2>&1
    then
        printf '%s\n' "$portable_python"
        return 0
    fi

    require_root_access || return 1
    portable_tmp="$(mktemp -d "${TMPDIR:-/tmp}/ifz-python.XXXXXX")" || {
        echo "[bootstrap] Could not create a temporary directory for portable Python." >&2
        return 1
    }
    portable_archive="$portable_tmp/python.tar.gz"
    portable_asset="cpython-$portable_version+$portable_tag-$portable_arch-unknown-linux-$portable_libc-install_only_stripped.tar.gz"
    portable_url="https://github.com/astral-sh/python-build-standalone/releases/download/$portable_tag/$portable_asset"

    echo "[bootstrap] Installing pinned Python $portable_version for $portable_arch/$portable_libc." >&2
    if ! download_file "$portable_url" "$portable_archive"; then
        echo "[bootstrap] Portable Python download failed. Set IFZ_PORTABLE_PYTHON and rerun." >&2
        return 1
    fi
    portable_actual="$(file_sha256 "$portable_archive")" || return 1
    if [ "$portable_actual" != "$portable_sha256" ]; then
        echo "[bootstrap] Portable Python checksum mismatch; refusing to execute it." >&2
        return 1
    fi

    portable_staging="$portable_base/.install-$portable_version-$portable_tag-$$"
    as_root mkdir -p "$portable_base" "$portable_staging"
    if ! as_root tar -xzf "$portable_archive" -C "$portable_staging"; then
        echo "[bootstrap] Could not extract portable Python; install tar and gzip and rerun." >&2
        return 1
    fi
    portable_candidate="$portable_staging/python/bin/python3"
    if [ ! -x "$portable_candidate" ] ||
        ! as_root "$portable_candidate" -I -c \
            'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
            >/dev/null 2>&1
    then
        echo "[bootstrap] The downloaded portable Python did not pass its runtime check." >&2
        return 1
    fi

    as_root rm -rf -- "$portable_final"
    as_root mv "$portable_staging/python" "$portable_final"
    as_root rm -rf -- "$portable_staging"
    portable_staging=""
    printf '%s\n' "$portable_python"
}

emit_python_if_found() {
    found_python="$(find_python)" || return 1
    printf '%s\n' "$found_python"
    return 0
}

install_python() {
    require_root_access || return 1
    echo "[bootstrap] Python 3.11+ not found; checking the operating system package manager." >&2

    if command -v apt-get >/dev/null 2>&1; then
        as_root env DEBIAN_FRONTEND=noninteractive apt-get update >&2 || true
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates >&2 || true
        for package in python3.13 python3.12 python3.11 python3; do
            as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$package" >&2 || true
            if emit_python_if_found; then
                return 0
            fi
        done
    elif command -v dnf >/dev/null 2>&1; then
        as_root dnf install -y ca-certificates >&2 || true
        for package in python3.13 python3.12 python3.11 python3; do
            as_root dnf install -y "$package" >&2 || true
            if emit_python_if_found; then
                return 0
            fi
        done
    elif command -v yum >/dev/null 2>&1; then
        as_root yum install -y ca-certificates >&2 || true
        for package in python3.12 python3.11 python3; do
            as_root yum install -y "$package" >&2 || true
            if emit_python_if_found; then
                return 0
            fi
        done
    elif command -v apk >/dev/null 2>&1; then
        as_root apk add --no-cache python3 ca-certificates >&2 || true
        if emit_python_if_found; then
            return 0
        fi
    elif command -v zypper >/dev/null 2>&1; then
        as_root zypper --non-interactive install ca-certificates >&2 || true
        for package in python313 python312 python311 python3; do
            as_root zypper --non-interactive install "$package" >&2 || true
            if emit_python_if_found; then
                return 0
            fi
        done
    elif command -v pacman >/dev/null 2>&1; then
        as_root pacman -Sy --noconfirm python ca-certificates >&2 || true
        if emit_python_if_found; then
            return 0
        fi
    elif command -v opkg >/dev/null 2>&1; then
        as_root opkg update >&2 || true
        for package in python3 python3-ssl python3-urllib ca-certificates; do
            as_root opkg install "$package" >&2 || true
        done
        if emit_python_if_found; then
            return 0
        fi
    else
        echo "[bootstrap] No supported package manager was found; trying portable Python." >&2
    fi

    if emit_python_if_found; then
        return 0
    fi
    install_portable_python
}

if ! task_python="$(find_python)"; then
    dry_run=0
    for argument in "$@"; do
        [ "$argument" = "--dry-run" ] && dry_run=1
    done
    if [ "$dry_run" -eq 1 ]; then
        echo "[bootstrap] Python 3.11+ is missing; a normal run would install a system package or pinned portable Python." >&2
        exit 1
    fi
    task_python="$(install_python)" || {
        echo "[bootstrap] Python 3.11+ could not be installed." >&2
        echo "[bootstrap] Install Python 3.11+ or set IFZ_PORTABLE_PYTHON to its executable." >&2
        exit 1
    }
fi

if [ -f "$script_dir/provision.py" ] &&
    [ -f "$script_dir/release.py" ] &&
    [ -f "$script_dir/install_release.py" ] &&
    [ -f "$script_root/config/nodes.json" ]
then
    provision="$script_dir/provision.py"
else
    helper_root="$(mktemp -d "${TMPDIR:-/tmp}/ifz-bootstrap.XXXXXX")" || {
        echo "[bootstrap] Could not create a temporary helper directory." >&2
        exit 1
    }
    "$task_python" -I -B - "$helper_root" <<'PY'
import io
import json
import os
from pathlib import Path
import sys
import urllib.request
import zipfile

REPOSITORY = "ruoxinzhi/ifz-lobby"
CHANNEL = "main"
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
FILES = (
    "deploy/provision.py",
    "deploy/release.py",
    "deploy/install_release.py",
    "config/nodes.json",
)


def download(url, limit):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "IFZ-Bootstrap/1",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("download exceeds its limit")
    return body


def published_commit():
    try:
        pointer = json.loads(
            download(
                "https://api.github.com/repos/%s/git/ref/heads/%s"
                % (REPOSITORY, CHANNEL),
                65536,
            )
        )
        commit = str(pointer.get("object", {}).get("sha", ""))
        if len(commit) == 40 and all(char in "0123456789abcdef" for char in commit):
            return commit
    except (OSError, ValueError, TypeError):
        pass

    body = download(
        "https://github.com/%s.git/info/refs?service=git-upload-pack"
        % REPOSITORY,
        65536,
    )
    if not body.startswith(b"001e# service=git-upload-pack\n0000"):
        raise ValueError("invalid Git reference advertisement")
    offset = 0
    commit = ""
    while offset < len(body):
        if offset + 4 > len(body):
            raise ValueError("truncated Git reference packet")
        try:
            size = int(body[offset:offset + 4], 16)
        except ValueError as error:
            raise ValueError("invalid Git reference packet size") from error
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
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError("invalid published Git commit")
    return commit


def main():
    destination = Path(sys.argv[1]).resolve()
    commit = published_commit()
    archive = download(
        "https://codeload.github.com/%s/zip/%s" % (REPOSITORY, commit),
        MAX_ARCHIVE,
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        names = bundle.namelist()
        total = 0
        for relative in FILES:
            matches = [
                name for name in names
                if "/" in name and name.split("/", 1)[1] == relative
            ]
            if len(matches) != 1:
                raise ValueError("published bundle is missing %s" % relative)
            member = bundle.getinfo(matches[0])
            if member.is_dir() or member.file_size > MAX_FILE:
                raise ValueError("invalid published helper: %s" % relative)
            total += member.file_size
            if total > MAX_FILE * len(FILES):
                raise ValueError("published helpers exceed their size limit")
            body = bundle.read(member)
            if relative.endswith(".py"):
                compile(body, relative, "exec")
            else:
                config = json.loads(body.decode("utf-8"))
                if not isinstance(config, dict):
                    raise ValueError("invalid published node configuration")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_bytes(body)
            os.replace(temporary, target)


if __name__ == "__main__":
    main()
PY
    provision="$helper_root/deploy/provision.py"
fi

needs_root=1
case " $* " in
    *" --dry-run "*|*" --no-autostart "*) needs_root=0 ;;
esac
if [ "$needs_root" -eq 1 ]; then
    require_root_access || exit 1
    as_root env PYTHONUTF8=1 "$task_python" -u -B "$provision" \
        --node "$task_node" --platform linux --python "$task_python" \
        --root "$task_root" "$@"
else
    env PYTHONUTF8=1 "$task_python" -u -B "$provision" \
        --node "$task_node" --platform linux --python "$task_python" \
        --root "$task_root" "$@"
fi
