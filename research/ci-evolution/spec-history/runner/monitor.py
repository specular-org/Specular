#!/usr/bin/env python3
"""Summarize a running or finished agent session from its activity.jsonl.

    python3 monitor.py <log_dir> [--since N] [--errors]

Prints elapsed time, cost, tool-call counts, skill and reference reads, accesses to
/work/history, and every tool result flagged as an error (or looking like a tool failure),
so tool errors, unavailable tools and skill conflicts are noticed while the run is live.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
from datetime import datetime
from pathlib import Path

FAILURE = re.compile(r"command not found|No such file or directory|Permission denied|Traceback|"
                     r"MCP error|not connected|timed out|Read-only file system|ModuleNotFoundError|"
                     r"unknown (command|option)|usage: specular", re.I)


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(text_of(c.get("text") or c.get("content") or "") for c in content if isinstance(c, dict))
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("log_dir", type=Path)
    ap.add_argument("--since", type=int, default=0, help="only report errors after this event index")
    ap.add_argument("--errors", action="store_true", help="print full error texts")
    args = ap.parse_args()

    events = [json.loads(l) for l in (args.log_dir / "activity.jsonl").open() if l.strip()]
    calls: dict[str, dict] = {}
    counts: collections.Counter = collections.Counter()
    reads, history, errors, suspicious = [], [], [], []
    first = last = None
    cost = None
    for i, e in enumerate(events):
        ts = e.get("timestamp")
        if ts:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            first = first or t
            last = t
        if e.get("type") == "result":
            cost = e.get("total_cost_usd")
        msg = e.get("message") or {}
        for c in msg.get("content") or [] if isinstance(msg.get("content"), list) else []:
            if c.get("type") == "tool_use":
                name, inp = c["name"], c.get("input") or {}
                calls[c["id"]] = {"name": name, "input": inp, "i": i}
                counts[name] += 1
                blob = json.dumps(inp)
                if name == "Read" and ("skills" in blob or "references" in blob):
                    reads.append(inp.get("file_path"))
                elif name == "Bash" and "skills" in inp.get("command", ""):
                    reads.append("$ " + inp["command"][:150])
                if "/work/history" in blob or "history/" in blob and name == "Bash":
                    history.append((i, name, (inp.get("command") or inp.get("file_path") or blob)[:200]))
            elif c.get("type") == "tool_result":
                call = calls.get(c.get("tool_use_id"), {"name": "?", "input": {}})
                body = text_of(c.get("content"))
                if i < args.since:
                    continue
                if c.get("is_error"):
                    errors.append((i, call["name"], json.dumps(call["input"])[:200], body[:600]))
                elif FAILURE.search(body):
                    suspicious.append((i, call["name"], json.dumps(call["input"])[:160],
                                       FAILURE.search(body).group(0)))
    span = (last - first).total_seconds() / 60 if first and last else 0
    print(f"events {len(events)}  elapsed {span:.0f} min  cost {cost}")
    print("tools:", ", ".join(f"{k}={v}" for k, v in counts.most_common()))
    print(f"skill/reference reads ({len(reads)}):")
    for r in reads:
        print("  ", r)
    print(f"/work/history accesses ({len(history)}):")
    for h in history:
        print("  ", h)
    print(f"tool errors ({len(errors)}):")
    for i, n, inp, body in errors:
        print(f"  [{i}] {n} {inp}\n      -> {body if args.errors else body[:200]!r}")
    print(f"suspicious results ({len(suspicious)}):")
    for s in suspicious:
        print("  ", s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
