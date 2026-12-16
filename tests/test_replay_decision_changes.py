"""The replay trace labels the registered decision changes in play on a name's bar (QD-DEC-0001), keyed by the name.

A label is an execution note; it never changes a decision. These tests check both: each change is named when its gate
refused a signal, a bar where none was in play carries no label, and the decisions are the same with or without them.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

from quantdesk_options_clone import chain, decide, replay_types, setups
from quantdesk_options_clone.decide import BarDecision, OptionsCloneDecider, SignalOutcome
from tests import scenario as sc
from tests.test_purity import _session_inputs


def _every_bar_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        decide,
        "find_signals",
        lambda two, tape, marks, cfg: (
            ([], [sc.signal(two[-1].end.strftime("%H:%M"))]) if tape is not None and tape.atr else ([], [])
        ),
    )


def _codes(inputs: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for n in OptionsCloneDecider(sc.cfg()).decide(inputs).execution_notes:
        if n.code in decide.DECISION_CHANGE_CODES:
            assert n.key == "SPY"
            out[n.code] = out.get(n.code, 0) + 1
    return out


def _quotes_at(inputs: Any, stamp: Any) -> Any:
    """The same inputs with every option quote re-stamped by `stamp(t)`, duplicates dropped."""
    quotes = {
        occ: tuple({stamp(q.t): dataclasses.replace(q, t=stamp(q.t)) for q in qs}.values())
        for occ, qs in inputs.quotes.items()
    }
    return replay_types.SessionInputs(inputs.engine, inputs.session, inputs.feeds, inputs.bars, quotes, inputs.plan)


def _fresh(inputs: Any) -> Any:
    """Quotes 12 s into each minute: 3 s old when a bar is decided (15 s after it ends), fresh under both limits."""
    return _quotes_at(inputs, lambda t: t + dt.timedelta(seconds=12))


def _decisions(inputs: Any) -> Any:
    t = replay_types.freeze(OptionsCloneDecider(sc.cfg()).decide(inputs))
    return t.candidates, t.signals, t.entries


def _outcome(checks: dict[str, tuple[bool, Any]], reasons: dict[str, int] | None = None) -> SignalOutcome:
    g = setups.Gates()
    for k, (ok, v) in checks.items():
        g.add(k, ok, v)
    return SignalOutcome(sc.signal(), g, chain.Choice(None, reasons or {}), {}, False)


def _quote(occ: str) -> chain.Quote:
    c = chain.parse_occ(occ)
    assert c is not None
    return chain.Quote(c, 1.46, 1.5, sc.at("10:00"), 0.5, 0.3, 9000.0, False, True)


def _label(outcomes: list[SignalOutcome], production: chain.Choice | None = None) -> list[str]:
    prod = production or chain.Choice(None, {})
    return decide.decision_change_codes(BarDecision({}, outcomes), [prod] * len(outcomes))


# ---------------------------------------------------------------- the rule, on made-up outcomes
def test_each_registered_change_is_named_when_its_gate_refused() -> None:
    assert _label([_outcome({"shock": (False, {"word": "trend", "paused_until": "10:40"})})]) == ["shock_pause"]
    assert _label([_outcome({"halt": (False, "halted")})]) == ["halt_pause"]
    assert _label([_outcome({"expiry-day": (False, "14:30")})]) == ["expiry_cutoff"]
    fresh_pick = chain.Choice(_quote(sc.OCC), {"stale-quote": 1})
    assert _label([_outcome({}, {"stale-quote": 2})], fresh_pick) == ["quote_max_age"]


def test_production_own_gates_are_not_labelled() -> None:
    # a shock bar itself refuses in production too; only the pause after it is the port's change
    assert _label([_outcome({"shock": (False, "shock")})]) == []
    # a quote production would also have counted stale is not the new limit at work
    assert _label([_outcome({}, {"stale-quote": 2})], chain.Choice(None, {"stale-quote": 2})) == []
    # a future-dated quote: production's chain refused it too
    assert _label([_outcome({}, {"future-quote": 1})]) == []
    # gates that passed, and other refusals, name nothing
    assert _label([_outcome({"halt": (True, None), "room": (False, 0.5)}, {"spread-too-wide": 3})]) == []


def test_a_code_is_named_once_per_bar_in_a_fixed_order() -> None:
    both = _outcome({"expiry-day": (False, "14:30"), "halt": (False, "resumed")})
    assert _label([both, both]) == ["halt_pause", "expiry_cutoff"]


# ---------------------------------------------------------------- through the decider
def test_a_plain_session_carries_no_decision_change_label(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    assert _codes(_fresh(_session_inputs())) == {}


def test_a_recorded_halt_labels_the_name_and_decides_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    inputs = _fresh(_session_inputs())
    inputs.plan["halts"] = {"SPY": {"halted": True, "halted_at": sc.at("09:31").isoformat()}}
    codes = _codes(inputs)
    assert set(codes) == {"halt_pause"} and codes["halt_pause"] > 0
    entries = _decisions(inputs)[2]
    assert entries and all(not e.enter and e.reason == "halt" for e in entries)


def test_the_expiry_cutoff_is_labelled_only_from_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    inputs = _fresh(_session_inputs())
    inputs.plan["expiry_days"] = ["SPY"]
    inputs.plan["half_day"] = True  # a 13:00 close: no opening from 11:30, inside the fixture's bars
    trace = OptionsCloneDecider(sc.cfg()).decide(inputs)
    labelled = sum(1 for n in trace.execution_notes if n.code == "expiry_cutoff")
    cut = sc.at("11:30")
    refused_late = [e for e in trace.entries if e.at + decide.LAST_MINUTE_GRACE >= cut]
    assert refused_late and labelled == len(refused_late)
    assert all(e.reason == "expiry_day_cutoff" for e in refused_late)


def test_quotes_aged_between_the_two_limits_are_labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    # a quote at each minute's start is 15 s old when its bar is decided: stale at 5 s, fresh at production's 60 s
    assert _codes(_session_inputs()).get("quote_max_age", 0) > 0
    # one quote before the open: every later decision finds it older than both limits, the same refusal in both
    first = sc.at("09:29")
    assert "quote_max_age" not in _codes(_quotes_at(_session_inputs(), lambda _t: first))


def test_labels_change_no_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    inputs = _session_inputs()  # stale at 5 s, so `quote_max_age` is labelled too
    inputs.plan["halts"] = {"SPY": {"halted": False, "resumed_at": sc.at("11:00").isoformat()}}
    with_labels = _decisions(inputs)
    monkeypatch.setattr(decide, "decision_change_codes", lambda *_a: [])
    assert _decisions(inputs) == with_labels


def test_a_stale_far_strike_beside_a_fresh_chosen_one_is_not_labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """`chain.pick` counts every refused contract; the label needs the pick itself to change under production's limit."""
    _every_bar_signals(monkeypatch)
    inputs = _fresh(_session_inputs())
    far = sc.OCC.replace("C00100000", "C00110000")
    inputs.plan["contracts"] = {**inputs.plan["contracts"], far: {"volume": 9000, "open_interest": 4000}}
    # the far strike quoted at each minute's start: 15 s old when decided, stale at 5 s and fresh at 60 s
    quotes = {
        **inputs.quotes,
        far: tuple(dataclasses.replace(q, t=q.t - dt.timedelta(seconds=12)) for q in inputs.quotes[sc.OCC]),
    }
    both = replay_types.SessionInputs(inputs.engine, inputs.session, inputs.feeds, inputs.bars, quotes, inputs.plan)
    entries = _decisions(both)[2]
    assert any(e.enter for e in entries)
    assert "quote_max_age" not in _codes(both)
