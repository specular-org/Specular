"""Settings shared by every test."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def sandbox_setting_comes_from_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``SPECULAR_SANDBOX`` exported in the developer's shell does not reach the tests."""
    monkeypatch.delenv("SPECULAR_SANDBOX", raising=False)
