"""Bounded JSON exchange with a trusted, operator-selected attribution helper."""

import json
import math
import os
import selectors
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryFile

MAX_REPLY = 64 * 1024


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise TimeoutError
    return remaining


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _encode(obj):
    if not isinstance(obj, dict):
        raise ValueError
    return json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()


def _exchange(executable, payload, deadline):
    # A file for stdin avoids a blocking write if the helper never reads its request.
    with TemporaryFile() as source, selectors.DefaultSelector() as ready:
        source.write(payload)
        source.seek(0)
        _remaining(deadline)
        with subprocess.Popen(
            [executable], stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
        ) as child:
            try:
                ready.register(child.stdout, selectors.EVENT_READ)
                output = bytearray()
                while ready.select(_remaining(deadline)):
                    chunk = os.read(child.stdout.fileno(), MAX_REPLY + 1 - len(output))
                    if not chunk:
                        if child.wait(timeout=_remaining(deadline)):
                            raise ValueError("attribution helper exited unsuccessfully")
                        return output
                    output.extend(chunk)
                    if len(output) > MAX_REPLY:
                        raise ValueError("attribution helper reply too large")
                raise TimeoutError
            finally:
                # A helper may leave a background build even after closing stdout.
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)


def invoke(executable: Path, request: dict, deadline: float) -> dict:
    """Call a trusted path supplied by the operator, never discovered from the run or repo.

    The caller chooses the executable and shares one time.monotonic() deadline across phases.
    """
    if not isinstance(executable, Path) or not executable.is_absolute() or "\0" in str(executable):
        raise ValueError("expected an absolute attribution helper path")
    if not isinstance(deadline, (int, float)):
        raise ValueError("invalid attribution deadline")
    try:
        _remaining(deadline)
        try:
            payload = _encode(request) + b"\n"
        except (ValueError, TypeError, RecursionError):
            raise ValueError("invalid attribution request") from None
        output = _exchange(executable, payload, deadline)
        try:
            reply = json.loads(output.decode(), object_pairs_hook=_unique)
            _encode(reply)  # Also reject nonfinite numbers and escaped lone surrogates.
        except (ValueError, RecursionError):
            raise ValueError("invalid attribution helper reply") from None
        _remaining(deadline)
        return reply
    except (TimeoutError, subprocess.TimeoutExpired):
        raise ValueError("attribution helper timed out") from None
    except (OSError, OverflowError, UnicodeError):
        raise ValueError("could not run attribution helper") from None
