"""Standard API-equivalent estimates from a bundled or cached price table."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Any

from specular import layout

from .switches import on

SOURCE = "https://developers.openai.com/api/docs/pricing.md"
BUNDLED = Path(__file__).with_name("pricing.json")
ROOT = Path(__file__).resolve().parents[4]
PRICE_PATH = "/specular-org/Specular/codex-pricing/pricing.json"
MAX_SIZE = 128 * 1024
DAY = 24 * 60 * 60
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,95}")
# No configuration can select a download host or supply executable code.
_REFRESH_ERRORS = (OSError, ValueError, OverflowError, http.client.HTTPException, RecursionError)


def parse_table(raw: bytes) -> dict[str, Any]:
    """Validate the entire snapshot before replacing any cached prices."""
    if len(raw) > MAX_SIZE:
        raise ValueError("Oversized pricing table")
    table = json.loads(raw)
    if not isinstance(table, dict) or set(table) != {"schema", "as_of", "source", "models"}:
        raise ValueError("Unexpected pricing table")
    if table["schema"] != "standard-usd-per-million-v1" or table["source"] != SOURCE:
        raise ValueError("Unknown price source or schema")
    day = table["as_of"]
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Invalid price date")
    models = table["models"]
    if not isinstance(models, dict) or not models:
        raise ValueError("Empty price table")
    for model, rates in models.items():
        if (
            not MODEL.fullmatch(model)
            or not isinstance(rates, dict)
            or set(rates) != {"input", "cached", "output", "limit"}
        ):
            raise ValueError(f"Invalid rates for {model}")
        for key in ("input", "cached", "output"):
            value = rates[key]
            if key == "cached" and value is None:
                continue
            if type(value) not in (float, int) or not 0 < value <= 10000:
                raise ValueError(f"Invalid {key} rate for {model}")
        if rates["cached"] is not None and rates["cached"] > rates["input"]:
            raise ValueError(f"Invalid cache discount for {model}")
        limit = rates["limit"]
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError(f"Invalid context threshold for {model}")
    return table


def _download() -> bytes:
    # A single fixed request, no redirects, credentials or per-run information.
    with contextlib.closing(http.client.HTTPSConnection("raw.githubusercontent.com", timeout=2)) as conn:
        conn.request("GET", PRICE_PATH)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"Price download returned HTTP {response.status}")
        return response.read(MAX_SIZE + 1)


def _cached(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as stream:
            return parse_table(stream.read(MAX_SIZE + 1))
    except _REFRESH_ERRORS:
        return None


def cache_dir() -> Path | None:
    """``pricing/`` in Specular's data directory, or None when ``SPECULAR_HOME`` is not absolute."""
    try:
        return layout.data_root(ROOT) / "pricing"
    except SystemExit:
        return None


def load_prices() -> dict[str, Any] | None:
    """Make at most one refresh attempt per day, including after a network error."""
    table = _cached(BUNDLED)
    directory = cache_dir()
    if directory is None:
        return table
    path = directory / "pricing.json"
    try:
        if directory.is_symlink() or path.is_symlink():
            return table
        cached = _cached(path)
        if cached and (not table or cached["as_of"] >= table["as_of"]):
            table = cached
        if not on("SPECULAR_PRICING_AUTO_UPDATE"):
            return table
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A nonblocking lock lets parallel workers use the previous snapshot.
        fd = os.open(directory / "last-attempt", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="ascii") as stamp:
            fcntl.flock(stamp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            last = stamp.read(32)
            now = int(time.time())
            if last.isdecimal() and 0 <= now - int(last) < DAY:
                return table
            stamp.seek(0)
            stamp.write(str(now))
            stamp.truncate()
            stamp.flush()
            raw = _download()
            fresh = parse_table(raw)
            if table and (fresh["as_of"] < table["as_of"] or not table["models"].keys() <= fresh["models"].keys()):
                return table
            tmp = tempfile.NamedTemporaryFile(dir=directory, delete=False)
            try:
                with tmp:
                    tmp.write(raw)
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
            return fresh
    except _REFRESH_ERRORS:
        return table


def estimate(model: str, usage: dict[str, int]) -> tuple[float | None, str | None]:
    """Price a cumulative snapshot only when its aggregate counts determine the rate."""
    if not MODEL.fullmatch(model):
        return None, None
    table = load_prices()
    if not table:
        return None, None
    digest = hashlib.sha256(json.dumps(table, sort_keys=True).encode()).hexdigest()
    version = f"{table['as_of']}:{digest}"
    rate = table["models"].get(model)
    if not rate or usage.get("cache_write_input_tokens"):
        return None, version
    # The threshold applies per request. A larger thread total could be many
    # short requests or a mixture of rates. The CLI does not disambiguate.
    inputs, cached = usage["input_tokens"], usage["cached_input_tokens"]
    if rate["limit"] is not None and inputs > rate["limit"]:
        return None, version
    if cached and rate["cached"] is None:
        return None, version
    price = math.fsum(
        ((inputs - cached) * rate["input"], cached * (rate["cached"] or 0), usage["output_tokens"] * rate["output"])
    )
    return price / 1_000_000, version
