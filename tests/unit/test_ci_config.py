"""The CI configuration file: strict parsing and path patterns."""

from __future__ import annotations

from pathlib import Path

import pytest

from specular import ci_config


def test_minimal_configuration_checks_every_path() -> None:
    config = ci_config.parse("trigger:\n  mode: auto\n")
    assert config.mode == "auto"
    assert config.ignore_paths == ()
    assert not ci_config.only_ignored(["README.md"], config.ignore_paths)


LIMIT = "trigger:\n  mode: auto\ncost_limit_usd:"


@pytest.mark.parametrize(("value", "limit"), [("20", 20.0), ("0.01", 0.01), ("2.5", 2.5)])
def test_cost_limit(value: str, limit: float) -> None:
    assert ci_config.parse(f"{LIMIT} {{per_run: {value}}}\n").cost_limits == {"per_run": limit}
    assert ci_config.parse("trigger:\n  mode: auto\n").cost_limits == {}


def test_each_section_is_optional() -> None:
    limits = "cost_limit_usd: {per_week: 9, per_year: 90}\n"
    assert ci_config.parse(limits) == ci_config.Config("auto", (), {"per_week": 9.0, "per_year": 90.0})
    assert ci_config.parse("{}\n") == ci_config.DEFAULT


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "must be a mapping"),
        ("- trigger\n", "must be a mapping"),
        ("other: 1\n", "unknown key other"),
        ("trigger:\n  mode: auto\nnotify: true\n", "unknown key notify"),
        ("trigger: auto\n", "trigger must be a mapping"),
        ("trigger:\n  ignore_paths: []\n", "missing key trigger.mode"),
        ("trigger:\n  mode: auto\n  mdoe: auto\n", "unknown key trigger.mdoe"),
        ("trigger:\n  mode: always\n", "trigger.mode must be auto or manual"),
        ("trigger:\n  mode: auto\n  ignore_paths: docs/**\n", "trigger.ignore_paths must be a list of patterns"),
        ("trigger:\n  mode: auto\n  ignore_paths: [1]\n", "trigger.ignore_paths must be a list of patterns"),
        ("trigger:\n  mode: auto\n  ignore_paths: ['']\n", "trigger.ignore_paths must be a list of patterns"),
        ("trigger:\n  mode: auto\n  ignore_paths: [' ']\n", "trigger.ignore_paths must be a list of patterns"),
        ('trigger:\n  mode: auto\n  ignore_paths: ["a\\nb"]\n', "trigger.ignore_paths must be a list of patterns"),
        ("trigger: [\n", "not valid YAML"),
        (LIMIT + " 5\n", "cost_limit_usd must be a mapping"),
        (LIMIT + " {}\n", "cost_limit_usd must be a mapping with at least one limit"),
        (LIMIT + " {per_run: 5, per_month: 0}\n", "cost_limit_usd.per_month must be a number of at least 0.01"),
        (LIMIT + " {per_day: 5}\n", "unknown key cost_limit_usd.per_day"),
        *(
            (f"{LIMIT} {{per_run: {value}}}\n", "cost_limit_usd.per_run must be a number of at least 0.01")
            for value in ("0", "-1", "0.001", "true", "'5'", "$5", "null", ".inf", ".nan", "1" + "0" * 400)
        ),
    ],
)
def test_invalid_configuration_names_the_problem(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message) as error:
        ci_config.parse(text)
    assert str(error.value).startswith(".specular/ci.yml: ")


def test_manual_mode_is_accepted() -> None:
    assert ci_config.parse("trigger:\n  mode: manual\n").mode == "manual"


def test_yaml_tags_are_not_executed() -> None:
    with pytest.raises(ValueError, match="not valid YAML"):
        ci_config.parse("trigger: !!python/object/apply:os.system ['true']\n")


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("*.md", "README.md", True),
        ("*.md", "docs/guide/a.md", True),
        ("*.md", "notes.mdx", False),
        ("docs/**", "docs/a.md", True),
        ("docs/**", "docs/guide/a.png", True),
        ("docs/**", "src/docs/a.md", False),
        ("docs/", "docs/guide/a.md", True),
        ("docs/", "src/docs/a.md", True),
        ("docs", "docs/a.md", True),
        ("/docs", "docs/a.md", True),
        ("/docs", "src/docs/a.md", False),
        ("docs/*", "docs/a.md", True),
        ("docs/*", "docs/guide/a.md", True),
        ("**/test_*.py", "tests/unit/test_a.py", True),
        ("src/?.c", "src/a.c", True),
        ("src/?.c", "src/ab.c", False),
        ("[dD]ocs/**", "Docs/a.md", True),
        ("/LICENSE", "vendor/LICENSE", False),
        ("a+b.txt", "aab.txt", False),
        ("# docs", "# docs", False),
    ],
)
def test_path_patterns(pattern: str, path: str, matches: bool) -> None:
    assert ci_config.only_ignored([path], (pattern,)) is matches


def test_one_path_outside_the_patterns_needs_a_check() -> None:
    patterns = ("docs/**", "*.md")
    assert ci_config.only_ignored(["docs/a.png", "CHANGELOG.md"], patterns)
    assert not ci_config.only_ignored(["docs/a.png", "src/lock.py"], patterns)
    assert not ci_config.only_ignored([], patterns)


def test_a_later_negation_keeps_a_path_checked() -> None:
    patterns = ("*.md", "!SECURITY.md")
    assert ci_config.only_ignored(["README.md"], patterns)
    assert not ci_config.only_ignored(["README.md", "SECURITY.md"], patterns)


def test_the_example_configuration_is_valid() -> None:
    example = Path(__file__).parents[2] / "examples/ci/ci.yml"
    text = example.read_text()
    config = ci_config.parse(text)
    assert config.ignore_paths
    assert config.cost_limits == {}
    limited = text.replace("# cost_limit_usd:", "cost_limit_usd:").replace("#   per_", "  per_")
    assert ci_config.parse(limited).cost_limits == {"per_run": 20, "per_week": 100, "per_month": 300, "per_year": 3000}
