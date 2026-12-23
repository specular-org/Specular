"""On/off switches: each takes ``on`` or ``off`` in any letter case, or is unset.

Stdlib-only, so the shell adapters can run it by path to check the switches.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

# Each switch and its value when unset or empty.
DEFAULTS: dict[str, bool] = {
    "SPECULAR_SANDBOX": False,
    "SPECULAR_STOP_GATE": True,
    "SPECULAR_PROGRESS": True,
    "SPECULAR_RULES": False,
    "SPECULAR_NOTES": False,
    "SPECULAR_DELEGATION": True,
    "SPECULAR_STRICT_OUTPUTS": False,
    "SPECULAR_COPILOT_QUOTA": False,
    "SPECULAR_CURSOR_QUOTA": False,
    "SPECULAR_RESUME_SESSION_CHECK": False,
    "SPECULAR_PRICING_AUTO_UPDATE": True,
}


def error(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """The message for an invalid value of switch ``name``, or None when it is valid."""
    value = (os.environ if environ is None else environ).get(name, "")
    if value.lower() in ("", "on", "off"):
        return None
    message = f"{name} must be on or off, not {value!r}."
    if name == "SPECULAR_SANDBOX":
        message += " To run without the sandbox, set SPECULAR_SANDBOX=off or leave it unset."
    return message


def on(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """Whether switch ``name`` is on; exits with an error for any value but on or off."""
    message = error(name, environ)
    if message:
        raise SystemExit(message)
    value = (os.environ if environ is None else environ).get(name, "").lower()
    return DEFAULTS[name] if not value else value == "on"


def exit_on_invalid(environ: Mapping[str, str] | None = None) -> None:
    messages = [m for m in (error(name, environ) for name in DEFAULTS) if m]
    if messages:
        sys.stderr.write("".join(f"{m}\n" for m in messages))
        raise SystemExit(1)


if __name__ == "__main__":
    exit_on_invalid()
