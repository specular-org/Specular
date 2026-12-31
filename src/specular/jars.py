"""Validate the TLA+ tool pair together, before replacing either file."""

from __future__ import annotations

import errno
import http.client
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile
import zlib
from pathlib import Path

from specular import layout

TLC = "tla2tools.jar"
COMMUNITY = "CommunityModules-deps.jar"
RELEASES = {TLC: "tlaplus/v1.8.0", COMMUNITY: "CommunityModules/202505152026"}
CONTENTS = {
    TLC: {"tlc2/TLC.class", "tla2sany/SANY.class"},
    COMMUNITY: {"tlc2/overrides/TLCOverrides.class", "SequencesExt.tla"},
}
CFA = "tools/cfa/target/tlaplus-parser-1.0-SNAPSHOT-jar-with-dependencies.jar"
TINY = "---- MODULE Tiny ----\nVARIABLE x\nInit == x = FALSE\nNext == x' = ~x\n====\n"
# The analyzer skips Next, so use a named action that leaves y unassigned.
MISSING_ASSIGNMENT = "---- MODULE Missing ----\nVARIABLES x, y\nStep == x' = ~x\n====\n"


def valid(path: Path, *, name: str | None = None) -> bool:
    """An override may have a different filename from the installed JAR."""
    try:
        with zipfile.ZipFile(path) as jar:
            return CONTENTS[name or path.name].issubset(jar.namelist()) and jar.testzip() is None
    except (OSError, zipfile.BadZipFile, EOFError, RuntimeError, zlib.error):
        return False


def _path_hint() -> str:
    if layout.installed(Path(__file__).resolve().parents[2]):
        return "Set SPECULAR_HOME to a simpler absolute path. Existing runs will not move."
    return "Use a checkout with a simpler directory name."


def smoke(files: dict[str, Path], *, cfa: Path | None = None) -> None:
    with tempfile.TemporaryDirectory(prefix="specular-check-") as temp:
        work = Path(temp)
        if cfa:
            classpath = [cfa, files[TLC]]
            (work / "Tiny.tla").write_text(TINY)
            _probe(work, classpath, ["CFG.SANYTransformerCli", "Tiny.tla", "Result.tla"])
            (work / "Missing.tla").write_text(MISSING_ASSIGNMENT)
            _probe(
                work,
                classpath,
                ["CFG.SANYTransformerCli", "Missing.tla", "MissingOut.tla", "--algorithm", "vav"],
                expected="[MISSING] Step branch 1: Variables not assigned: [y]",
            )
        else:
            (work / "Tiny.tla").write_text(TINY.replace("VARIABLE", "EXTENDS SequencesExt\nVARIABLE"))
            (work / "Tiny.cfg").write_text("INIT Init\nNEXT Next\n")
            args = ["tlc2.TLC", "-workers", "1", "-config", "Tiny.cfg", "Tiny.tla"]
            _probe(work, [files[TLC], files[COMMUNITY]], args, expected="2 distinct states")


def _probe(work: Path, classpath: list[Path], args: list[str], *, expected: str | None = None) -> None:
    entries = [str(p.absolute()) for p in classpath]
    for entry in entries:
        if os.pathsep in entry:
            raise ValueError(f"Java classpath separator {os.pathsep!r} in {entry}. {_path_hint()}")
    cp = os.pathsep.join(entries)
    result = subprocess.run(
        ["java", "-Xmx256m", "-cp", cp, *args],
        cwd=work,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
        text=True,
        errors="replace",
    )
    ok = expected in result.stdout if expected else (work / "Result.tla").is_file()
    if result.returncode or not ok:
        output = result.stdout.strip()
        cause = next((line for line in output.splitlines() if "Exception" in line or "Caused by:" in line), "")
        detail = output if len(output) <= 700 else f"{cause[:350] or output[:350]}\n...\n{output[-350:]}"
        hint = f"\n{_path_hint()}" if "Error decoding percent encoded characters" in output else ""
        raise ValueError(f"{' '.join(args)} verification failed. Java classpath: {cp}\n{detail}{hint}")


def _download(url: str, staged: Path, destination: Path) -> None:
    hints = {
        errno.ENOSPC: "Free space on the destination filesystem.",
        errno.EDQUOT: "Free space or increase your disk quota.",
        errno.EFBIG: "Check your file size limit.",
        errno.EACCES: "Check write permissions on the destination directory.",
        errno.EROFS: "Choose a writable directory.",
    }
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(url, timeout=45) as response, staged.open("wb") as output:
                if not response.geturl().startswith("https://"):
                    raise ValueError("The download did not use HTTPS.")
                shutil.copyfileobj(response, output)
            return
        except (OSError, http.client.HTTPException) as exc:
            hint = hints.get(getattr(exc, "errno", 0) or 0)
            if hint is None and attempt < 3:
                # A brief network failure should not fail the whole setup.
                print(f"Download failed: {exc}. Retrying.", flush=True)
                time.sleep(5 * attempt)
                continue
            hint = hint or "Check the network connection and retry."
            raise ValueError(f"Could not download {destination}: {exc}. {hint}") from exc


def install(directory: Path, *, previous: list[Path] | None = None, refresh: set[str] | None = None) -> None:
    if directory.is_symlink():
        raise ValueError(f"Refusing to change a linked tool directory: {directory}")
    refresh = refresh or set()
    files = {name: directory / name for name in RELEASES if name not in refresh and valid(directory / name)}
    if len(files) == len(RELEASES):
        smoke(files)
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        staging = tempfile.TemporaryDirectory(dir=directory)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM):
            raise ValueError(f"Cannot repair TLA+ tools in {directory}. Run setup with write access.") from exc
        raise
    with staging as raw:
        for name, release in RELEASES.items():
            if name in files:
                continue
            destination = directory / name
            if destination.is_symlink() or (destination.exists() and not destination.is_file()):
                raise ValueError(f"Refusing to replace {destination}")
            staged = Path(raw) / name
            candidates = [] if name in refresh else previous or []
            for old in candidates:
                candidate = old / "lib" / name
                if not candidate.is_symlink() and valid(candidate):
                    shutil.copyfile(candidate, staged)
                    break
            else:
                repo, tag = release.split("/")
                url = f"https://github.com/tlaplus/{repo}/releases/download/{tag}/{name}"
                print(f"Downloading {name} from {url}", flush=True)
                _download(url, staged, destination)
            if not valid(staged):
                raise ValueError(f"Invalid JAR: {name}. The original file was not changed.")
            files[name] = staged
        smoke(files)
        for name, path in files.items():
            if path.parent != directory:
                path.replace(directory / name)
