"""The whole-session world of the ported runner suites (tests/ported/world.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.ported.world import World


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)
