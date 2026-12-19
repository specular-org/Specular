"""Generate the Standard text rate snapshot from OpenAI's pricing page."""

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from specular.adapters.utils.pricing import BUNDLED, SOURCE, parse_table  # noqa: E402

SHORT = [
    "Model",
    "Short context input",
    "Short context output",
    "Short context cached input",
    "Short context 30m write",
    "Short context 12h write",
]
TIERED = SHORT + [s.replace("Short", "Long") for s in SHORT[1:]]
FLAT = ["Model", "Input", "Output", "Cached input"]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip("|").split("|")]


def usd(value: str) -> float | None:
    if value == "-":
        return None
    if not re.fullmatch(r"\$[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(f"Unknown rate {value!r}")
    return float(value[1:])


def generate(markdown: str, day: str) -> bytes:
    before, heading, rest = markdown.partition("### Standard pricing data\n")
    threshold = re.search(r"up to ([\d,]+) input tokens, including cached input", before)
    if not heading or not threshold or "Prices per 1M tokens" not in before:
        raise ValueError("Missing Standard text pricing or context threshold")
    limit = int(threshold[1].replace(",", ""))
    section = rest.split("\n### ", 1)[0].split("\n<a ", 1)[0]
    tables = [block.splitlines() for block in section.strip().split("\n\n") if block.startswith("|")]
    if len(tables) != 2:
        raise ValueError("Expected both Standard price tables")
    models: dict[str, Any] = {}

    def add(row: list[str], context_limit: int | None) -> None:
        model = row[0].removesuffix(f" (<{limit // 1000}K context length)")
        if model in models:
            raise ValueError(f"Duplicate model {model}")
        models[model] = {
            "input": usd(row[1]),
            "output": usd(row[2]),
            "cached": usd(row[3]),
            "limit": context_limit,
        }

    for table, header in zip(tables, (TIERED, FLAT), strict=True):
        if len(table) < 3 or cells(table[0]) != header or cells(table[1]) != ["---"] * len(header):
            raise ValueError("Unrecognized Standard price columns")
        for line in table[2:]:
            row = cells(line)
            if len(row) != len(header):
                raise ValueError("Incomplete price row")
            add(row, limit if header == TIERED else None)

    # Codex-specific flat rates also appear in the separate Standard category table.
    for block in re.findall(
        r"^Standard\s+### Grouped Pricing Table data\s+(\| Category .*?(?:\n\|.*)*)$", markdown, re.M
    ):
        rows = block.splitlines()
        if cells(rows[0]) == ["Category", *FLAT, "30m write", "12h write"]:
            for line in rows[2:]:
                row = cells(line)
                if row[0] == "Codex":
                    if len(row) != 7:
                        raise ValueError("Incomplete Codex price row")
                    add(row[1:], None)
    raw = (
        json.dumps(
            {"schema": "standard-usd-per-million-v1", "as_of": day, "source": SOURCE, "models": models},
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    parse_table(raw.encode())
    return raw.encode()


def check_change(previous: dict[str, Any], new: dict[str, Any]) -> None:
    for name, old in previous["models"].items():
        rates = new["models"].get(name)
        if not rates or rates["limit"] != old["limit"]:
            raise ValueError(f"Review removal or context change for {name}")
        for field in ("input", "output", "cached"):
            a, b = old[field], rates[field]
            if a != b and (a is None or b is None or not a / 2 <= b <= a * 2):
                raise ValueError(f"Review {field} rate change for {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source-file", type=Path, help="Local copy of pricing.md for offline checks")
    args = parser.parse_args()
    if args.source_file:
        markdown = args.source_file.read_text(encoding="utf-8")
    else:
        with urllib.request.urlopen(SOURCE, timeout=20) as response:
            markdown = response.read().decode()
    raw = generate(markdown, datetime.now(timezone.utc).date().isoformat())
    current = parse_table(raw)
    previous = args.output if args.output.exists() else BUNDLED
    if previous.exists():
        old = parse_table(previous.read_bytes())
        if old["models"] == current["models"]:
            if previous != args.output:
                args.output.write_bytes(previous.read_bytes())
            print("Prices unchanged")
            return
        check_change(old, current)
    args.output.write_bytes(raw)
    print(f"Updated prices for {len(current['models'])} models")


if __name__ == "__main__":
    main()
