"""Optional Git leads for investigation, never evidence of a bug's origin."""

import os
import re
import select
import subprocess
import time
from pathlib import Path

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_WINDOW = 50
_LIMIT = 1 << 20
_DIFF = (
    "diff",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--no-color",
    "--submodule=short",
    "--raw",
    "-z",
    "-p",
    "-U0",
)
_IGNORE = {"this", "that", "when", "with", "from", "then", "return", "true", "false", "none", "null", "error"}


def _git(repo: Path, deadline: float, *args: str) -> bytes:
    """Read bounded local output. Older Git also needs transports disabled."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    if time.monotonic() >= deadline:
        raise ValueError("Git time budget exhausted")
    with subprocess.Popen(
        ["git", "--literal-pathspecs", *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as proc:
        try:
            output = bytearray()
            while len(output) <= _LIMIT:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                    break
                chunk = proc.stdout.read(65536)
                if not chunk:
                    if proc.wait(timeout=deadline - time.monotonic()) == 0:
                        return bytes(output)
                    break
                output.extend(chunk)
            raise ValueError("Git history unavailable or exceeds budget")
        finally:
            if proc.poll() is None:
                proc.kill()


def _changed(patch: bytes, path: str) -> set[str]:
    # Even a literal Git pathspec can match a directory. Check the raw path,
    # and exclude patch headers, hunk context and unchanged source lines.
    parts = patch.split(b"\0", 3)
    if len(parts) != 4 or parts[1] != path.encode() or parts[2]:
        return set()
    body = parts[3].decode(errors="replace").partition("\n@@")[2]
    return {word for line in body.split("\n") if line.startswith(("+", "-")) for word in re.findall(r"\w+", line)}


def rank(repo: Path, start: str, end: str, bug: dict, *, deadline=None) -> list[str]:
    """Rank up to three commits on (start, end], newest first on ties."""
    if not isinstance(repo, Path) or not all(isinstance(oid, str) and _OID.fullmatch(oid) for oid in (start, end)):
        return []
    witness = bug.get("witness") if isinstance(bug, dict) else None
    if not isinstance(witness, dict):
        return []
    path, symbol = witness.get("file"), witness.get("symbol")
    if not isinstance(path, str) or any(part in ("", ".", "..") for part in path.split("/")):
        return []
    if symbol is not None and not isinstance(symbol, str):
        return []
    text = " ".join(s[:4096] for s in (bug.get("title"), bug.get("detail")) if isinstance(s, str))
    terms = set(re.findall(r"\b[a-z_]\w{3,}\b", text.lower())) - _IGNORE
    if not symbol and len(terms) < 2:
        return []

    limit = time.monotonic() + 5
    deadline = min(limit, deadline) if deadline is not None else limit
    try:
        # rev-list prints full commit IDs even for abbreviated or tag inputs.
        history = _git(repo, deadline, "rev-list", "--first-parent", f"-{_WINDOW + 1}", end, "--").decode().splitlines()
        if not history or history[0] != end or start not in history:
            return []
        candidates = []
        for index in range(history.index(start)):
            commit = history[index]
            patch = _git(repo, deadline, *_DIFF, history[index + 1], commit, "--", path)
            words = _changed(patch, path)
            exact = symbol in words
            overlap = len(terms.intersection(word.lower() for word in words))
            if exact or overlap >= 2:
                candidates.append(((exact, overlap), commit))
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return [commit for _, commit in candidates[:3]]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
