"""The CI configuration file that decides which updates Specular CI checks."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

FILE = ".specular/ci.yml"


@dataclass(frozen=True)
class Config:
    mode: str
    ignore_paths: tuple[str, ...]


# Used when a branch has no configuration file, so checks run as they did before it existed.
DEFAULT = Config("auto", ())


def _error(message: str) -> ValueError:
    return ValueError(f"{FILE}: {message}")


def _check_keys(value: dict[Any, Any], prefix: str, allowed: set[str], required: set[str]) -> None:
    for key in value:
        if key not in allowed:
            raise _error(f"unknown key {prefix}{key}")
    for key in sorted(required - set(value)):
        raise _error(f"missing key {prefix}{key}")


def parse(text: str) -> Config:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise _error(f"not valid YAML: {error}") from None
    if not isinstance(data, dict):
        raise _error("must be a mapping")
    _check_keys(data, "", {"trigger"}, {"trigger"})
    trigger = data["trigger"]
    if not isinstance(trigger, dict):
        raise _error("trigger must be a mapping")
    _check_keys(trigger, "trigger.", {"mode", "ignore_paths"}, {"mode"})
    if trigger["mode"] == "manual":
        raise _error("trigger.mode manual is not supported yet")
    if trigger["mode"] != "auto":
        raise _error("trigger.mode must be auto")
    patterns = trigger.get("ignore_paths", [])
    if not isinstance(patterns, list) or not all(
        isinstance(item, str) and item.strip() and "\n" not in item for item in patterns
    ):
        raise _error("trigger.ignore_paths must be a list of patterns")
    return Config("auto", tuple(patterns))


def only_ignored(paths: Iterable[str], patterns: Iterable[str]) -> bool:
    """True when there are changed paths and every one matches a pattern, as in a .gitignore file.

    Git itself does the matching, in an empty repository, so that the checked repository's own ignore files do not count.
    """
    paths, patterns = list(paths), list(patterns)
    if not paths or not patterns:
        return False
    with tempfile.TemporaryDirectory() as directory:
        excludes = Path(directory) / "patterns"
        excludes.write_text("".join(f"{pattern}\n" for pattern in patterns))
        repository = Path(directory) / "repository"
        init = subprocess.run(["git", "init", "-q", str(repository)], capture_output=True, text=True)
        if init.returncode:
            raise OSError(f"git init failed: {init.stderr.strip()}")
        result = subprocess.run(
            ["git", "-c", f"core.excludesFile={excludes}", "check-ignore", "--no-index", "-z", "--stdin"],
            cwd=repository,
            input="".join(f"{path}\0" for path in paths),
            capture_output=True,
            text=True,
        )
    if result.returncode not in (0, 1):
        raise OSError(f"git check-ignore failed: {result.stderr.strip()}")
    return set(filter(None, result.stdout.split("\0"))) == set(paths)
