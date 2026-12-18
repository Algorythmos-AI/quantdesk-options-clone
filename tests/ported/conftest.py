# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_session.py; changes: the world fixture alone, building tests/ported/world.py
"""The whole-session world of the ported runner suites (tests/ported/world.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.ported.world import World


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)
