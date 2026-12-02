"""Shared paths and small helpers of the chain runner."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
EXPERIMENT = HERE.parent                       # research/ci-evolution/spec-history
DATASET = EXPERIMENT / "dataset"
INV_E2E = EXPERIMENT.parent / "inv-e2e"        # sandbox, workspace and agent helpers
REPO = EXPERIMENT.parents[2]                   # repository root (chains.json paths are relative to it)
ARMS = ("h0", "h1")
OUTPUT_DIR = ".specular-output"


def env_path(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"set ${name} (see the README)")
    return Path(value)


# Work directory outside git: materialized steps, skill trees, workspaces, runs.
WORK = env_path("SPEC_HISTORY_WORK")
# Frozen main-tools build (inv-e2e/build_main_tools.py): MCP runtime, specular CLI, sandbox scripts.
MAIN_TOOLS = Path(os.environ["SPEC_HISTORY_MAIN_TOOLS"]) if os.environ.get("SPEC_HISTORY_MAIN_TOOLS") else None


def read_json(path: Path) -> Any:
    return json.loads(path.read_text())


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def chain(chain_id: str) -> dict[str, Any]:
    for c in read_json(DATASET / "chains.json")["chains"]:
        if c["chain_id"] == chain_id:
            return c
    raise SystemExit(f"unknown chain {chain_id}")


def run_root(chain_id: str, arm: str, label: str) -> Path:
    """WORK/runs/<chain>/<arm>/<label>: one sequential run of a chain."""
    if arm not in ARMS:
        raise SystemExit(f"unknown arm {arm}")
    return WORK / "runs" / chain_id / arm / label
