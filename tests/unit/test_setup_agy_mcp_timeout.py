"""Tests for scripts/infra/setup_agy_mcp_timeout.py (Antigravity CLI MCP timeout)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts/infra/setup_agy_mcp_timeout.py"
SETUP = REPO_ROOT / "scripts/infra/setup.sh"
# The entry shape `agy mcp add --env SPECULAR_ROOT=/specular tracedebugger /py /srv/mcp_server.py` documents.
REGISTERED = {"command": "/py", "args": ["/srv/mcp_server.py"], "env": {"SPECULAR_ROOT": "/specular"}}


def _set(config: Path, *, seconds: str = "1800", name: str = "tracedebugger") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(HELPER), str(config), name, "/specular", "/py", "/srv/mcp_server.py", seconds],
        capture_output=True,
        text=True,
        check=False,
    )


def _write(config: Path, servers: dict[str, object], **extra: object) -> None:
    config.write_text(json.dumps({"mcpServers": servers, **extra}))


def test_sets_timeout_and_keeps_everything_else(tmp_path: Path) -> None:
    config = tmp_path / "mcp_config.json"
    other = {"serverUrl": "https://example.test/mcp", "timeoutSeconds": 60}
    _write(config, {"mine": other, "tracedebugger": {**REGISTERED, "disabledTools": ["clean_traces"]}}, extra=True)
    config.chmod(0o600)
    result = _set(config)
    assert result.returncode == 0 and "agy MCP timeout set: tracedebugger (1800 s)" in result.stdout
    assert json.loads(config.read_text()) == {
        "mcpServers": {
            "mine": other,
            "tracedebugger": {**REGISTERED, "disabledTools": ["clean_traces"], "timeoutSeconds": 1800},
        },
        "extra": True,
    }
    assert config.stat().st_mode & 0o777 == 0o600
    assert [path.name for path in tmp_path.iterdir()] == ["mcp_config.json"]


def test_zero_means_unset(tmp_path: Path) -> None:
    config = tmp_path / "mcp_config.json"
    _write(config, {"tracedebugger": {**REGISTERED, "timeoutSeconds": 0}})
    assert _set(config).returncode == 0
    assert json.loads(config.read_text())["mcpServers"]["tracedebugger"]["timeoutSeconds"] == 1800


def test_rerun_is_idempotent(tmp_path: Path) -> None:
    config = tmp_path / "mcp_config.json"
    _write(config, {"tracedebugger": REGISTERED})
    assert _set(config).returncode == 0
    before = config.read_bytes()
    again = _set(config)
    assert again.returncode == 0 and "already set" in again.stdout
    assert config.read_bytes() == before


def test_own_timeout_is_kept(tmp_path: Path) -> None:
    for value in (-1, 60, 3600, True, "900"):
        config = tmp_path / f"own-{value}.json"
        _write(config, {"tracedebugger": {**REGISTERED, "timeoutSeconds": value}})
        before = config.read_bytes()
        result = _set(config)
        assert result.returncode == (0 if type(value) is int else 3), (value, result.stdout)
        assert f"keeps its own timeoutSeconds ({json.dumps(value)})" in result.stdout
        if result.returncode == 3:
            assert '"timeoutSeconds": 1800 in the "tracedebugger" entry' in result.stdout
        assert config.read_bytes() == before


def test_foreign_missing_invalid_and_symlinked_configs_are_left_unchanged(tmp_path: Path) -> None:
    cases: dict[str, str] = {
        "other-command.json": json.dumps({"mcpServers": {"tracedebugger": {**REGISTERED, "command": "/other"}}}),
        "other-args.json": json.dumps({"mcpServers": {"tracedebugger": {**REGISTERED, "args": ["/x.py"]}}}),
        "other-root.json": json.dumps(
            {"mcpServers": {"tracedebugger": {**REGISTERED, "env": {"SPECULAR_ROOT": "/x"}}}}
        ),
        "no-entry.json": json.dumps({"mcpServers": {"spec_analyzer": REGISTERED}}),
        "no-servers.json": json.dumps({}),
        "shape.json": json.dumps({"mcpServers": []}),
        "invalid.json": "{not json",
    }
    for file_name, text in cases.items():
        (tmp_path / file_name).write_text(text)
    target = tmp_path / "real.json"
    _write(target, {"tracedebugger": REGISTERED})
    link = tmp_path / "link.json"
    link.symlink_to(target)
    for config in [*(tmp_path / file_name for file_name in cases), link]:
        before = config.read_bytes()
        result = _set(config)
        assert result.returncode == 3, (config, result.stdout)
        assert config.read_bytes() == before
    assert "differs from Specular's" in _set(tmp_path / "other-root.json").stdout
    assert "was not found in" in _set(tmp_path / "no-entry.json").stdout
    assert "symbolic link" in _set(link).stdout
    missing = _set(tmp_path / "absent.json")
    assert missing.returncode == 3 and "was not found" in missing.stdout
    assert not (tmp_path / "absent.json").exists()


def test_usage_errors(tmp_path: Path) -> None:
    config = tmp_path / "mcp_config.json"
    _write(config, {"tracedebugger": REGISTERED})
    before = config.read_bytes()
    for seconds in ("0", "-1", "ten", ""):
        assert _set(config, seconds=seconds).returncode == 2
    assert subprocess.run([sys.executable, "-I", str(HELPER)], capture_output=True, check=False).returncode == 2
    assert config.read_bytes() == before


def test_setup_sets_a_positive_timeout_after_agy_mcp_add() -> None:
    text = SETUP.read_text()
    assert 'AGY_MCP_CONFIG="$HOME/.gemini/config/mcp_config.json"' in text
    assert "\nAGY_MCP_TIMEOUT_SECONDS=1800\n" in text
    function = text[text.index("setup_agy_mcp() {") :].split("\n}\n", 1)[0]
    assert function.index("agy mcp add") < function.index('"$SCRIPT_DIR/setup_agy_mcp_timeout.py"')
    assert '"$AGY_MCP_CONFIG" "$mcp_name" "$project_root" "$python_path" "$server_path"' in function
