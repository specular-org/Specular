"""Authorize PR checks and feedback in a read-only job that checks out no PR code."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from specular import ci_config

COMMAND = "/specular run"
WRITE_ACCESS = frozenset({"admin", "maintain", "write"})

# Reads one API path and returns the response body; raises OSError (urllib's HTTP errors) on failure.
Get = Callable[[str, bool], bytes]


@dataclass(frozen=True)
class Request:
    head: str
    branch: str
    requested_by: str
    # Only a dismissal must match a specific target commit, not just the branch.
    feedback_base: str | None = None


def dismissal(line: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"/specular ignore (BUG-[0-9a-f]{16}) +([^\x00]{1,1000})", line)
    if not match or not match[2].strip():
        return None
    return match[1], match[2].strip()


def command(body: str) -> str | None:
    """The comment's first line when it is a `/specular` command, or None."""
    lines = body.strip().splitlines()
    first = lines[0].strip() if lines else ""
    return first if first == "/specular" or first.startswith("/specular ") else None


def has_write_access(get: Get, repository: str, user: str) -> bool:
    """True only when GitHub says the user may write; any error or other answer means no."""
    try:
        answer = json.loads(get(f"repos/{repository}/collaborators/{urllib.parse.quote(user)}/permission", False))
    except (OSError, ValueError):
        return False
    return isinstance(answer, dict) and answer.get("permission") in WRITE_ACCESS


def authorize(payload: dict[str, Any], repository: str, branch: str, get: Get) -> Request | str:
    """The check that the comment asks for, or why it starts none."""
    issue = payload.get("issue")
    comment = payload.get("comment")
    if payload.get("action") != "created" or not isinstance(issue, dict) or not isinstance(comment, dict):
        return "not a new comment"
    if not isinstance(issue.get("pull_request"), dict):
        return "not a PR comment"
    line = command(str(comment.get("body") or ""))
    if line is None:
        return "not a /specular command"
    feedback = dismissal(line)
    if line.startswith("/specular ignore") and not feedback:
        return "use /specular ignore BUG-<id> <reason> on the first line"
    if line != COMMAND and not feedback:
        return f"unknown command: {line}"
    number = issue.get("number")
    user = (comment.get("user") or {}).get("login")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0 or not isinstance(user, str):
        return "the comment has no PR number or author"
    pr = json.loads(get(f"repos/{repository}/pulls/{number}", False))
    if pr.get("state") != "open":
        return f"PR {number} is {'merged' if pr.get('merged') else 'closed'}"
    head, base = pr.get("head") or {}, pr.get("base") or {}
    target, sha = base.get("ref"), head.get("sha")
    if not isinstance(target, str) or not isinstance(sha, str):
        raise ValueError(f"PR {number} has no head commit or target branch")
    # Comment events cannot be filtered by branch, and the CI directory models one branch.
    if target != branch:
        return f"PR targets {target}, not {branch}"
    if feedback:
        if not isinstance(base.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", base["sha"]):
            return "the PR has no target commit"
    else:
        reason = _manual_only(get, repository, branch)
        if reason:
            return reason
    if not has_write_access(get, repository, user):
        return f"@{user} has no write access"
    if (head.get("repo") or {}).get("full_name") != repository:
        return "PRs from forks are not checked"
    return Request(sha, branch, user, base["sha"] if feedback else None)


def _manual_only(get: Get, repository: str, branch: str) -> str | None:
    try:
        text = get(f"repos/{repository}/contents/{ci_config.FILE}?ref={urllib.parse.quote(branch)}", True).decode()
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise ValueError(f"cannot read {ci_config.FILE} on {branch}: {error}") from None
        return "manual commands are off"  # Without the file, checks run as with `mode: auto`.
    except OSError as error:
        raise ValueError(f"cannot read {ci_config.FILE} on {branch}: {error}") from None
    if ci_config.parse(text).mode != "manual":
        return "manual commands are off"
    return None


def github_get(token: str) -> Get:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    def get(path: str, raw: bool) -> bytes:
        request = urllib.request.Request(
            f"{api}/{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body: bytes = response.read()
            return body

    return get
