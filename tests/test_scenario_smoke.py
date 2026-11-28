from __future__ import annotations

import pytest

from quantdesk_options_clone import decide
from tests import scenario as sc


def test_a_clean_bar_enters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
    d = decide.decide_bar(sc.inputs())
    assert d.entered is not None, d.rec
