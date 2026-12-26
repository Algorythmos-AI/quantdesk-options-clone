"""The session's times at their edges, to the second: first and last entry, the half-day last entry, the flatten, the
flat check, the critical page, and the expiry-day cut-offs. The times are written here as config/options_clone.yaml
`day` and the expiry-day rule (docs/differences.md, `flat_deadline`) have them, so a changed value fails a test."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone.limits import EntryRefused, check_entry
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc
from tests.rig import Rig

ENTERED = "entered"


def _entry_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, half: bool = False, expiry: dt.date = e.LATER
) -> str | None:
    """One poll at `when` with a signal on the bar just finished and a contract that passes every filter: None when the
    runner looked for no entry, "entered", or the refusal code."""
    g = Rig(tmp_path, "11:00", half=half)
    g.clock.t = e.hms(when)
    e.ready(g, expiry=expiry)
    rec = e.poll(g, monkeypatch)
    if rec is None:
        assert e.entries_sent(g) == []
        return None
    why = e.line_reason(rec)
    assert len(e.entries_sent(g)) == (1 if why is None else 0)
    return why or ENTERED


def _held_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, half: bool = False, occ: str = e.OCC_LATER
) -> Rig:
    """One poll at `when` with a position open in `occ`, quoted a little above its fill."""
    g = Rig(tmp_path, "11:00", half=half)
    g.clock.t = e.hms(when)
    e.ready(g)
    g.open_plan(symbol=occ, fill=2.00)
    g.quote(2.05, symbol=occ)
    e.poll(g, monkeypatch)
    return g


# ---- day.first_entry (10:00) and day.last_entry (14:30) ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("when", "outcome"),
    [
        ("09:59:00", None),
        ("09:59:59", None),
        ("10:00:00", ENTERED),  # the first second of the window
        ("10:00:01", ENTERED),
        ("10:01:00", ENTERED),
        ("14:29:00", ENTERED),
        ("14:29:59", ENTERED),
        ("14:30:00", ENTERED),  # the last instant of the window: 14:30 itself is inside
        ("14:30:01", None),
        ("14:31:00", None),
    ],
)
def test_entries_are_looked_for_from_10_00_00_to_14_30_00(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, outcome: str | None
) -> None:
    assert _entry_at(tmp_path, monkeypatch, when) == outcome


@pytest.mark.parametrize(("when", "refused"), [("14:29:59", False), ("14:30:00", False), ("14:30:01", True)])
def test_the_guard_refuses_an_entry_after_14_30_00(tmp_path: Path, when: str, refused: bool) -> None:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms(when)
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, 1.5, g.r.context(), g.r.lim, e.OCC_LATER, "SPY")
        assert x.value.code == "past-last-entry"
    else:
        check_entry(1, 1.5, g.r.context(), g.r.lim, e.OCC_LATER, "SPY")


# ---- day.half_day.last_entry (11:30) -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("when", "outcome"),
    [
        ("09:59:59", None),
        ("10:00:00", ENTERED),  # a half day opens entries at the usual time
        ("11:29:00", ENTERED),
        ("11:29:59", ENTERED),
        ("11:30:00", ENTERED),
        ("11:30:01", None),
        ("11:31:00", None),
        ("12:00:00", None),
    ],
)
def test_on_a_half_day_entries_are_looked_for_until_11_30_00(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, outcome: str | None
) -> None:
    assert _entry_at(tmp_path, monkeypatch, when, half=True) == outcome


# ---- day.flatten (15:10), half day 12:10 ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("when", "half", "flattens"),
    [
        ("15:09:00", False, False),
        ("15:09:59", False, False),
        ("15:10:00", False, True),
        ("15:10:01", False, True),
        ("12:09:59", True, False),
        ("12:10:00", True, True),
        ("12:10:01", True, True),
    ],
)
def test_the_flatten_starts_at_15_10_00_and_at_12_10_00_on_a_half_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, half: bool, flattens: bool
) -> None:
    g = _held_at(tmp_path, monkeypatch, when, half=half)
    (p,) = g.r.plans
    if flattens:
        assert p.exit_reason == "flatten" and g.gw.kinds() == ["flatten"] and g.gw.sent[0]["reason_code"] == "FLATTEN"
    else:
        assert p.state == "open" and g.gw.sent == []


def _exit_at(now: dt.datetime, flatten: dt.datetime) -> str | None:
    x = decide.ExitInputs(
        now=now,
        side="call",
        fill=2.00,
        filled_at=now - dt.timedelta(minutes=1),
        breakeven=False,
        invalidation=95.0,
        next_level=None,
        bid=2.05,
        quote_age_s=1.0,
        bars=[],
        tape=None,
        stalled=False,
        day_pnl=0.0,
        day_loss_latch=1e9,
        flatten=flatten,
    )
    return decide.exit_reason(x, sc.cfg())


@pytest.mark.parametrize(("when", "reason"), [("15:09:59", None), ("15:10:00", "flatten"), ("15:10:01", "flatten")])
def test_the_exit_rule_names_the_flatten_from_its_own_second(tmp_path: Path, when: str, reason: str | None) -> None:
    g = Rig(tmp_path)
    assert g.r.ck.flatten == e.hms("15:10:00")
    assert _exit_at(e.hms(when), g.r.ck.flatten) == reason


# ---- day.verify_flat (15:20) and day.critical (15:25); half day 12:20 and 12:25 -------------------------------------------
@pytest.mark.parametrize(
    ("when", "half", "checked"),
    [
        ("15:19:59", False, False),
        ("15:20:00", False, True),
        ("12:19:59", True, False),
        ("12:20:00", True, True),
    ],
)
def test_the_flat_check_runs_from_15_20_00_and_12_20_00_on_a_half_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, half: bool, checked: bool
) -> None:
    g = _held_at(tmp_path, monkeypatch, when, half=half)
    assert g.r.verified is checked
    assert ("options-clone:not-flat" in g.pages.keys()) is checked


@pytest.mark.parametrize(
    ("when", "half", "paged"),
    [
        ("15:22:00", False, False),
        ("15:24:59", False, False),
        ("15:25:00", False, True),
        ("15:25:01", False, True),
        ("15:40:00", False, True),
        ("12:24:59", True, False),
        ("12:25:00", True, True),
        ("12:40:00", True, True),
    ],
)
def test_a_position_still_open_at_15_25_00_pages_the_owner_to_close_it_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, half: bool, paged: bool
) -> None:
    g = _held_at(tmp_path, monkeypatch, when, half=half)
    critical = [x for x in g.pages.texts if x[0].startswith("options-clone-flatten-required-")]
    if paged:
        ((_, title, msg, prio),) = critical
        assert title == "Options clone: FLATTEN REQUIRED" and prio == 5
        assert ("12:25" if half else "15:25") in msg
    else:
        assert critical == []


def test_nothing_is_paged_at_15_25_when_no_position_is_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms("15:25:00")
    e.ready(g)
    e.poll(g, monkeypatch)
    assert g.pages.keys() == []


# ---- the expiry-day cut-offs: no opening from 14:30, the flatten at 14:45 -------------------------------------------------
@pytest.mark.parametrize(
    ("when", "half", "outcome"),
    [
        ("14:29:00", False, ENTERED),
        ("14:29:59", False, ENTERED),
        ("14:30:01", False, "expiry-day-cutoff"),
        ("14:31:00", False, "expiry-day-cutoff"),
        ("14:44:59", False, "expiry-day-cutoff"),
        ("14:45:00", False, "expiry-day-cutoff"),
        ("15:00:00", False, "expiry-day-cutoff"),
        ("11:29:59", True, ENTERED),  # a 13:00 close: 90 minutes before it
        ("11:30:01", True, "expiry-day-cutoff"),
    ],
)
def test_on_its_expiry_day_a_contract_is_not_opened_after_14_30(
    monkeypatch: pytest.MonkeyPatch, when: str, half: bool, outcome: str
) -> None:
    """The pure decision, which holds this rule in code whatever `day.last_entry` says (the runner's own window ends at
    the same minute, so only the decision function shows the cut-off past it)."""
    dec = e.decided(monkeypatch, e.inputs(e.hms(when), expiry_day=True, half_day=half))
    assert (e.reason(dec) or ENTERED) == outcome
    if outcome != ENTERED:
        assert dec.rec["signals"][0]["why"] == {"no_open_from": "11:30" if half else "14:30"}


@pytest.mark.xfail(
    strict=True,
    reason="src/quantdesk_options_clone/decide.py:207 refuses from 14:30:00 itself (`now >= expiry_no_open_from`); "
    "docs/differences.md:61 and decide.py:62 say nothing opens after 14:30, which leaves 14:30:00 open, as the "
    "session's own last entry is (runner.py:889). docs/gateway-contract.md:57 words it as the code has it",
)
def test_on_its_expiry_day_a_contract_may_still_be_opened_at_14_30_00_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    dec = e.decided(monkeypatch, e.inputs(e.hms("14:30:00"), expiry_day=True))
    assert e.reason(dec) is None


@pytest.mark.parametrize("when", ["14:30:01", "14:45:00", "15:00:00"])
def test_a_contract_that_does_not_expire_today_has_no_expiry_cut_off(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    assert e.reason(e.decided(monkeypatch, e.inputs(e.hms(when), expiry_day=False))) is None


def test_the_runner_holds_the_expiry_cut_off_when_its_own_window_is_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the session's last entry moved to 15:30 in the rig's clock, an expiring contract is still refused at
    14:30:01 and a later one is entered."""
    outcomes = {}
    for name, expiry in (("today", d.DAY), ("later", e.LATER)):
        g = Rig(tmp_path / name, "11:00")
        g.clock.t = e.hms("14:30:01")
        g.r.ck = dataclasses.replace(g.r.ck, last_entry=e.hms("15:30:00"))
        e.ready(g, expiry=expiry)
        outcomes[name] = e.line_reason(e.poll(g, monkeypatch)) or ENTERED
    assert outcomes == {"today": "expiry-day-cutoff", "later": ENTERED}


@pytest.mark.parametrize(
    ("when", "occ", "flattens"),
    [
        ("14:44:00", sc.OCC, False),
        ("14:44:59", sc.OCC, False),
        ("14:45:00", sc.OCC, True),
        ("14:45:01", sc.OCC, True),
        ("14:55:00", sc.OCC, True),
        ("14:45:00", e.OCC_LATER, False),  # a contract that does not expire today keeps 15:10
        ("14:55:00", e.OCC_LATER, False),
    ],
)
def test_on_its_expiry_day_a_position_is_flattened_from_14_45_00(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, occ: str, flattens: bool
) -> None:
    g = _held_at(tmp_path, monkeypatch, when, occ=occ)
    (p,) = g.r.plans
    assert g.r.expiry_day(p.symbol) is (occ == sc.OCC)
    if flattens:
        assert p.exit_reason == "flatten" and g.gw.kinds() == ["flatten"]
        assert g.gw.sent[0]["reason_code"] == "DNE_EXPIRY"  # the do-not-exercise flatten
    else:
        assert p.state == "open" and g.gw.sent == []


@pytest.mark.xfail(
    strict=True,
    reason="src/quantdesk_options_clone/decide.py:362 with decide.py:80-89: the flatten is first sent at 14:45:00, so "
    "the book cannot be flat by 14:45 as docs/differences.md:61 and decide.py:62 say; a poll at 14:44:50 sends nothing",
)
def test_on_its_expiry_day_the_flatten_is_out_before_14_45_so_the_book_is_flat_by_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _held_at(tmp_path, monkeypatch, "14:44:50", occ=sc.OCC)  # the last 10-second poll before 14:45
    assert g.gw.kinds() == ["flatten"]


@pytest.mark.parametrize(("when", "flattens"), [("11:44:59", False), ("11:45:00", True)])
def test_on_a_half_day_an_expiring_position_is_flattened_from_11_45_00(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, flattens: bool
) -> None:
    g = _held_at(tmp_path, monkeypatch, when, half=True, occ=sc.OCC)
    assert g.gw.kinds() == (["flatten"] if flattens else [])


def test_the_expiry_times_on_a_full_day_are_set_twice_and_the_earlier_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """14:30 and 14:45 are held as clock times (`EXPIRY_NO_OPEN_AT`, `EXPIRY_FLAT_AT`) and again as 90 and 75 minutes
    before the close; on a 16:00 close the two agree, so a later clock time alone changes nothing. Each is shown here
    with the other taken away."""
    full = sc.inputs().clock
    assert full.close == e.hms("16:00:00")
    assert decide.expiry_no_open_from(full) == e.hms("14:30:00") and decide.expiry_flat_by(full) == e.hms("14:45:00")
    with monkeypatch.context() as m:  # the clock times alone
        m.setattr(decide, "HALF_DAY_NO_OPEN_BEFORE_CLOSE", dt.timedelta(0))
        m.setattr(decide, "HALF_DAY_FLAT_BEFORE_CLOSE", dt.timedelta(0))
        assert decide.expiry_no_open_from(full) == e.hms("14:30:00")
        assert decide.expiry_flat_by(full) == e.hms("14:45:00")
        assert decide.flatten_at(full, True) == e.hms("14:45:00") and decide.flatten_at(full, False) == full.flatten
    with monkeypatch.context() as m:  # the close-relative offsets alone
        m.setattr(decide, "EXPIRY_NO_OPEN_AT", dt.time(15, 59))
        m.setattr(decide, "EXPIRY_FLAT_AT", dt.time(15, 59))
        assert decide.expiry_no_open_from(full) == e.hms("14:30:00")
        assert decide.expiry_flat_by(full) == e.hms("14:45:00")
