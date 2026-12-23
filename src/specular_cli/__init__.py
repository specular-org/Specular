"""Console entry point. Only the CLI is a public interface."""

import os
import sys
from pathlib import Path
from typing import NoReturn


def main() -> NoReturn:
    package = Path(__file__).resolve().parent
    root = package / "_runtime"
    if not root.is_dir() and package.parent.name == "src":  # Editable install
        root = package.parent.parent
    dispatcher = root / "src/specular/cli.py"
    if not dispatcher.is_file():
        raise SystemExit("Specular installation is incomplete. Reinstall specular-cli.")
    # Even a pipx entry point can have an unrelated python3 on PATH.
    os.environ["SPECULAR_PYTHON"] = sys.executable
    os.execv(sys.executable, [sys.executable, "-I", str(dispatcher), *sys.argv[1:]])
