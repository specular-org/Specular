"""Remove files from a CI directory that no later step or check needs."""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from specular.ci_store import CIError, CIStore, read_json

# Reports and bug tests are smaller; TLC states, build output and long logs are mostly larger.
LARGEST_KEPT = 100_000


def _folders(root: Path) -> Iterator[tuple[Path, list[Path]]]:
    """Each directory under root with its files and symlinks, the deepest first."""
    for directory, subdirectories, names in os.walk(root, topdown=False):
        folder = Path(directory)
        links = [name for name in subdirectories if (folder / name).is_symlink()]
        yield folder, [folder / name for name in names + links]


def _allow_removal(folder: Path) -> None:
    if not os.access(folder, os.W_OK):  # Go makes the directories of its module cache read-only.
        folder.chmod(0o700)


def _remove(root: Path, unwanted: Callable[[Path], bool] = lambda path: True) -> int:
    """Remove the unwanted files under root and the directories this leaves empty; return the freed bytes."""
    freed = 0
    for folder, paths in _folders(root):
        for path in filter(unwanted, paths):
            info = path.lstat()
            _allow_removal(folder)
            path.unlink()
            freed += info.st_size if info.st_nlink == 1 else 0
        if not any(folder.iterdir()):
            _allow_removal(folder.parent)
            folder.rmdir()
    return freed


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.digest()


def _is_text(path: Path) -> bool:
    with path.open("rb") as stream:
        return b"\0" not in stream.read(8192)


def _compress(path: Path) -> int:
    """Replace a file with path.gz; return the freed bytes."""
    target = path.with_name(f"{path.name}.gz")
    if target.exists():
        return 0
    _allow_removal(path.parent)
    before = path.stat().st_size
    partial = path.with_name(f"{path.name}.gz.tmp")
    try:
        with path.open("rb") as source, gzip.open(partial, "wb", compresslevel=6) as stream:
            shutil.copyfileobj(source, stream, 1 << 20)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    path.unlink()
    return before - target.stat().st_size


def clean_step(folder: Path, source: Path, keep_copies: bool = False) -> int:
    """Shrink the workspace of a finished session of the update workflow; return the freed bytes.

    Large binary files, such as TLC states and build output, are removed, and copies of files in source too unless
    keep_copies is set. Large logs and traces are compressed. The model in spec/, its evidence/, reports, bug tests and
    other small files stay as they are.
    """
    copied: dict[int, set[bytes]] = {}
    for directory, paths in _folders(source):
        if ".git" in directory.relative_to(source).parts:
            continue
        for path in paths:
            size = path.lstat().st_size
            if stat.S_ISREG(path.lstat().st_mode) and (size > LARGEST_KEPT or not keep_copies):
                copied.setdefault(size, set()).add(_digest(path))
    long_texts = []

    def unwanted(path: Path) -> bool:
        if path.is_symlink():
            return False
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return True
        if info.st_size in copied and _digest(path) in copied[info.st_size]:
            return not keep_copies
        if info.st_size <= LARGEST_KEPT or path.suffix == ".md":
            return False
        if path.suffix == ".gz" and not path.name.endswith(".tar.gz"):
            return False
        if not _is_text(path):
            return True
        long_texts.append(path)
        return False

    freed = sum(
        _remove(part, unwanted)
        for part in folder.iterdir()
        if part.name not in ("spec", "evidence") and part.is_dir() and not part.is_symlink()
    )
    return freed + sum(map(_compress, long_texts))


def clean_stopped_step(workflow: Path) -> None:
    """Remove the large files in work/ of the sessions that a full disk stopped. They can still be resumed."""
    source = Path(read_json(workflow / "run.json")["case"])
    for session in workflow.glob("*/session.json"):
        scratch = session.parent / "work/work"
        if not (session.parent / "result.json").exists() and scratch.is_dir():
            clean_step(scratch, source, keep_copies=True)


def _clean_run(store: CIStore, name: str, current: str, sources_in_use: set[str]) -> int:
    run = store.path(f"runs/{name}")
    inputs = read_json(run / "ci-input.json")
    result = run / "ci-result.json"
    complete = result.is_file() and read_json(result).get("complete") is True
    started_from_current = inputs["previous"] == current
    if started_from_current and not complete:
        return 0  # It may be resumed.
    freed = 0
    case, source = store.path(f"runs/{name}/case"), store.path(f"runs/{name}/ci-source")
    if case.is_dir():
        sessions = store.path(f"runs/{name}/workflow").glob("*/work")
        freed += sum(clean_step(work, source) for work in sessions if work.is_dir() and not work.parent.is_symlink())
        freed += _remove(case)  # Last, since without it the run counts as cleaned.
    if not started_from_current and inputs["source"] not in sources_in_use:
        target = inputs["target"].split("|", 1)[0].strip()
        freed += _remove(source)
        freed += sum(_remove(store.path(f"runs/{name}/{target}/{copy}")) for copy in ("source", "baseline.git"))
    return freed


def clean(store: CIStore) -> list[str]:
    """Clean all runs and say what was done. The caller holds the CI store lease."""
    current = store.current_token()
    if current is None:
        return []
    state = read_json(store.path(current) / "state.json")
    sources_in_use = {state["source"]}
    if state.get("previous") is not None:  # To compare the last update with the version before it.
        sources_in_use.add(read_json(store.path(state["previous"]) / "state.json")["source"])
    freed, messages = 0, []
    for run in sorted(store.path("runs").iterdir()):
        if run.is_symlink() or not (run / "ci-input.json").is_file():
            continue
        try:
            freed += _clean_run(store, run.name, current, sources_in_use)
        except (OSError, ValueError, KeyError, CIError) as error:
            messages.append(f"Could not remove old files of CI run {run.name}: {error}")
    if freed >= 1e6:
        messages.append(f"Removed {freed / 1e6:,.0f} MB of files that later checks do not need")
    return messages
