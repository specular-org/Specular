"""JDK requirements shared by GitHub CI and the standalone TLC observer build."""

import re
import subprocess

JDK_HELP = "Put java, javac and jar from the same JDK (21 or later) on PATH."


def java_version(tool: str) -> int:
    try:
        result = subprocess.run(
            [tool, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Cannot run {tool}: {error}. {JDK_HELP}") from error
    label = r"(?:openjdk|java)" if tool == "java" else re.escape(tool)
    match = re.search(rf"^{label}\s+(\d+)", result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise ValueError(f"Cannot determine the version of {tool}. {JDK_HELP}")
    return int(match[1])


def require_jdk() -> int:
    version = java_version("java")
    compiler = java_version("javac")
    archiver = java_version("jar")
    if version < 21 or compiler != version or archiver != version:
        raise ValueError(f"Found java {version}, javac {compiler} and jar {archiver}. {JDK_HELP}")
    return version
