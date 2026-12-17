"""The decision function is pure: same inputs, same trace, and nothing in it can read the world."""

from __future__ import annotations

import ast
import builtins
import datetime as dt
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from quantdesk_options_clone import decide, replay_types
from quantdesk_options_clone.decide import OptionsCloneDecider
from tests import scenario as sc

SRC = sc.ROOT / "src" / "quantdesk_options_clone"
PURE = (
    "decide.py",
    "chain.py",
    "regime.py",
    "setups.py",
    "levels.py",
    "session.py",
    "bs.py",
    "intraday.py",
    "rules.py",
    "clone_names.py",
)
BANNED_MODULES = {
    "os",
    "sys",
    "time",
    "socket",
    "httpx",
    "requests",
    "subprocess",
    "random",
    "pathlib",
    "io",
    "yaml",
    "json",
    "csv",
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module.split(".")[0])
    return out


@pytest.mark.parametrize("name", ["decide.py", "chain.py", "regime.py", "setups.py", "session.py", "bs.py"])
def test_purity_the_decision_modules_import_nothing_that_reads_the_world(name: str) -> None:
    assert _imports(SRC / name) & BANNED_MODULES == set()


def test_purity_the_decision_module_calls_no_clock_file_or_environment() -> None:
    tree = ast.parse((SRC / "decide.py").read_text())
    called: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            called.add(
                f.id
                if isinstance(f, ast.Name)
                else (f"{getattr(f.value, 'id', '?')}.{f.attr}" if isinstance(f, ast.Attribute) else "?")
            )
    assert not called & {
        "open",
        "print",
        "input",
        "eval",
        "exec",
        "dt.datetime.now",
        "datetime.now",
        "time.time",
        "os.getenv",
    }
    assert "now" not in {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Attribute)
        and n.attr == "now"
        and getattr(n.value, "attr", "") == "datetime"
    }


def _session_inputs(price: float = 100.0, extra: float = 0.0) -> Any:
    day = sc.DAY
    bars = []
    t = sc.at("09:30")
    for i in range(0, 240):
        px = price + (0.3 if (i // 7) % 2 else -0.3) + extra * (i % 5)
        s = t + dt.timedelta(minutes=i)
        bars.append(
            replay_types.Bar(
                s, Decimal(str(px)), Decimal(str(px + 0.2)), Decimal(str(px - 0.2)), Decimal(str(px)), 1000 + i
            )
        )
    quotes = tuple(
        replay_types.Quote(sc.at("09:30") + dt.timedelta(minutes=k), Decimal("1.46"), Decimal("1.50"), 5, 5)
        for k in range(0, 240)
    )
    plan = {
        "names": ["SPY"],
        "marks": {
            "SPY": [{"name": "PDH", "price": 99.5, "strong": False}, {"name": "PWH", "price": 102.0, "strong": True}]
        },
        "expiry": {"SPY": day.isoformat()},
        "contracts": {sc.OCC: {"volume": 9000, "open_interest": 4000}},
        "macro": [],
        "earnings": [],
        "half_day": False,
        "expiry_days": [],
    }
    return replay_types.SessionInputs(
        "options_clone", day, {"stocks": "sip", "options": "opra"}, {"SPY": tuple(bars)}, {sc.OCC: quotes}, plan
    )


def test_purity_the_same_inputs_give_the_same_trace() -> None:
    dec = OptionsCloneDecider(sc.cfg())
    inputs = _session_inputs()
    assert replay_types.freeze(dec.decide(inputs)) == replay_types.freeze(dec.decide(inputs))


def test_purity_no_clock_file_or_network_is_touched_while_deciding(monkeypatch: pytest.MonkeyPatch) -> None:
    dec = OptionsCloneDecider(sc.cfg())
    inputs = _session_inputs()

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the decision function read the world")

    for name in ("time", "monotonic", "sleep"):
        monkeypatch.setattr(time, name, boom)
    monkeypatch.setattr(builtins, "open", boom)
    dec.decide(inputs)


@settings(max_examples=25, deadline=None)
@given(price=st.floats(min_value=20, max_value=500), extra=st.floats(min_value=0, max_value=3))
def test_purity_property_for_any_tape_the_decision_is_repeatable(price: float, extra: float) -> None:
    dec = OptionsCloneDecider(sc.cfg())
    inputs = _session_inputs(price, extra)
    a, b = replay_types.freeze(dec.decide(inputs)), replay_types.freeze(dec.decide(inputs))
    assert a == b
    assert len({(s.key, s.code, s.at) for s in a.signals}) == len(a.signals)
    assert len({(e.key, e.at) for e in a.entries}) == len(a.entries)


def test_the_decider_runs_through_the_research_harness_and_keeps_its_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_research.replay import protocol as real

    monkeypatch.setattr(
        decide,
        "find_signals",
        lambda tape_two, tape, marks, cfg: (
            ([], [sc.signal(tape_two[-1].end.strftime("%H:%M"))]) if tape is not None and tape.atr else ([], [])
        ),
    )
    dec = OptionsCloneDecider(sc.cfg())
    trace: Any = dec.decide(_session_inputs())
    assert isinstance(trace, real.DecisionTrace)
    assert trace.engine == "options_clone" and trace.session == sc.DAY
    assert trace.candidates and trace.candidates[0].key == "SPY"
    # the decision fields are unique as the harness requires
    assert len({(s.key, s.code, s.at) for s in trace.signals}) == len(trace.signals)
    assert len({(e.key, e.at) for e in trace.entries}) == len(trace.entries)
    codes = {n.code for n in trace.execution_notes}
    assert codes <= {"option_resting_stop", "blocking_quote_check", "flat_deadline", *decide.DECISION_CHANGE_CODES}


# QD-DEC-0001's `decision_changes` codes (quantdesk-research registry/records/decisions/QD-DEC-0001.md), copied here as
# they stand: research is not imported for this, so a code the record drops shows up as a failure here.
QD_DEC_0001_DECISION_CHANGES = (
    "shock_pause",
    "halt_pause",
    "expiry_cutoff",
    "quote_max_age",
    "future_dated_quote",
    "usable_flag",
    "skew_enforced",
    "macro_row_fail_closed",
    "journal_fail_closed",
    "entry_stop_level",
    "calendar_mismatch_off",
    "entry_ttl_withdrawal",
    "order_budget_counts_intent_chain",
    "no_reversal_rule",
    "decision_record_required",
    "quote_age_10s_plus_usable",
    "entry_tif_day_ttl",
    "levels_bars_quality",
)


def test_every_decision_change_label_is_a_registered_decision_change() -> None:
    assert len(QD_DEC_0001_DECISION_CHANGES) == len(set(QD_DEC_0001_DECISION_CHANGES)) == 18
    assert set(decide.DECISION_CHANGE_CODES) <= set(QD_DEC_0001_DECISION_CHANGES)
    assert len(set(decide.DECISION_CHANGE_CODES)) == len(decide.DECISION_CHANGE_CODES)


def test_recorded_state_blocks_refuse_the_bar_they_were_held_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replay has no fills: the blocks the runner held (an open position, the kill switch) come in with the plan,
    keyed by name and bar end, and refuse that bar with production's reason; every other bar is decided as before."""
    monkeypatch.setattr(
        decide,
        "find_signals",
        lambda tape_two, tape, marks, cfg: (
            ([], [sc.signal(tape_two[-1].end.strftime("%H:%M"))]) if tape is not None and tape.atr else ([], [])
        ),
    )
    dec = OptionsCloneDecider(sc.cfg())
    plain = _session_inputs()
    before = {e.at: e for e in replay_types.freeze(dec.decide(plain)).entries}
    blocked = _session_inputs()
    blocked.plan["state_blocks"] = {"SPY": {"10:30": {"open-position": "SPY"}, "10:32": {"kill": "KILL"}}}
    after = {e.at: e for e in replay_types.freeze(dec.decide(blocked)).entries}
    assert set(before) == set(after) and before
    at_1030, at_1032 = sc.at("10:30").astimezone(dt.UTC), sc.at("10:32").astimezone(dt.UTC)
    assert at_1030 in after and at_1032 in after
    assert (after[at_1030].enter, after[at_1030].reason) == (False, "open_position")
    assert (after[at_1032].enter, after[at_1032].reason) == (False, "kill")
    # a refused decision carries its entry level and no stop or target, as production's decision lines do
    assert after[at_1030].entry_level is not None
    assert after[at_1030].stop_level is None and after[at_1030].target_level is None
    assert all(after[t] == before[t] for t in after if t not in (at_1030, at_1032))


def test_the_mirrored_protocol_types_match_the_research_originals() -> None:
    import dataclasses

    from quantdesk_research.replay import protocol as real

    for name in ("Bar", "Quote", "SessionInputs", "Candidate", "Signal", "EntryDecision", "ExecutionNote", "TraceData"):
        a, b = getattr(replay_types, name), getattr(real, name)
        assert [(f.name, str(f.type)) for f in dataclasses.fields(a)] == [
            (f.name, str(f.type)) for f in dataclasses.fields(b)
        ], name
