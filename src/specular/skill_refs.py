"""Stable Specular skill identifiers used in agent prompts."""

from __future__ import annotations

import functools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

from specular import layout, registrations
from specular.agent_config import codex_profile_name_error
from specular.skill_install import discover_skills

CODEX_PLUGIN_NAME = "specular-codex"
SPECULAR_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = SPECULAR_ROOT / "skills"
LOCAL_SKILL_ADAPTERS = {"opencode", "pi", "agy", "cursor-cli", "kiro-cli"}
_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SKILL_REF_PREFIX = f"<!-- specular-skill:{secrets.token_hex(16)}:"
_SKILL_REF = re.compile(rf"{re.escape(_SKILL_REF_PREFIX)}([a-z0-9]+(?:-[a-z0-9]+)*) -->")


def prompt_skill_ids(name: str) -> str:
    """Return a portable skill reference for adapter-boundary materialization."""
    if _SKILL_NAME.fullmatch(name) is None:
        raise ValueError(f"invalid skill name: {name!r}")
    return f"**{name}**{_SKILL_REF_PREFIX}{name} -->"


def stable_skill_refs(prompt: str) -> str:
    """Return ``prompt`` with skill references in a form every process shares.

    Each Specular process uses its own reference marker, so compare prompts
    across invocations (for example, on attach) in this form.
    """
    return _SKILL_REF.sub(lambda match: f"<!-- specular-skill:{match.group(1)} -->", prompt)


PluginStatus = Literal["enabled", "disabled", "absent", "unknown"]


@functools.lru_cache(maxsize=8)
def _probe_codex_plugin(
    executable: str, home: str, codex_home: str, cwd: str, profile: str | None = None
) -> PluginStatus:
    """Probe one Codex installation/config tuple for the Specular plugin."""
    env = os.environ.copy()
    if home:
        env["HOME"] = home
    else:
        env.pop("HOME", None)
    if codex_home:
        env["CODEX_HOME"] = codex_home
    else:
        env.pop("CODEX_HOME", None)
    cmd = [executable]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend(["plugin", "list"])
    deadline = time.monotonic() + 5
    for flags in (["--marketplace", "specular"], []):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = subprocess.run(
                [*cmd, *flags, "--json"], capture_output=True, text=True, timeout=remaining, env=env, cwd=cwd
            )
            if result.returncode:
                # Older CLIs do not accept --marketplace. Never retry a slow or failed marketplace.
                if (
                    flags
                    and "--marketplace" in result.stderr
                    and re.search(r"unexpected argument|unknown (?:option|argument)|unrecognized", result.stderr, re.I)
                ):
                    continue
                break
            payload = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            break
        if not isinstance(payload, dict) or not isinstance(payload.get("installed"), list):
            break
        for plugin in payload["installed"]:
            if (
                isinstance(plugin, dict)
                and plugin.get("name") == CODEX_PLUGIN_NAME
                and plugin.get("installed", True) is True
            ):
                return "enabled" if plugin.get("enabled", True) is True else "disabled"
        return "absent"
    print("WARNING: Could not determine the Specular Codex plugin status.", file=sys.stderr)
    return "unknown"


def codex_plugin_status(cwd: Path, profile: str | None = None) -> PluginStatus:
    executable = shutil.which("codex") or "codex"
    return _probe_codex_plugin(
        executable,
        os.environ.get("HOME", ""),
        os.environ.get("CODEX_HOME", ""),
        str(cwd),
        profile,
    )


def _project_dirs(cwd: Path) -> list[Path]:
    directories = []
    for directory in (cwd, *cwd.parents):
        directories.append(directory)
        if (directory / ".git").exists():
            return directories
    return [cwd]


def _codex_skill_settings(projects: list[Path], profile: str | None) -> list[dict[str, object]]:
    config = registrations.locations(projects[0])["codex"]
    paths = [config]
    if profile:
        if error := codex_profile_name_error(profile):
            raise ValueError(f"Invalid Codex profile: {error}")
        paths.append(config.with_name(f"{profile}.config.toml"))
    paths.extend(project / ".codex/config.toml" for project in reversed(projects))
    rules: list[dict[str, object]] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
            if b"skills" not in raw:
                continue
            skills = registrations.parse(path, raw).get("skills")
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot check Codex skill settings in {path}. Check your Codex configuration.") from exc
        if isinstance(skills, dict) and isinstance(skills.get("config"), list):
            rules.extend(rule for rule in skills["config"] if isinstance(rule, dict))
    return rules


def codex_skill_issues(project: Path, *, plugin: bool) -> list[str]:
    """Apply launch-time skill restrictions without starting a conversation."""
    projects = _project_dirs(project.resolve())
    rules = _codex_skill_settings(projects, None)
    if not rules:
        return []
    status: PluginStatus = "enabled" if plugin else codex_plugin_status(project)
    issues = []
    for name in _local_skill_files():
        try:
            _codex_reference(name, projects, status, rules)
        except ValueError as exc:
            issues.append(str(exc))
    return issues


def _codex_reference(name: str, projects: list[Path], plugin: PluginStatus, rules: list[dict[str, object]]) -> str:
    selected = f"{CODEX_PLUGIN_NAME}:{name}" if plugin == "enabled" else name
    registered = bundled = None
    if plugin != "enabled":
        # A project can shadow the global link, but neither link selects a plugin skill.
        candidates = [directory / ".agents/skills" / name / "SKILL.md" for directory in [*projects, Path.home()]]
        registered = next((path for path in candidates if path.is_file()), None)
        bundled = _local_skill_file(name)
    enabled = True
    for rule in rules:
        path = rule.get("path")
        if rule.get("name") in (name, selected) or (
            bundled is not None
            and isinstance(path, str)
            and Path(path).is_absolute()
            and (Path(path) == registered or Path(path).resolve() == bundled)
        ):
            enabled = rule.get("enabled") is not False
    if not enabled:
        raise ValueError(f"Codex skill '{selected}' is disabled. Check your Codex skill settings.")
    if plugin == "enabled" or (registered is not None and registered.resolve() == bundled):
        return f" (${selected})"
    return _local_skill_reference(name)


@functools.lru_cache(maxsize=1)
def _local_skill_files() -> dict[str, Path]:
    return {skill.name: skill.path / "SKILL.md" for skill in discover_skills(SKILLS_ROOT)}


def _local_skill_file(name: str) -> Path:
    try:
        path = _local_skill_files()[name]
        if not path.is_file() or not os.access(path, os.R_OK):
            raise ValueError
        return path
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError(
            f"Cannot read the Specular skill '{name}'. Restore the checkout or reinstall specular-cli."
        ) from exc


def _local_skill_reference(name: str) -> str:
    return f" (read the local Specular skill file at `{_local_skill_file(name)}`)"


def materialize_skill_refs(
    prompt: str,
    adapter: str | Path,
    *,
    codex_plugin_enabled: bool | None = None,
    cwd: Path | None = None,
    codex_profile: str | None = None,
    isolated: bool = False,
) -> str:
    """Resolve portable references to the single ID understood by an adapter."""
    if _SKILL_REF_PREFIX not in prompt:
        return prompt

    if Path(adapter).stem == "codex":
        if codex_plugin_enabled is not None:
            prefix = f"{CODEX_PLUGIN_NAME}:" if codex_plugin_enabled else ""
            return _SKILL_REF.sub(lambda match: f" (${prefix}{match.group(1)})", prompt)
        project = (cwd or Path.cwd()).resolve()
        projects = _project_dirs(project)
        rules = _codex_skill_settings(projects, codex_profile)
        plugin = codex_plugin_status(project, codex_profile)
        resolved = _SKILL_REF.sub(lambda match: _codex_reference(match.group(1), projects, plugin, rules), prompt)
    elif Path(adapter).stem in LOCAL_SKILL_ADAPTERS or (
        isolated and layout.installed(SPECULAR_ROOT) and Path(adapter).stem in {"claude-code", "copilot-cli"}
    ):
        # Project-local links aren't present in private sources or trusted confirmation directories.
        resolved = _SKILL_REF.sub(lambda match: _local_skill_reference(match.group(1)), prompt)
    else:
        resolved = _SKILL_REF.sub("", prompt)

    if _SKILL_REF_PREFIX in resolved:
        raise ValueError("unresolved Specular skill reference")
    return resolved
