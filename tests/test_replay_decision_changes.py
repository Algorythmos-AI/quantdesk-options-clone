"""The replay trace labels a registered decision change (QD-DEC-0001) on a name only when it altered that bar's decision.

A label is an execution note keyed by the name, and the harness reads it as covering the name for the whole session, so
a label on a bar the change did not decide would hide a real difference. These tests check that each change is named
when undoing it changes the bar's trace rows, and not when an earlier gate or a recorded block had already decided, or
when the decision is the same on another contract; and that labels change no decision.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

from quantdesk_options_clone import chain, decide, replay_types, setups
from quantdesk_options_clone.decide import OptionsCloneDecider
from quantdesk_options_clone.halt import HaltState
from tests import scenario as sc
from tests.doubles import snapshot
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


def _bar_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decide, "find_signals", lambda two, tape, marks, cfg: ([], [sc.signal()]))


def _label(x: decide.BarInputs) -> list[str]:
    return decide.decision_change_codes(x, decide.decide_bar(x))


def _entry(x: decide.BarInputs) -> Any:
    return decide.trace_rows(decide.decide_bar(x), x)[1]


def _with_far_strike(x: decide.BarInputs, near_age_s: float, far_age_s: float) -> decide.BarInputs:
    """The scenario's bar with two calls: the 100 strike quoted `near_age_s` ago and the 101 strike `far_age_s` ago."""
    far = sc.OCC.replace("C00100000", "C00101000")
    snap = {
        sc.OCC: snapshot(1.46, 1.50, x.now - dt.timedelta(seconds=near_age_s)),
        far: snapshot(1.46, 1.50, x.now - dt.timedelta(seconds=far_age_s)),
    }
    for v in snap.values():
        v["impliedVolatility"] = 0.5
    quotes = chain.with_model(chain.parse_snapshots(snap), 100.0, x.now)
    return dataclasses.replace(x, quotes=quotes, open_interest={sc.OCC: 5000.0, far: 5000.0})


MALFORMED = {"date": "12/01/2026", "time_et": "08:30", "type": "cpi", "policy": "blackout_window"}


# ---------------------------------------------------------------- the rule, on one bar
def test_each_registered_change_is_named_when_it_altered_the_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    _bar_signal(monkeypatch)
    assert _entry(sc.inputs()).enter  # every gate passes on the scenario's bar
    assert _label(sc.inputs(halt=HaltState(True))) == ["halt_pause"]
    assert _label(sc.inputs(sc.at("14:31", 5), expiry_day=True)) == ["expiry_cutoff"]
    assert _label(sc.inputs(quote_age_s=15.0)) == ["quote_max_age"]  # stale at 5 s, fresh at production's 60 s
    assert _label(sc.inputs(macro=[MALFORMED])) == ["macro_row_fail_closed"]
    # a pause in force (it is worked out from the bars; here it is given), and none once its length is 0
    monkeypatch.setattr(
        decide,
        "shock_until",
        lambda two, cfg, now, pause_min: now + dt.timedelta(minutes=pause_min) if pause_min else None,
    )
    assert _label(sc.inputs()) == ["shock_pause"]


def test_a_change_refusing_after_a_recorded_block_has_decided_is_not_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """An open position (or the kill switch) decides the bar first: production refuses it for the same reason, so the
    change altered nothing, however its own gate came out."""
    _bar_signal(monkeypatch)
    for block in ({"open-position": "SPY"}, {"kill": "KILL"}):
        assert _label(sc.inputs(halt=HaltState(True), blocks=block)) == []
        assert _label(sc.inputs(sc.at("14:31", 5), expiry_day=True, blocks=block)) == []
        assert _label(sc.inputs(quote_age_s=15.0, blocks=block)) == []
        assert _label(sc.inputs(macro=[MALFORMED], blocks=block)) == []


def test_a_change_refusing_after_production_own_gate_has_decided_is_not_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _bar_signal(monkeypatch)
    # an event production also blocks on comes first in REASON_ORDER; the halt behind it decides nothing
    today = {"date": sc.DAY.isoformat(), "time_et": "09:00", "type": "cpi", "policy": "skip"}
    assert _label(sc.inputs(halt=HaltState(True), macro=[today])) == []
    # a malformed row beside a readable one that closes the day: production read the second and refused as well
    assert _label(sc.inputs(macro=[MALFORMED, today])) == []
    # quotes older than both limits: the same stale refusal under either
    assert _label(sc.inputs(quote_age_s=90.0)) == []


def test_a_quote_limit_that_moves_the_pick_but_not_the_decision_is_not_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """The trace carries no contract: entering on the 101 strike (the 100 is stale at 5 s) and entering on the 100
    (fresh at production's 60 s) are the same decision."""
    _bar_signal(monkeypatch)
    x = _with_far_strike(sc.inputs(), near_age_s=15.0, far_age_s=1.0)
    dec = decide.decide_bar(x)
    assert dec.entered is not None and dec.entered.choice.quote is not None
    assert dec.entered.choice.quote.contract.strike == 101.0 and dec.entered.choice.reasons == {"stale-quote": 1}
    assert decide.decision_change_codes(x, dec) == []


def test_of_two_changes_that_refused_the_recorded_one_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A halt and the expiry cutoff both refuse: the halt comes first in REASON_ORDER and is the recorded reason, so
    undoing it alters the rows (the reason becomes the cutoff); undoing the cutoff alters nothing."""
    _bar_signal(monkeypatch)
    x = sc.inputs(sc.at("14:31", 5), expiry_day=True, halt=HaltState(True))
    assert _entry(x).reason == "halt"
    assert _label(x) == ["halt_pause"]


def test_the_trace_rows_stop_at_the_entered_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """`decide_bar`'s decision line stops at the signal it enters; the trace records what the line records."""
    second = setups.Signal("rejection", "put", setups.Mark("PWH", 102.0, True), 100.0, 100.8, "10:30")
    monkeypatch.setattr(decide, "find_signals", lambda two, tape, marks, cfg: ([], [sc.signal(), second]))
    x = sc.inputs()
    dec = decide.decide_bar(x)
    sigs, entry = decide.trace_rows(dec, x)
    assert dec.entered is not None and len(dec.signals) == 2 and len(dec.rec["signals"]) == 1
    assert [s.code for s in sigs] == ["retest_call_pdh"] and entry is not None and entry.enter
    # refused, both are weighed and both recorded
    x = sc.inputs(quote_age_s=90.0)
    dec = decide.decide_bar(x)
    sigs, entry = decide.trace_rows(dec, x)
    assert [s.code for s in sigs] == ["retest_call_pdh", "rejection_put_pwh"] and len(dec.rec["signals"]) == 2
    assert entry is not None and (entry.enter, entry.reason) == (False, "stale_quote")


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


def test_an_open_position_on_every_bar_carries_no_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quotes 15 s old (stale at 5 s, fresh at 60 s) under an open position recorded on every bar: production refused
    every bar for the open position too, so no change altered a decision (this once gave 105 `quote_max_age` labels)."""
    _every_bar_signals(monkeypatch)
    inputs = _session_inputs()
    stamps = (sc.at("09:30") + dt.timedelta(minutes=m) for m in range(400))
    inputs.plan["state_blocks"] = {"SPY": {t.strftime("%H:%M"): {"open-position": "SPY"} for t in stamps}}
    assert _codes(inputs) == {}
    entries = _decisions(inputs)[2]
    assert entries and all((e.enter, e.reason) == (False, "open_position") for e in entries)


def test_a_malformed_macro_row_is_labelled_where_it_closed_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    _every_bar_signals(monkeypatch)
    inputs = _fresh(_session_inputs())
    inputs.plan["macro"] = [MALFORMED]  # a date no reader can place: fails closed for the day
    codes = _codes(inputs)
    entries = _decisions(inputs)[2]
    assert entries and all((e.enter, e.reason) == (False, "event") for e in entries)
    assert set(codes) == {"macro_row_fail_closed"} and codes["macro_row_fail_closed"] == len(entries)


def test_a_stale_chosen_strike_beside_a_fresh_one_that_still_enters_is_not_labelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 100 strike quoted at each minute's start (15 s old when decided: stale at 5 s, fresh at 60 s) and the 101
    strike fresh: the replay enters on the 101 where production entered on the 100. The trace carries no contract, so
    the decisions are the same and nothing is labelled."""
    _every_bar_signals(monkeypatch)
    inputs = _session_inputs()
    far = sc.OCC.replace("C00100000", "C00101000")
    inputs.plan["contracts"] = {**inputs.plan["contracts"], far: {"volume": 9000, "open_interest": 4000}}
    quotes = {
        **inputs.quotes,
        far: tuple(dataclasses.replace(q, t=q.t + dt.timedelta(seconds=12)) for q in inputs.quotes[sc.OCC]),
    }
    both = replay_types.SessionInputs(inputs.engine, inputs.session, inputs.feeds, inputs.bars, quotes, inputs.plan)
    entries = _decisions(both)[2]
    assert any(e.enter for e in entries) and all(e.enter or e.reason == "trend" for e in entries)
    assert "quote_max_age" not in _codes(both)


def test_the_trace_records_no_signal_after_the_one_entered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two setups on every bar, the first entered: the decision line stops there, and so does the trace."""
    second = setups.Mark("PWH", 102.0, True)
    monkeypatch.setattr(
        decide,
        "find_signals",
        lambda two, tape, marks, cfg: (
            (
                [],
                [
                    sc.signal(two[-1].end.strftime("%H:%M")),
                    setups.Signal("rejection", "put", second, 100.0, 100.8, two[-1].end.strftime("%H:%M")),
                ],
            )
            if tape is not None and tape.atr
            else ([], [])
        ),
    )
    _, sigs, entries = _decisions(_fresh(_session_inputs()))
    entered_at = {e.at for e in entries if e.enter}
    assert entered_at
    assert sorted(s.at for s in sigs if s.at in entered_at) == sorted(entered_at)
    assert all(s.code == "retest_call_pdh" for s in sigs if s.at in entered_at)
