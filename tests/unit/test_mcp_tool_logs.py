"""The spec analyzer and trace debugger servers write their logs to the Specular data directory."""

from __future__ import annotations

import contextlib
import importlib
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from specular import layout

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
LOGGERS = {
    "spec_analyzer": ("spec_analyzer/src", "spec_mcp.utils.logger"),
    "trace_debugger": ("trace_debugger/src", "tla_mcp.utils.logger"),
}


def load(tool: str) -> ModuleType:
    source, module = LOGGERS[tool]
    if str(TOOLS / source) not in sys.path:
        sys.path.insert(0, str(TOOLS / source))
    return importlib.import_module(module)


@contextlib.contextmanager
def restored_root_logger() -> Iterator[None]:
    """setup_logging replaces the root handlers; give the test runner's back afterwards."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        yield
    finally:
        for handler in root.handlers:
            if handler not in handlers:
                handler.close()
        root.handlers[:] = handlers
        root.setLevel(level)


@pytest.mark.parametrize("tool", LOGGERS)
def test_an_installed_runtime_logs_to_its_data_directory(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("SPECULAR_HOME", str(tmp_path / "data"))
    bundle = tmp_path / "site-packages/specular_cli/_runtime"
    for name in ("scripts", "skills", "src"):
        (bundle / name).mkdir(parents=True)
    for directory in TOOLS.iterdir():
        if directory.is_dir():
            (bundle / "tools" / directory.name).mkdir(parents=True)
    runtime = layout.prepare(bundle)
    expected = layout.data_root(bundle) / "logs" / tool
    # The registration passes only SPECULAR_ROOT; some agents drop the rest of the environment.
    monkeypatch.delenv("SPECULAR_HOME")
    monkeypatch.setenv("SPECULAR_ROOT", str(runtime))
    with restored_root_logger():
        load(tool).setup_logging()
    assert (expected / "mcp_server.log").is_file()
    assert not (tmp_path / "user").exists()


@pytest.mark.parametrize("tool", LOGGERS)
@pytest.mark.parametrize("root", [str(ROOT), None], ids=["checkout", "unset"])
def test_other_servers_log_to_the_home_directory(
    tool: str, root: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    if root is None:
        monkeypatch.delenv("SPECULAR_ROOT", raising=False)
    else:
        monkeypatch.setenv("SPECULAR_ROOT", root)
    assert load(tool).default_log_dir() == str(tmp_path / ".specular" / "logs" / tool)
