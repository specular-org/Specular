"""Write the final cumulative usage reported by Codex for this thread."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .pricing import estimate

if TYPE_CHECKING:
    from .event_stream import StreamStatus


def counters(event: object) -> dict[str, int]:
    if not isinstance(event, dict) or event.get("type") != "turn.completed":
        return {}
    raw = event.get("usage")
    if not isinstance(raw, dict):
        return {}
    counts: dict[str, int] = {}
    for key in (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "cache_write_input_tokens",
    ):
        if key == "cache_write_input_tokens" and key not in raw:
            continue
        value = raw.get(key)
        if type(value) is not int or not 0 <= value < 2**63:
            return {}
        counts[key] = value
    if (
        counts["cached_input_tokens"] > counts["input_tokens"]
        or counts["reasoning_output_tokens"] > counts["output_tokens"]
    ):
        return {}
    # Native input includes cached reads and output includes reasoning.
    counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def write_usage(path: Path, status: StreamStatus, model: str) -> None:
    session = status.session_id if status.resume_ok else None
    usage = counters(status.terminal_record) if session else {}
    cost, version = estimate(model, usage) if usage else (None, None)
    if not session:
        print("codex adapter: usage unavailable: exact thread.started ID was not captured", file=sys.stderr)
    elif not usage:
        print(f"codex adapter: usage unavailable for session {session}", file=sys.stderr)
    payload = {
        "agent": "codex",
        "session_id": session,
        "session_file": None,
        "model": model or None,
        "usage": usage,
        "tokens_complete": bool(usage),
        "cost_complete": cost is not None,
        "total_cost_usd": cost,
        "cost_basis": "openai-standard-api" if cost is not None else None,
        "pricing_version": version,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
