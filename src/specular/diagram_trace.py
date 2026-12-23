"""Read a printed TLC counterexample with incoming actions and the closing step."""

import json
import re
from collections.abc import Iterator
from typing import Any, NamedTuple

MARKER = re.compile(
    r"^Error: (The behavior up to this point is|The following behavior constitutes a counter-example):[ \t]*$", re.M
)
HEADER = re.compile(r"^State (\d+): (<[^\n]+>)[ \t]*$", re.M)
BACK = re.compile(r"^(?:State \d+: )?Back to state (\d+)(?::[ \t]*(.*))?$", re.M)
STUTTER = re.compile(r"^State (\d+): Stuttering[ \t]*$", re.M)
TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d+|\w+|<<|>>|\|->|:>|@@|\.\.|\S')
ASSIGN = re.compile(r"^/\\\s+(\w+)\s*=\s*", re.M)


def search_mode(text: str) -> str:
    """Use the checker banner, never the name of a file or the finding summary."""
    header = text[:65536]
    modes = set()
    for line in header.splitlines():
        if re.match(r"^Running (?:Random )?Simulation\b", line, re.I):
            modes.add("simulation")
        elif re.match(r"^Running breadth-first search Model-Checking\b", line, re.I):
            modes.add("bfs")
    return modes.pop() if len(modes) == 1 else "unknown"


class Trace(NamedTuple):
    prop: str
    body: str
    line: int
    back: int | None
    headers: list[str]
    deadlock: bool = False


def select(text: str, occurrence: int | None = None) -> Trace:
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    matches = list(MARKER.finditer(text))
    if not matches:
        raise ValueError("No printed TLC error behavior")
    if occurrence is None and len(matches) != 1:
        raise ValueError(f"{len(matches)} counterexamples, select one with --occurrence N (1-based)")
    i = (1 if occurrence is None else occurrence) - 1
    if not 0 <= i < len(matches):
        raise ValueError("Invalid counterexample number")
    start = matches[i].start()
    prefix = text[matches[i - 1].end() if i else 0 : start]
    names = re.findall(
        r"^Error: (?:Invariant|Temporal property|Action property) (\S+) (?:is|was) violated", prefix, re.M
    )
    prop = names[-1] if names else "Counterexample"
    deadlock = re.search(r"^Error: Deadlock reached\.[ \t]*$", prefix, re.M) is not None
    body = text[start : matches[i + 1].start() if i + 1 < len(matches) else len(text)]
    states = list(HEADER.finditer(body))
    if not states or any(int(m[1]) != n for n, m in enumerate(states, 1)):
        raise ValueError("Missing or out-of-order TLC state headers")
    headers = [m[2] for m in states[1:]]
    back = None
    if match := BACK.search(body):
        back = int(match[1])
        headers.append(match[2] or "<UnnamedAction>")
    elif match := STUTTER.search(body):
        back = int(match[1]) - 1
        if back != len(states):
            raise ValueError("Invalid stuttering step")
        headers.append("<Stuttering>")
    if matches[i][1].startswith("The following") and back is None:
        raise ValueError("Incomplete liveness trace")
    if back is not None and not 1 <= back <= len(states):
        raise ValueError("Invalid liveness loop target")
    return Trace(prop, body, text.count("\n", 0, start) + 1, back, headers, deadlock)


class Record(dict[object, object]):
    """TLC can use records in sets and as function keys."""

    def __hash__(self) -> int:  # type: ignore[override]  # Parsed records are never mutated.
        return hash(frozenset(self.items()))


class ModelValue(str):
    def __eq__(self, other: object) -> bool:
        return type(other) is ModelValue and super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = str.__hash__


class Value:
    """Parse the finite values TLC prints in the supplied models. Fail on unknown syntax."""

    def __init__(self, text: str) -> None:
        self.tokens: list[str] = TOKEN.findall(text)[::-1]

    def pop(self) -> str:
        if not self.tokens:
            raise ValueError("Truncated value")
        return self.tokens.pop()

    def read(self) -> object:
        token = self.pop()
        if token.startswith('"'):
            return json.loads(token)
        if token in ("TRUE", "FALSE"):
            return token == "TRUE"
        if re.fullmatch(r"-?\d+", token):
            if self.tokens and self.tokens[-1] == "..":
                self.pop()
                upper = self.pop()
                if not re.fullmatch(r"-?\d+", upper):
                    raise ValueError(f"Expected integer after '..', got {upper!r}")
                return range(int(token), int(upper) + 1)
            return int(token)
        if token.isidentifier():
            return ModelValue(token)
        if token not in ("<<", "{", "[", "("):
            raise ValueError(f"Unsupported TLC syntax near {token!r}")
        end, sep = {"<<": (">>", ","), "{": ("}", ","), "[": ("]", ","), "(": (")", "@@")}[token]
        items: list[Any] = []
        if self.tokens and self.tokens[-1] == end:
            self.pop()
        else:
            while True:
                if token in ("[", "("):
                    key = self.pop() if token == "[" else self.read()
                    if self.pop() != ("|->" if token == "[" else ":>"):
                        raise ValueError("Invalid record or function")
                    items.append((key, self.read()))
                else:
                    items.append(self.read())
                delim = self.pop()
                if delim == end:
                    break
                if delim != sep:
                    raise ValueError(f"Expected {sep} or {end}, got {delim}")
        if token == "<<":
            return tuple(items)
        if token == "{":
            return frozenset(items)
        return Record(items)


def assignments(trace: Trace) -> Iterator[dict[str, str]]:
    for n, block in enumerate(HEADER.split(trace.body)[3::3], 1):
        block = block.lstrip("\n").split("\n\n", 1)[0]
        if re.match(r"^\w+\s*=", block):
            block = "/\\ " + block
        parts = ASSIGN.split(block)
        if parts[0].strip() or len(set(parts[1::2])) != len(parts[1::2]):
            raise ValueError(f"Malformed or duplicate assignments at S{n}")
        yield {key: val.strip() for key, val in zip(parts[1::2], parts[2::2], strict=True)}


def parse_states(trace: Trace) -> list[dict[str, object]]:
    states: list[dict[str, object]] = []
    for n, row in enumerate(assignments(trace), 1):
        state = {}
        for var, raw in row.items():
            try:
                stream = Value(raw)
                state[var] = stream.read()
                if stream.tokens:
                    raise ValueError(f"Trailing token {stream.tokens[-1]!r}")
            except ValueError as exc:
                raise ValueError(f"State {n}, variable {var}: {exc}") from exc
        if not state or (states and state.keys() != states[0].keys()):
            raise ValueError(f"Missing or inconsistent assignments at S{n}")
        states.append(state)
    return states
