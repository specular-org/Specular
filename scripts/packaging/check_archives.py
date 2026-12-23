"""Compare both release archives with the reviewed runtime files in Git."""

import hashlib
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INPUTS = (
    "src/specular",
    "src/specular_cli",
    "skills",
    "scripts/infra",
    "scripts/launch",
    "scripts/tlc",
    "scripts/exp/scheduler.sh",
    "scripts/exp/usage.sh",
    "tools/cfa/src/main",
    "tools/cfa/pom.xml",
    "tools/context_control",
    "tools/finding_diagrams",
    "tools/tlc_tools",
    "tools/trace_debugger",
    "tools/inv_checking_tool",
    "tools/spec_analyzer",
)


def runtime_files():
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", *INPUTS], cwd=ROOT)
    for name in tracked.decode().split("\0"):
        if not name or name == "scripts/infra/bundle_lite.py":
            continue
        if name.startswith("tools/") and (
            "/tests/" in name or "/examples/" in name or name.endswith((".md", ".tokens", ".interp"))
        ):
            continue
        yield name


def compare(actual, expected, modes):
    if actual.keys() != expected.keys():
        raise SystemExit(f"Missing: {expected.keys() - actual.keys()} Extra: {actual.keys() - expected.keys()}")
    for name, source in expected.items():
        if source.is_symlink() or source.read_bytes() != actual[name]:
            raise SystemExit(f"Archive differs from source: {name}")
        if bool(modes[name] & 0o111) != bool(source.stat().st_mode & 0o111):
            raise SystemExit(f"Executable permission differs from source: {name}")
        if re.search(rb"-----BEGIN (?:\w+ )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{36}|AKIA[A-Z0-9]{16}", actual[name]):
            raise SystemExit(f"Possible credential in {name}")


def check(directory):
    (wheel,) = directory.glob("*.whl")
    (sdist,) = directory.glob("*.tar.gz")
    if set(directory.iterdir()) != {wheel, sdist}:
        raise SystemExit("Use a clean output directory with one wheel and one sdist.")
    expected = {name: ROOT / name for name in runtime_files()}
    with zipfile.ZipFile(wheel) as archive:
        (metadata,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        info = BytesParser().parsebytes(archive.read(metadata))
        version = info["Version"]
        if info["Name"] != "specular-cli" or (len(sys.argv) > 2 and sys.argv[2] != f"v{version}"):
            raise SystemExit("Distribution name or release tag mismatch")
        prefix = f"specular_cli-{version}.dist-info/"
        metadata_files = {
            prefix + n
            for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE", "licenses/NOTICE")
        }
        names = archive.namelist()
        if len(set(names)) != len(names) or not metadata_files.issubset(names):
            raise SystemExit("Duplicate wheel entries or incomplete metadata")
        modes = {item.filename: item.external_attr >> 16 for item in archive.infolist()}
        if any(stat.S_ISLNK(mode) for mode in modes.values()):
            raise SystemExit("Wheel contains a symlink")
        files = {n: archive.read(n) for n in names if n not in metadata_files}
        compare(
            files,
            {
                name[4:] if name.startswith("src/specular_cli/") else "specular_cli/_runtime/" + name: path
                for name, path in expected.items()
            },
            modes,
        )
        # The two MCP tools run in different environments. Only their three
        # shared helpers can be identical. Skill examples run by path, not import.
        hashes = {}
        for name, data in files.items():
            if not data.strip():
                continue
            previous = hashes.setdefault(hashlib.sha256(data).digest(), name)
            if previous != name and not (
                previous.endswith(("/errors.py", "/formatters.py", "/validators.py"))
                and previous.replace("spec_analyzer/src/spec_mcp/", "trace_debugger/src/tla_mcp/") == name
            ):
                raise SystemExit(f"Unexpected duplicate: {previous}, {name}")
    with tarfile.open(sdist) as archive:
        files = {}
        modes = {}
        for member in archive:
            prefix = f"specular_cli-{version}/"
            name = member.name.removeprefix(prefix)
            if not member.isfile() or name == member.name or name in files:
                raise SystemExit(f"Invalid sdist member: {member.name}")
            files[name] = archive.extractfile(member).read()
            modes[name] = member.mode
        source_info = BytesParser().parsebytes(files.pop("PKG-INFO"))
        if any(info[key] != source_info[key] for key in ("Name", "Version", "Requires-Python", "License-Expression")):
            raise SystemExit("sdist metadata differs from wheel")
        expected.update({n: ROOT / n for n in (".gitignore", "LICENSE", "NOTICE", "pyproject.toml", "docs/PyPI.md")})
        compare(files, expected, modes)
    print(f"Verified {len(expected)} source files for specular-cli {version}.")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
