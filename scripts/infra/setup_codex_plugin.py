#!/usr/bin/env python3
"""Generate and install the local Specular Codex plugin."""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import tempfile

PLUGIN_NAME = "specular-codex"
PLUGIN_VERSION = "1.7.1"
MARKETPLACE_NAME = "specular"


def build_plugin_manifest() -> dict:
    return {
        "name": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "description": (
            "Specular TLA+ workflow skills and MCP tools for code analysis, "
            "spec generation, trace validation, and bug confirmation."
        ),
        "author": {
            "name": "Specular-org",
            "url": "https://github.com/specular-org/Specular",
        },
        "homepage": "https://github.com/specular-org/Specular",
        "repository": "https://github.com/specular-org/Specular",
        "license": "Apache-2.0",
        "keywords": [
            "tla",
            "formal-methods",
            "model-checking",
            "trace-validation",
            "bug-finding",
        ],
        "skills": "./skills/",
        "mcpServers": "./.mcp.json",
        "interface": {
            "displayName": "Specular",
            "shortDescription": "Run Specular's TLA+ bug-finding workflow from Codex.",
            "longDescription": (
                "Specular packages workflow skills and MCP tools for analyzing "
                "system implementations, generating TLA+ specifications, "
                "validating traces, running model checking, and confirming "
                "bugs in source code."
            ),
            "developerName": "Specular-org",
            "category": "Developer Tools",
            "capabilities": ["Interactive", "Read", "Write"],
            "websiteURL": "https://github.com/specular-org/Specular",
            "privacyPolicyURL": "https://github.com/specular-org/Specular",
            "termsOfServiceURL": "https://github.com/specular-org/Specular",
            "defaultPrompt": [
                "Run Specular code analysis on this repository.",
                "Generate TLA+ specs from this modeling brief.",
                "Validate this trace against the TLA+ spec.",
            ],
            "brandColor": "#2563EB",
            "screenshots": [],
        },
    }


def build_mcp_config(project_root: pathlib.Path) -> dict:
    servers = {
        "tracedebugger": (
            "tools/trace_debugger/.venv/bin/python",
            "tools/trace_debugger/mcp_server.py",
        ),
        "spec_analyzer": (
            "tools/spec_analyzer/.venv/bin/python",
            "tools/spec_analyzer/mcp_server.py",
        ),
        "inv_checking_tool": (
            "tools/inv_checking_tool/.venv/bin/python",
            "tools/inv_checking_tool/mcp_server.py",
        ),
    }

    return {
        "mcpServers": {
            name: {
                "command": str(project_root / python_path),
                "args": [str(project_root / server_path)],
                "env": {"SPECULAR_ROOT": str(project_root)},
            }
            for name, (python_path, server_path) in servers.items()
        }
    }


def build_marketplace_manifest() -> dict:
    return {
        "name": MARKETPLACE_NAME,
        "interface": {"displayName": "Specular"},
        "plugins": [
            {
                "name": PLUGIN_NAME,
                "source": {
                    "source": "local",
                    "path": f"./plugins/{PLUGIN_NAME}",
                },
                "policy": {
                    "installation": "AVAILABLE",
                    "authentication": "ON_INSTALL",
                },
                "category": "Developer Tools",
            }
        ],
    }


def write_json(path: pathlib.Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def generate_plugin(project_root: pathlib.Path, plugin_root: pathlib.Path) -> None:
    skills_source = project_root / "skills"
    if not skills_source.is_dir():
        raise SystemExit(f"Skills directory not found: {skills_source}")

    plugin_dir = plugin_root / "plugins" / PLUGIN_NAME
    (plugin_dir / ".codex-plugin").mkdir(parents=True)
    shutil.copytree(
        skills_source,
        plugin_dir / "skills",
        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
    )

    write_json(plugin_dir / ".codex-plugin" / "plugin.json", build_plugin_manifest())
    write_json(plugin_dir / ".mcp.json", build_mcp_config(project_root))

    marketplace_dir = plugin_root / ".agents" / "plugins"
    marketplace_dir.mkdir(parents=True)
    write_json(marketplace_dir / "marketplace.json", build_marketplace_manifest())


def run(command: list[str], *, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    stdout = subprocess.DEVNULL if quiet else None
    stderr = subprocess.DEVNULL if quiet else None
    return subprocess.run(command, check=check, stdout=stdout, stderr=stderr)


def install_plugin(plugin_root: pathlib.Path) -> None:
    if shutil.which("codex") is None:
        raise SystemExit("codex is required to install the Specular Codex plugin")

    # Standalone server names are not proof of ownership. A plugin must
    # never remove standalone entries or another checkout's marketplace.
    run(["codex", "plugin", "marketplace", "add", str(plugin_root)])
    run(["codex", "plugin", "add", f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=pathlib.Path)
    parser.add_argument("--plugin-root", required=True, type=pathlib.Path)
    parser.add_argument(
        "--no-install",
        action="store_true",
        help="Generate plugin files without changing Codex configuration.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    project_root = args.project_root.resolve()
    plugin_root = args.plugin_root.absolute()
    if plugin_root.is_symlink():
        raise SystemExit(f"Refusing to replace a linked plugin: {plugin_root}")
    if plugin_root.exists():
        manifest = plugin_root / ".agents/plugins/marketplace.json"
        if not manifest.is_file() or json.loads(manifest.read_text()) != build_marketplace_manifest():
            raise SystemExit(f"Unrecognized marketplace: {plugin_root}")
    plugin_root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=plugin_root.parent) as temp:
        stage = pathlib.Path(temp) / "new"
        backup = pathlib.Path(temp) / "previous"
        generate_plugin(project_root, stage)
        if plugin_root.exists():
            plugin_root.rename(backup)
        try:
            stage.rename(plugin_root)
            if not args.no_install:
                install_plugin(plugin_root)
        except BaseException:
            if plugin_root.exists():
                plugin_root.rename(stage)
            if backup.exists():
                backup.rename(plugin_root)
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
