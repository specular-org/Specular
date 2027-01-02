"""Compare the inputs of a completed check. Never publish a new verdict."""

import time

import bug_records
from attribution_git import rank
from attribution_runner import invoke

_REASONS = {
    "same": "The target showed the same symptom for this input. The underlying cause may differ.",
    "passed": "The target reached the trigger and passed for this input. The introducing change is unverified.",
    "missed": "The target did not reach the trigger. A passing test does not rule out this bug.",
    "nearby": "The original input missed the trigger. Another input showed the same symptom on the target.",
    "different": "The target failed differently.",
    "absent": "The feature was absent on the target.",
    "unavailable": "The test could not run on the target.",
    "unknown": "No comparable observation on the target.",
}


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and bool(value.strip())


def _witness(bug):
    data = bug.get("witness")
    if not isinstance(data, dict) or not all(_text(data.get(k)) for k in ("trigger", "context", "expected", "actual")):
        return None
    if data["actual"] == data["expected"]:
        return None
    witness = {k: data[k] for k in ("trigger", "context", "expected", "actual", "file", "symbol") if _text(data.get(k))}
    if "file" in witness and any(p in ("", ".", "..") or "\0" in p for p in witness["file"].split("/")):
        del witness["file"]
    return witness


def _previous(bug, w):
    """A passing exit code is not evidence that the same event took place."""
    before = bug["witness"].get("before")
    old = bug["test"]["old"]
    if before == "absent" and old == "absent":
        return "absent"
    if before == "unavailable" and old == "unknown":
        return "unavailable"
    if not isinstance(before, dict) or old == "absent":
        return "unknown"
    if before.get("reached") is False:
        return "missed" if old != "reproduced" else "unknown"
    if before.get("reached") is not True or not _text(before.get("actual")):
        return "unknown"
    if before["actual"] == w["actual"]:
        return "same" if old == "reproduced" else "unknown"
    if before["actual"] == w["expected"]:
        return "passed" if old == "pass" else "unknown"
    return "different" if old != "pass" else "unknown"


def _observation(request, reply):
    w = request["witness"]
    status = reply.get("outcome")
    no_run = status in ("absent", "unavailable")
    reached = reply.get("reached")
    if (
        not _text(status)
        or status not in _REASONS
        or status == "nearby"
        or (status in ("same", "passed", "different") and reached is not True)
        or (status == "missed" and reached is not False)
        or ((no_run or status == "unknown") and reached is not None)
        or (no_run and reply.get("actual"))
        or reply.get("target") != request["target"]
        or reply.get("key") != request["key"]
        or any(
            k in reply and reply[k] != request[k]
            for k in ("revision", "base", "attempt", "check", "run_id", "pr", "nearby")
        )
        or not _text(reply.get("input"))
        or (not no_run and not all(_text(reply.get(k)) for k in ("build", "actual")))
        or any(reply.get(k) != w[k] for k in ("context", "trigger", "expected"))
        or (status == "same" and reply["actual"] != w["actual"])
        or (status == "passed" and reply["actual"] != w["expected"])
        or (status == "different" and reply["actual"] in (w["actual"], w["expected"]))
    ):
        raise ValueError("Replay evidence did not match the requested comparison.")
    if request["nearby"]:
        if reply["input"] == request["input"] or reply.get("build") != request["build"]:
            raise ValueError("Expected another input on the same target build.")
    elif request["input"] != reply["input"]:
        raise ValueError("Replay used the wrong input.")
    result = {key: reply[key] for key in ("input", "build", "outcome", "actual") if _text(reply.get(key))}
    if isinstance(reached, bool):
        result["reached"] = reached
    return result


def _compare(request, bug, replay, deadline):
    w = request["witness"]
    result = {"id": bug["id"], "input": request["input"], "outcome": "unknown"}
    if not w:
        return dict(result, reason="Missing trigger, context or failure evidence.")
    result["witness"] = w
    result["baseline"] = {"old": bug["test"]["old"], "before": bug["witness"].get("before", "unknown")}
    if request["base"] != request["target"]:
        result["reason"] = "Old source is not the PR target. The target was not verified."
    else:
        result.update(outcome=_previous(bug, w), source="report")

    if replay and result["outcome"] in ("unknown", "missed", "unavailable"):
        try:
            primary = _observation(request, invoke(replay, request, deadline))
            result.update(outcome=primary["outcome"], source="replay", replay=primary)
            result.pop("reason", None)
            if primary["outcome"] == "missed":
                second = dict(request, nearby=True, build=primary["build"])
                nearby = _observation(second, invoke(replay, second, deadline))
                result["nearby"] = nearby
                if nearby["outcome"] == "same":
                    result["outcome"] = "nearby"
        except ValueError as error:
            result["replay_error"] = str(error)
    result.setdefault("reason", _REASONS[result["outcome"]])
    return result


def compare(run, state, args):
    ci = state.get("ci")
    if not ci or state.get("status") not in ("completed", "needs_review"):
        raise ValueError("Expected a finished run with CI history")
    if not {"base", "revision", "pr", "pr_base", "attempt", "check", "directory"} <= ci.keys():
        raise ValueError("Missing CI check identity. Use a current, finished run.")
    if not 1 <= args.budget_seconds <= 3600:
        raise ValueError("Expected a budget of 1 to 3600 seconds")
    for tool in (args.replay, args.investigate):
        if tool and (
            not tool.is_absolute()
            or tool.resolve().is_relative_to(run)
            or (args.repo and tool.resolve().is_relative_to(args.repo.resolve()))
        ):
            raise ValueError("Choose an absolute trusted helper outside the run and source repository")
    target = ci["pr_base"] or ci["base"]
    identity = {key: ci[key] for key in ("attempt", "check", "base", "revision", "pr")}
    identity.update(run_id=run.name, target=target)
    inputs = bug_records.current_inputs(run, ci)
    deadline = time.monotonic() + args.budget_seconds
    results = []
    pending = []
    for bug in inputs:
        request = dict(
            identity, key=bug["key"], input=bug["test"]["name"], witness=_witness(bug), kind="replay", nearby=False
        )
        # Never truncate an identifier: the reply must match the exact request.
        can_send = all(_text(v) for v in request.values() if isinstance(v, str))
        row = _compare(request, bug, args.replay if can_send else None, deadline)
        results.append(row)
        if not can_send:
            row["skipped"] = "Identifier too long for helper."
            continue
        pending.append((bug, request, row))
    # Spend the shared budget on direct comparisons before any optional investigation.
    for bug, request, row in pending:
        if args.repo and request["witness"] and time.monotonic() < deadline:
            # Don't exclude skipped commits unless the observation warrants it.
            start = target if row["outcome"] == "passed" else ci["base"]
            end = target if row["outcome"] == "same" else ci["revision"]
            row["search"] = {"after": start, "through": end}
            row["candidate_commits"] = rank(
                args.repo, start, end, dict(bug, witness=request["witness"]), deadline=deadline
            )
    for bug, request, row in pending:
        if args.investigate and row["outcome"] not in ("same", "passed", "nearby"):
            try:
                advice = invoke(
                    args.investigate,
                    dict(
                        request,
                        kind="investigate",
                        comparison=row,
                        title=bug["title"][:1024],
                        detail=bug["detail"][:1024],
                    ),
                    deadline,
                )
                if not _text(advice.get("note")):
                    raise ValueError("Expected a short review note.")
                row["note"] = advice["note"]
            except ValueError as error:
                row["review_error"] = str(error)
            break  # Never buy one investigation per finding.
    return dict(identity, comparisons=results)
