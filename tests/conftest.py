"""Settings shared by every test."""

from __future__ import annotations

import pytest

from specular.adapters.utils import switches


@pytest.fixture(autouse=True)
def switches_come_from_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """An on/off switch exported in the developer's shell, such as ``SPECULAR_SANDBOX``, does not reach the tests."""
    for name in switches.DEFAULTS:
        monkeypatch.delenv(name, raising=False)
