"""The replay reads each contract's latest quote stamped at or before the decision, never one from after it.

A quote stamped after the decision had not arrived when production decided. Taking it would also hand the contract gate a
quote it refuses as future-dated, so on a dense tape every entry would be refused where production used the quote before.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
from typing import Any

import pytest

from quantdesk_options_clone import decide, replay_types
from quantdesk_options_clone.decide import OptionsCloneDecider
from tests import scenario as sc
from tests.test_purity import _session_inputs


@pytest.fixture(autouse=True)
def _every_bar_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        decide,
        "find_signals",
        lambda two, tape, marks, cfg: (
            ([], [sc.signal(two[-1].end.strftime("%H:%M"))]) if tape is not None and tape.atr else ([], [])
        ),
    )


def _with_quotes(stamps: list[dt.datetime]) -> Any:
    base = _session_inputs()
    q0 = base.quotes[sc.OCC][0]
    quotes = {sc.OCC: tuple(dataclasses.replace(q0, t=t) for t in stamps)}
    return replay_types.SessionInputs(base.engine, base.session, base.feeds, base.bars, quotes, base.plan)


def _reasons(inputs: Any) -> collections.Counter[str]:
    return collections.Counter(e.reason for e in OptionsCloneDecider(sc.cfg()).decide(inputs).entries)


def _every(seconds: int) -> list[dt.datetime]:
    start = sc.at("09:30")
    return [start + dt.timedelta(seconds=s) for s in range(0, 240 * 60, seconds)]


def test_a_dense_tape_decides_as_a_sparse_one() -> None:
    dense, sparse = _reasons(_with_quotes(_every(1))), _reasons(_with_quotes(_every(5)))
    assert dense == sparse
    assert dense["entered"] > 0 and dense["future_quote"] == 0


def test_a_quote_stamped_after_the_decision_is_not_read() -> None:
    # each bar is decided 15 s after it ends; a quote 3 s before that, and one 2.5 s after it
    before = [sc.at("09:30") + dt.timedelta(minutes=m, seconds=12) for m in range(240)]
    after = [t + dt.timedelta(seconds=5.5) for t in before]
    assert _reasons(_with_quotes(sorted(before + after))) == _reasons(_with_quotes(before))


def test_quotes_only_just_after_each_decision_are_never_future_dated() -> None:
    # each minute's only quote lands 2.5 s after the decision: the decision reads the previous minute's, which is stale
    reasons = _reasons(_with_quotes([sc.at("09:30") + dt.timedelta(minutes=m, seconds=17.5) for m in range(240)]))
    assert reasons["future_quote"] == 0 and reasons["entered"] == 0
    assert reasons["stale_quote"] > 0


def _decided_at(offset: dt.timedelta) -> list[dt.datetime]:
    """One quote per minute, `offset` from the instant a bar ending on that minute is decided (its end plus 15 s)."""
    return [sc.at("09:30") + dt.timedelta(minutes=m) + decide.LAST_MINUTE_GRACE + offset for m in range(240)]


def test_a_quote_stamped_exactly_at_the_decision_is_read() -> None:
    reasons = _reasons(_with_quotes(_decided_at(dt.timedelta(0))))
    assert reasons["entered"] > 0 and reasons["stale_quote"] == 0


def test_a_quote_stamped_half_a_second_after_the_decision_is_not_read() -> None:
    # within the gate's 2 s future tolerance, so the gate would take it; only the window keeps it out. The decision reads
    # the previous minute's quote instead, 59.5 s old: stale at 5 s.
    reasons = _reasons(_with_quotes(_decided_at(dt.timedelta(seconds=0.5))))
    assert reasons["entered"] == 0 and reasons["future_quote"] == 0
    assert reasons["stale_quote"] > 0
