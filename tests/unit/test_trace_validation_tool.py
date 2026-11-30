"""The trace-validation tool's reading of TLC output."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

TOOL_SRC = Path(__file__).resolve().parents[2] / "tools/trace_debugger/src"
if str(TOOL_SRC) not in sys.path:
    sys.path.insert(0, str(TOOL_SRC))

PASSED = """\
Computing initial states...
Finished computing initial states: 1 distinct state generated at 2026-11-30 17:51:11.
Progress(12) at 2026-11-30 17:51:11: 3 states generated, 3 distinct states found, 1 states left on queue.
Model checking completed. No error has been found.
40 states generated, 40 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 40.
"""

NO_INITIAL_STATE = """\
Computing initial states...
Finished computing initial states: 0 distinct states generated at 2026-11-30 17:51:11.
Progress(1) at 2026-11-30 17:51:11: 0 states generated, 0 distinct states found, 0 states left on queue.
Checking temporal properties for the complete state space with 0 total distinct states at (2026-11-30 17:51:11)
Model checking completed. No error has been found.
0 states generated, 0 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 0.
"""


def parse(output: str) -> dict[str, Any]:
    handler = importlib.import_module("tla_mcp.handlers.trace_validation").TraceValidationHandler()
    result: dict[str, Any] = handler._parse_output(output)
    return result


def test_a_matched_trace_passes_with_its_final_state_count() -> None:
    assert parse(PASSED) == {"status": "success", "states_generated": 40, "message": "Trace validation passed"}


def test_a_trace_spec_without_an_initial_state_is_not_a_pass() -> None:
    result = parse(NO_INITIAL_STATE)
    assert result["status"] == "trace_mismatch"
    assert result["failed_trace_line"] == 0 and result["states_generated"] == 0
    assert "no initial state" in result["suggestion"] and "TraceInit" in result["suggestion"]


def test_zero_states_without_the_initial_state_line_is_not_a_pass_either() -> None:
    output = "Model checking completed. No error has been found.\n0 states generated, 0 distinct states found.\n"
    assert parse(output)["status"] == "trace_mismatch"


def test_a_pass_without_a_state_count_stays_a_pass() -> None:
    result = parse("Model checking completed. No error has been found.\n")
    assert result == {"status": "success", "states_generated": 0, "message": "Trace validation passed"}


def test_the_parallel_tool_counts_a_trace_without_an_initial_state_as_failed() -> None:
    handler = importlib.import_module("tla_mcp.handlers.trace_validation_parallel").ParallelTraceValidationHandler()
    condensed = handler._condense_result(parse(NO_INITIAL_STATE))
    assert condensed["status"] == "trace_mismatch" and "TraceInit" in condensed["suggestion"]
