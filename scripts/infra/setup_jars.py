#!/usr/bin/env python3
"""Bootstrap a standalone trace validation outside a Specular run."""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from specular.jars import install  # noqa: E402

if __name__ == "__main__":
    try:
        install(Path(sys.argv[1]))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Cannot install the TLA+ tools: {error}")
