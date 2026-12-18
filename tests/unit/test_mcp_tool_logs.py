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

TOOLS = Path(__file__).resolve().parents[2] / "tools"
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
def test_logs_stay_in_the_home_directory_by_default(tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPECULAR_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert load(tool).default_log_dir() == str(tmp_path.resolve() / ".specular" / "logs" / tool)


@pytest.mark.parametrize("tool", LOGGERS)
def test_logs_follow_specular_home(tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "data"
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("SPECULAR_HOME", str(home))
    with restored_root_logger():
        load(tool).setup_logging()
    assert (home / "logs" / tool / "mcp_server.log").is_file()
    assert not (tmp_path / "user").exists()


@pytest.mark.parametrize("tool", LOGGERS)
def test_a_relative_specular_home_is_rejected(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in ("", "relative"):
        monkeypatch.setenv("SPECULAR_HOME", bad)
        with pytest.raises(SystemExit, match="absolute"):
            load(tool).default_log_dir()
