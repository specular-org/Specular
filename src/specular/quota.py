"""Shared quota gating and reactive rate-limit backoff."""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import signal
import subprocess
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from specular.adapters.utils.claude_command import ENV as CLAUDE_COMMAND_ENV
from specular.adapters.utils.claude_command import runs_claude_code
from specular.adapters.utils.switches import on as switch_on

RATE_LIMIT_RC = 75
RATE_LIMIT_RETRIES = 2
QUOTA_POLL_FALLBACK_SECONDS = 600.0
RATE_LIMIT_FALLBACK_SECONDS = 3600.0


# Windows up to a day long use the short-window threshold (e.g. Claude's
# five-hour window); longer ones use the long-window threshold (e.g. Claude's
# seven-day window or a monthly billing cycle).
SHORT_WINDOW_MAX_MINUTES = 24 * 60
# A reset further away than this is reported instead of waited for.
MAX_QUOTA_WAIT_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    used_percent: float
    window_minutes: int | None = None
    resets_at: str = ""  # ISO 8601, or "" when the provider gives none


@dataclass(frozen=True)
class QuotaStatus:
    """One usage query. ``error`` is "unavailable", "fetch" or "parse" when
    the windows could not be read; ``raw`` keeps the provider's output."""

    windows: tuple[QuotaWindow, ...] = ()
    error: str = ""
    raw: bytes = b""


@dataclass(frozen=True)
class QuotaQuery:
    usage_script: Path  # Claude's usage.sh
    claude_alias: str = "claude"
    model: str | None = None  # the model about to run, when known


QuotaCheck = Callable[[QuotaQuery], QuotaStatus]


def over_windows(status: QuotaStatus, short: str, long: str) -> list[tuple[QuotaWindow, str]]:
    """Windows above their threshold, each with the threshold it exceeded."""
    over: list[tuple[QuotaWindow, str]] = []
    for window in status.windows:
        is_short = window.window_minutes is not None and window.window_minutes <= SHORT_WINDOW_MAX_MINUTES
        threshold = short if is_short else long
        if window.used_percent > float(threshold):
            over.append((window, threshold))
    return over


def describe(window: QuotaWindow, threshold: str) -> str:
    return f"{window.name}={window.used_percent}% (limit {threshold}%) resets_at={window.resets_at}"


_CLAUDE_WINDOWS = (
    ("5h", "five_hour", 5 * 60),
    ("7d", "seven_day", 7 * 24 * 60),
    ("7d_opus", "seven_day_opus", 7 * 24 * 60),
    ("7d_sonnet", "seven_day_sonnet", 7 * 24 * 60),
)


def claude_windows(usage_json: str) -> tuple[QuotaWindow, ...] | None:
    """Windows from usage.sh's JSON, or None on bad input."""
    try:
        payload = json.loads(usage_json)
        windows: list[QuotaWindow] = []
        for label, key, minutes in _CLAUDE_WINDOWS:
            window = payload.get(key) or {}
            utilization = window.get("utilization", 0) or 0
            resets_at = window.get("resets_at") or ""
            if not isinstance(utilization, (int, float)) or not isinstance(resets_at, str):
                return None
            windows.append(QuotaWindow(label, utilization, minutes, resets_at))
        return tuple(windows)
    except Exception:
        return None


def quota_check(usage_json: str, short: str, long: str) -> str | None:
    """Return ``ok``, the first over-limit window, or None on bad input."""
    windows = claude_windows(usage_json)
    if windows is None:
        return None
    try:
        over = over_windows(QuotaStatus(windows=windows), short, long)
    except ValueError:
        return None
    return describe(*over[0]) if over else "ok"


def claude_quota(query: QuotaQuery) -> QuotaStatus:
    """Claude Code's subscription windows, read through usage.sh."""
    script = Path(query.usage_script).absolute()
    if not script.is_file():
        return QuotaStatus(error="unavailable")
    env = dict(os.environ)
    env["CLAUDE_ALIAS"] = query.claude_alias
    try:
        # Run from Specular's own directory, never the caller's, which can be the audited repository.
        result = subprocess.run(["bash", str(script)], env=env, capture_output=True, cwd=script.parent)
    except OSError:
        return QuotaStatus(error="fetch")
    if result.returncode != 0:
        return QuotaStatus(error="fetch", raw=result.stdout)
    try:
        windows = claude_windows(result.stdout.decode())
    except UnicodeDecodeError:
        windows = None
    if windows is None:
        return QuotaStatus(error="parse", raw=result.stdout)
    return QuotaStatus(windows=windows, raw=result.stdout)


# Cursor's plan usage, read the way the CLI's interactive /usage reads it.
# The endpoint is undocumented: any failure leaves the check "unknown".
CURSOR_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
CURSOR_USAGE_TIMEOUT_SECONDS = 10.0


def _cursor_auth_file() -> Path:
    return Path.home() / ".config" / "cursor" / "auth.json"  # written by `cursor-agent login`


def cursor_windows(body: bytes, model: str | None) -> tuple[QuotaWindow, ...] | None:
    """The billing-cycle window of the pool *model* draws from, or None on bad input.

    Cursor plans have two pools: models listed in autoBucketModels (Auto,
    Composer, Grok, ...) use the auto pool, other named models the API pool.
    The percent fields are the gauge; the dollar fields can read as spent
    while the plan still works.
    """
    try:
        payload = json.loads(body)
        start = int(payload["billingCycleStart"])
        end = int(payload["billingCycleEnd"])
        selected = model or os.environ.get("CURSOR_MODEL") or "default"
        if selected == "auto":
            selected = "default"
        pool = "auto" if selected in payload.get("autoBucketModels", []) else "api"
        used = payload["planUsage"][f"{pool}PercentUsed"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(used, bool) or not isinstance(used, (int, float)) or end <= start:
        return None
    resets_at = datetime.fromtimestamp(end / 1000, timezone.utc).isoformat()
    return (QuotaWindow(f"cursor-{pool}", round(used, 1), (end - start) // 60_000, resets_at),)


def cursor_quota(query: QuotaQuery) -> QuotaStatus:
    """Cursor plan usage for the account `cursor-agent` is logged into."""
    if os.environ.get("CURSOR_API_KEY") or os.environ.get("CURSOR_CONFIG_DIR"):
        return QuotaStatus(error="unavailable")  # the run may use another account than the stored login
    try:
        token = json.loads(_cursor_auth_file().read_text())["accessToken"]
    except (OSError, ValueError, KeyError, TypeError):
        return QuotaStatus(error="unavailable")
    if not isinstance(token, str) or not token:
        return QuotaStatus(error="unavailable")
    request = urllib.request.Request(
        CURSOR_USAGE_URL, data=b"{}", method="POST", headers={"Content-Type": "application/json"}
    )
    request.add_unredirected_header("Authorization", f"Bearer {token}")  # not forwarded on a redirect
    try:
        with urllib.request.urlopen(request, timeout=CURSOR_USAGE_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except (OSError, ValueError):  # urllib.error.URLError and HTTPError are OSErrors
        return QuotaStatus(error="fetch")
    windows = cursor_windows(raw, query.model)
    if windows is None:
        return QuotaStatus(error="parse", raw=raw)
    return QuotaStatus(windows=windows, raw=raw)


# Copilot's account quota, read from the CLI itself. `copilot --headless --stdio`
# serves the JSON-RPC protocol of GitHub's Copilot SDK. For the login the CLI
# runs with, account.getQuota returns the quota snapshots (cached by the CLI for
# a few minutes) and account.getCurrentAuth GitHub's Copilot user response,
# which has the reset times; neither makes a model call. The protocol is
# experimental and the response undocumented, so the check is opt-in and any
# failure leaves it "unknown".
COPILOT_QUOTA_COMMAND = ("copilot", "--headless", "--no-auto-update", "--stdio")
COPILOT_QUOTA_TIMEOUT_SECONDS = 30.0
COPILOT_QUOTA_STOP_SECONDS = 5.0  # for the CLI to exit before its process group is killed
_COPILOT_IGNORED_SNAPSHOTS = {"completions"}  # editor code completions, not used by the CLI


def copilot_windows(body: bytes) -> tuple[QuotaWindow, ...] | None:
    """Windows of the Copilot check's output, or None on bad input.

    *body* has account.getQuota's quotaSnapshots and, under "resets", the
    reset times from the user response. Each limited snapshot, such as
    premium_interactions, becomes a window copilot-<snapshot> of the share
    used. Unlimited snapshots, ones that allow paid overage, where work goes on
    past the limit, and ones the plan does not include (no entitlement, which
    reads as 0% remaining but is not used up) are left out. A snapshot without
    its own reset time resets with the plan.
    """
    try:
        payload = json.loads(body)
        snapshots = payload["quotaSnapshots"]
        resets = payload["resets"]
        plan_reset = resets["quota_reset_date_utc"] or ""
        if plan_reset:
            plan_reset = datetime.fromisoformat(plan_reset.replace("Z", "+00:00")).isoformat()
        windows: list[QuotaWindow] = []
        for name, snapshot in snapshots.items():
            if snapshot is None or name in _COPILOT_IGNORED_SNAPSHOTS:
                continue
            if (
                snapshot.get("isUnlimitedEntitlement") is True
                or snapshot.get("overageAllowedWithExhaustedQuota") is True
            ):
                continue
            entitlement = snapshot.get("entitlementRequests")
            if entitlement == 0 and not isinstance(entitlement, bool):
                continue
            remaining = snapshot["remainingPercentage"]
            reset_at = resets["quota_reset_at"].get(name) or 0
            for number in (remaining, reset_at):
                if isinstance(number, bool) or not isinstance(number, (int, float)):
                    return None
            if not 0 <= remaining <= 100:
                return None
            resets_at = datetime.fromtimestamp(reset_at, timezone.utc).isoformat() if reset_at > 0 else plan_reset
            windows.append(QuotaWindow(f"copilot-{name}", round(100 - remaining, 1), None, resets_at))
        return tuple(windows)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        return None


def _rpc_request(request_id: int, method: str) -> bytes:
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}}).encode()
    return b"Content-Length: %d\r\n\r\n%s" % (len(body), body)


def _rpc_message(buffer: bytes) -> tuple[dict[str, Any] | None, bytes]:
    """The first complete Content-Length framed message in *buffer*, and the rest."""
    header, separator, rest = buffer.partition(b"\r\n\r\n")
    if not separator:
        return None, buffer
    lengths = [line.split(b":", 1)[1] for line in header.split(b"\r\n") if line.lower().startswith(b"content-length:")]
    length = int(lengths[0])  # ValueError or IndexError on a bad header
    if len(rest) < length:
        return None, buffer
    message = json.loads(rest[:length])
    if not isinstance(message, dict):
        raise ValueError("not a JSON-RPC message")
    return message, rest[length:]


def _copilot_replies(*methods: str) -> list[dict[str, Any]]:
    """The CLI's replies to *methods*, sent after the connect handshake.

    Raises OSError when the CLI cannot be run or does not answer in time, and
    ValueError or IndexError on a malformed reply.
    """
    process = subprocess.Popen(
        COPILOT_QUOTA_COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # `copilot` is a loader that starts the runtime; stop both
    )
    assert process.stdin is not None and process.stdout is not None
    replies: dict[object, dict[str, Any]] = {}
    wanted = range(2, len(methods) + 2)
    try:
        process.stdin.write(b"".join(_rpc_request(i, m) for i, m in enumerate(("connect", *methods), 1)))
        process.stdin.flush()
        deadline = time.monotonic() + COPILOT_QUOTA_TIMEOUT_SECONDS
        buffer = b""
        while not all(i in replies for i in wanted):
            message, buffer = _rpc_message(buffer)
            if message is not None:
                replies[message.get("id")] = message
                continue
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                raise TimeoutError("copilot did not answer")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise ConnectionError("copilot exited without answering")
            buffer += chunk
    finally:
        # The CLI exits on end of input and then removes its in-use markers
        # from Copilot's package cache, which a kill would leave behind.
        with contextlib.suppress(OSError):
            process.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(COPILOT_QUOTA_STOP_SECONDS)
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()
    return [replies[i] for i in wanted]


def _copilot_other_provider() -> bool:
    """Whether Copilot runs a model of another provider, which GitHub's quota does not cover."""
    offline = os.environ.get("COPILOT_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on", "y"}
    return offline or bool(os.environ.get("COPILOT_PROVIDER_BASE_URL"))


def copilot_quota(query: QuotaQuery) -> QuotaStatus:
    """Copilot quota for the account the Copilot CLI is logged into."""
    if _copilot_other_provider():
        return QuotaStatus(error="unavailable")
    try:
        quota_reply, auth_reply = _copilot_replies("account.getQuota", "account.getCurrentAuth")
    except FileNotFoundError:
        return QuotaStatus(error="unavailable")  # Copilot CLI not installed
    except (OSError, ValueError, IndexError):
        return QuotaStatus(error="fetch")
    auth = auth_reply.get("result")
    if isinstance(auth, dict) and auth.get("authInfo") is None:
        return QuotaStatus(error="unavailable")  # not logged in
    if not isinstance(auth, dict) or "result" not in quota_reply:
        return QuotaStatus(error="fetch")  # an error reply
    try:
        user = auth["authInfo"]["copilotUser"]
        if user is None:
            return QuotaStatus(error="unavailable")  # a login without Copilot
        # The quota and reset fields only, not the login.
        payload = {
            "quotaSnapshots": quota_reply["result"]["quotaSnapshots"],
            "resets": {
                "quota_reset_date_utc": user.get("quota_reset_date_utc"),
                "quota_reset_at": {
                    name: snapshot.get("quota_reset_at")
                    for name, snapshot in (user.get("quota_snapshots") or {}).items()
                    if isinstance(snapshot, dict)
                },
            },
        }
    except (KeyError, TypeError, AttributeError):
        return QuotaStatus(error="parse")
    raw = json.dumps(payload).encode()
    windows = copilot_windows(raw)
    if windows is None:
        return QuotaStatus(error="parse", raw=raw)
    return QuotaStatus(windows=windows, raw=raw)


# Antigravity CLI's quota, read with print mode's read-only /usage command
# (agy 1.1.11+), which starts no agent turn, spends no quota and leaves no
# conversation behind. It takes several seconds, mostly agy's own sign-in.
AGY_USAGE_COMMAND = ("agy", "-p", "/usage", "--output-format", "json")
AGY_USAGE_TIMEOUT_SECONDS = 60.0
AGY_GROUP_MODELS_PREFIX = "Models within this group:"
_AGY_WINDOW_MINUTES = {"weekly": 7 * 24 * 60}  # other window names count as long windows


def _agy_slug(name: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in name.lower()).split())


def _agy_reset_time(value: str) -> str:
    """*value* as ISO 8601 that Python 3.10 can parse: it takes only 3 or 6
    fractional digits, so other counts are padded or cut to 6. Raises
    ValueError when *value* is not a timestamp."""
    if not value:
        return ""
    text = value.replace("Z", "+00:00")
    text = re.sub(r"\.(\d+)", lambda match: "." + (match.group(1) + "000000")[:6], text, count=1)
    return datetime.fromisoformat(text).isoformat()


def _agy_group_match(group: dict[str, object], model: str) -> int:
    """How specifically *group* lists *model*: the length of the longest name
    it lists that *model* is or extends, 0 when none. Its description names
    display names ("Gemini 4 Hydrogen") and runs name slugs
    ("gemini-4-hydrogen-high")."""
    description = group.get("description")
    if not isinstance(description, str) or not description.startswith(AGY_GROUP_MODELS_PREFIX):
        return 0
    slug = _agy_slug(model)
    best = 0
    for name in description[len(AGY_GROUP_MODELS_PREFIX) :].split(","):
        prefix = _agy_slug(name)
        if prefix and (slug == prefix or slug.startswith(prefix + "-")):
            best = max(best, len(prefix))
    return best


def agy_windows(body: bytes, model: str | None) -> tuple[QuotaWindow, ...] | None:
    """The windows of the quota group *model* draws from, or None on bad input.

    Models in a group share its buckets. With one group, it applies whatever
    the model; with several, the group that lists the model most specifically,
    and () when the model is unknown or no group lists it.
    """
    try:
        payload = json.loads(body)
        if payload["command"]["name"] != "usage":
            return None
        groups = payload["command"]["data"]["groups"]
        if not isinstance(groups, list) or not all(isinstance(group, dict) for group in groups):
            return None
        selected = model or os.environ.get("AGY_MODEL")
        if len(groups) != 1:
            # The most specific name wins: "gemini-3-pro-image" draws from the
            # group listing "Gemini 3 Pro Image", not one listing "Gemini 3 Pro".
            matches = [_agy_group_match(group, selected) if selected else 0 for group in groups]
            best = max(matches, default=0)
            groups = [group for group, match in zip(groups, matches, strict=True) if best and match == best]
        windows: list[QuotaWindow] = []
        for group in groups:
            for bucket in group["buckets"]:
                # A pointer in agy, so a missing value is unknown, not zero.
                remaining = bucket["remaining_fraction"]
                window = bucket.get("window") or ""
                name = bucket.get("id") or window
                resets_at = bucket.get("reset_time") or ""
                if (
                    isinstance(remaining, bool)
                    or not isinstance(remaining, (int, float))
                    or not 0 <= remaining <= 1
                    or not all(isinstance(value, str) for value in (window, name, resets_at))
                ):
                    return None
                used = round((1 - remaining) * 100, 1)
                windows.append(
                    QuotaWindow(f"agy-{name}", used, _AGY_WINDOW_MINUTES.get(window), _agy_reset_time(resets_at))
                )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return tuple(windows)


def agy_quota(query: QuotaQuery) -> QuotaStatus:
    """Antigravity quota of the account agy is signed into."""
    try:
        result = subprocess.run(
            AGY_USAGE_COMMAND, stdin=subprocess.DEVNULL, capture_output=True, timeout=AGY_USAGE_TIMEOUT_SECONDS
        )
    except FileNotFoundError:
        return QuotaStatus(error="unavailable")
    except (OSError, subprocess.TimeoutExpired):
        return QuotaStatus(error="fetch")
    if result.returncode == 2:
        # agy exits 2 when its sign-in has no account quota, as with GEMINI_API_KEY.
        return QuotaStatus(error="unavailable", raw=result.stdout)
    if result.returncode != 0:
        return QuotaStatus(error="fetch", raw=result.stdout)
    windows = agy_windows(result.stdout, query.model)
    if windows is None:
        return QuotaStatus(error="parse", raw=result.stdout)
    if not windows:
        return QuotaStatus(error="unavailable", raw=result.stdout)  # no quota known for this model
    return QuotaStatus(windows=windows, raw=result.stdout)


# Agents whose usage can be read before work starts and after a rate limit.
QUOTA_CHECKS: dict[str, QuotaCheck] = {
    "claude-code": claude_quota,
    "cursor-cli": cursor_quota,
    "agy": agy_quota,
    "copilot-cli": copilot_quota,
}

# Checks whose answer depends on the model about to run. The others are asked
# once however many models a task runs.
MODEL_DEPENDENT_CHECKS = {"cursor-cli", "agy"}

# The other agents, with what their providers offer for a future check. They
# start without a check and rely on their adapters reporting a rate limit
# (exit 75); after one, the pipeline sleeps RATE_LIMIT_FALLBACK_SECONDS.
NO_QUOTA_CHECK = {
    "codex": "codex app-server reports ChatGPT-plan limits (account/rateLimits/read), not wired up yet",
    "opencode": "usage depends on the provider OpenCode is configured with",
    "kiro-cli": "Kiro reports credits per run, but no account usage query is wired up",
    "pi": "pi has no usage query",
}


# Checks that run only when their environment variable is set. Cursor's reads
# an undocumented endpoint, Copilot's an experimental protocol.
OPT_IN_CHECKS = {"cursor-cli": "SPECULAR_CURSOR_QUOTA", "copilot-cli": "SPECULAR_COPILOT_QUOTA"}


def check_for_agent(agent: str) -> QuotaCheck | None:
    if agent == "claude-code" and not runs_claude_code():
        return None
    flag = OPT_IN_CHECKS.get(agent)
    if flag and not switch_on(flag):
        return None
    return QUOTA_CHECKS.get(agent)


def no_check_reason(agent: str) -> str:
    if agent == "claude-code" and not runs_claude_code():
        return f"{CLAUDE_COMMAND_ENV} names another CLI"
    if agent in OPT_IN_CHECKS:
        return f"off unless {OPT_IN_CHECKS[agent]}=on"
    return NO_QUOTA_CHECK.get(agent, "no usage query is known for this agent")


def _epoch(timestamp: str) -> int:
    try:
        return int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _sleep_fallback(
    *,
    reason: str,
    fallback_seconds: float,
    sleep_fn: Callable[[float], object],
    log_fn: Callable[[str], object],
) -> None:
    seconds = max(0.0, fallback_seconds)
    log_fn(f"{reason}; sleeping {seconds:g}s after rate limit")
    sleep_fn(seconds)


def wait_for_quota(
    *,
    usage_script: str | Path,
    q5: str,
    q7: str,
    max_waits: str,
    claude_alias: str,
    sleep_fn: Callable[[float], object] = time.sleep,
    log_fn: Callable[[str], object] = print,
    reactive: bool = False,
    fallback_seconds: float | None = None,
    agent: str = "claude-code",
    model: str | None = None,
) -> int:
    """Wait for quota availability of *agent*. q5 and q7 are the short- and
    long-window thresholds (named after Claude's 5-hour and 7-day windows).

    Preflight calls are fail-open when usage cannot be inspected. Reactive
    calls follow an adapter's exit 75 and therefore always sleep at least once,
    even when the usage endpoint is unavailable or has not caught up yet.
    An agent without a check in QUOTA_CHECKS is not gated before work; after a
    rate limit it sleeps the fallback.
    """
    waits = 0
    if fallback_seconds is None:
        fallback_seconds = RATE_LIMIT_FALLBACK_SECONDS if reactive else QUOTA_POLL_FALLBACK_SECONDS

    check = check_for_agent(agent)
    if check is None:
        if reactive:
            _sleep_fallback(
                reason=f"No quota reset endpoint for {agent} ({no_check_reason(agent)})",
                fallback_seconds=fallback_seconds,
                sleep_fn=sleep_fn,
                log_fn=log_fn,
            )
        return 0
    query = QuotaQuery(usage_script=Path(usage_script), claude_alias=claude_alias, model=model)

    while True:
        try:
            status = check(query)
        except Exception:  # a failing check must not stop the run
            status = QuotaStatus(error="fetch")
        if status.error == "unavailable":
            if reactive and waits == 0:
                _sleep_fallback(
                    reason="WARN: usage fetch failed",
                    fallback_seconds=fallback_seconds,
                    sleep_fn=sleep_fn,
                    log_fn=log_fn,
                )
            return 0

        if status.error == "fetch":
            if reactive and waits == 0:
                _sleep_fallback(
                    reason="WARN: usage fetch failed",
                    fallback_seconds=fallback_seconds,
                    sleep_fn=sleep_fn,
                    log_fn=log_fn,
                )
            else:
                log_fn("WARN: usage fetch failed, proceeding")
            return 0

        try:
            over = over_windows(status, q5, q7) if not status.error else None
        except ValueError:
            over = None
        if over is None:
            if reactive and waits == 0:
                _sleep_fallback(
                    reason="WARN: usage parse failed",
                    fallback_seconds=fallback_seconds,
                    sleep_fn=sleep_fn,
                    log_fn=log_fn,
                )
            else:
                log_fn("WARN: usage parse failed, proceeding")
            return 0

        if not over:
            if reactive and waits == 0:
                _sleep_fallback(
                    reason="Quota API is below the configured thresholds",
                    fallback_seconds=fallback_seconds,
                    sleep_fn=sleep_fn,
                    log_fn=log_fn,
                )
            return 0

        waits += 1
        wait_limit = int(max_waits)
        # A reactive call must honor the adapter's rate-limit signal with at
        # least one wait, even if QUOTA_MAX_WAITS was configured as zero.
        effective_limit = max(wait_limit, 1) if reactive else wait_limit
        if waits > effective_limit:
            log_fn(f"ERROR: quota still over limit after {max_waits} waits, aborting")
            raise SystemExit(1)

        window, threshold = over[0]
        check_text = describe(window, threshold)
        reset_at = window.resets_at
        sleep_seconds: float
        if reset_at:
            sleep_seconds = _epoch(reset_at) - int(time.time()) + 120
            if sleep_seconds < 60:
                sleep_seconds = 60
        else:
            sleep_seconds = fallback_seconds
        if sleep_seconds > MAX_QUOTA_WAIT_SECONDS:
            log_fn(
                f"ERROR: {agent} is over quota: {check_text}; the reset is {sleep_seconds / 86400:.1f} days away, "
                "past the 7-day wait limit, so not waiting"
            )
            raise SystemExit(1)
        log_fn(f"Quota: {check_text} - sleeping {sleep_seconds:g}s (wait {waits}/{max_waits})")
        sleep_fn(sleep_seconds)


# Backward-compatible private name used by pipelinelib and its tests.
_quota_check = quota_check
