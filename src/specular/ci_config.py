"""The CI configuration file that decides which updates Specular CI checks."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import yaml

FILE = ".specular/ci.yml"


@dataclass(frozen=True)
class Config:
    mode: str
    ignore_paths: tuple[str, ...]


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
    if not isinstance(patterns, list) or not all(isinstance(item, str) and item for item in patterns):
        raise _error("trigger.ignore_paths must be a list of patterns")
    return Config("auto", tuple(patterns))


def _regex(pattern: str) -> re.Pattern[str]:
    # `*` and `?` stay inside one path segment; `**` crosses directories.
    # A pattern without `/` matches a file name in any directory.
    anchored = "/" in pattern
    pattern = pattern.removeprefix("/")
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(parts))


def only_ignored(paths: Iterable[str], patterns: Iterable[str]) -> bool:
    """True when there are changed paths and every one matches a pattern."""
    expressions = [_regex(pattern) for pattern in patterns]
    paths = list(paths)
    return bool(paths and expressions) and all(
        any(expression.fullmatch(path) for expression in expressions) for path in paths
    )
