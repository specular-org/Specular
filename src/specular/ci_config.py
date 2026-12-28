"""The CI configuration file that decides which updates Specular CI checks."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

FILE = ".specular/ci.yml"
COST_LIMITS = {"per_run", "per_week", "per_month", "per_year"}


@dataclass(frozen=True)
class Config:
    mode: str
    ignore_paths: tuple[str, ...]
    cost_limits: dict[str, float] = field(default_factory=dict)  # USD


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
    _check_keys(data, "", {"trigger", "cost_limit_usd"}, set())
    trigger = data.get("trigger", {"mode": "auto"})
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
    limits = _cost_limits(data["cost_limit_usd"]) if "cost_limit_usd" in data else {}
    return Config("auto", tuple(patterns), limits)


def _cost_limits(value: Any) -> dict[str, float]:
    if not isinstance(value, dict) or not value:
        raise _error("cost_limit_usd must be a mapping with at least one limit")
    _check_keys(value, "cost_limit_usd.", COST_LIMITS, set())
    for key, limit in value.items():
        if type(limit) not in (int, float) or not 0.01 <= limit <= sys.float_info.max:
            raise _error(f"cost_limit_usd.{key} must be a number of at least 0.01")
    return {key: float(limit) for key, limit in value.items()}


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
