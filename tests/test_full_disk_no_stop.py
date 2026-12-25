"""A trade with no stop at the broker on a disk that takes no write: what the engine cannot save about the stop comes after the exit
rules, never before them, and no stop is posted that could not be saved."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk, _go, _to, disk
from tests.test_t3_m3_blind_exit import _healthy

__all__ = ["disk"]  # the fixture


def _stop(g: Rig, p: OptionPlan, state: str, protected: bool) -> None:
    view = it.ProtectionView(state)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=view)
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, protected, p.entry_id)]


DUE = {"premium": 1.0, "target": 2.4, "flatten": 1.6}


@pytest.mark.parametrize("why", DUE)
@pytest.mark.parametrize("room", [0, 1])
def test_the_exit_is_decided_in_the_poll_that_is_due(tmp_path: Path, disk: Disk, why: str, room: int) -> None:
    """`room`: the save of "no stop since" still succeeds, and the one of the new stop fails."""
    g, p = _healthy(tmp_path)
    _stop(g, p, "missing", False)
    if why == "flatten":
        _to(g, "15:10")
    disk.full, disk.room = True, room
    assert _go(g, DUE[why]) == 1
    assert (p.state, p.exit_reason) == ("exiting", why)
    _go(g, DUE[why], 5)
    assert g.gw.kinds()[0] in ("exit", "flatten") and len({d["intent_id"] for d in g.gw.sent}) == 1


@pytest.mark.parametrize("state", ["resting", "none"])
def test_nor_does_a_stop_that_rests_again_hold_the_exit_back(tmp_path: Path, disk: Disk, state: str) -> None:
    """`none`: the account does not say, and the order service has nothing to tell yet."""
    g, p = _healthy(tmp_path)
    p.unprotected_since = g.clock.t.isoformat()
    _stop(g, p, state, True)
    if state == "none":
        g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, False, False, p.entry_id)]
        p.filled_at = g.clock.t.isoformat()
    disk.full = True
    _go(g, 1.0)
    assert (p.state, p.exit_reason, p.unprotected_since) == ("exiting", "premium", "")


@pytest.mark.parametrize("full", [1, 2, 4])
def test_a_stop_that_could_not_be_saved_is_not_posted_and_leaves_no_trace(
    tmp_path: Path, disk: Disk, full: int
) -> None:
    """The next poll that can save it posts it, as the first of its number."""
    g, p = _healthy(tmp_path)
    _stop(g, p, "missing", False)
    seq = p.seq
    disk.full = True
    assert _go(g, 1.6, full) == full
    assert g.gw.sent == [] and p.state == "open"
    assert (p.protect_id, p.protect_sent, p.protect_sent_at, p.seq, p.sent_docs) == ("", 0, "", seq, {})
    disk.full = False
    assert _go(g, 1.6) == 0
    (doc,) = g.gw.sent
    assert doc["kind"] == "protect" and p.protect_id == doc["intent_id"] and p.protect_sent == 1
    assert p.sent_docs == {p.protect_id: doc} and p.seq == seq + 1


def test_no_write_holds_the_id_of_a_stop_without_its_document(tmp_path: Path, disk: Disk) -> None:
    """An engine that stops between the two would wait for a stop that was never posted."""
    g, p = _healthy(tmp_path)
    _stop(g, p, "missing", False)
    disk.full, disk.room = True, 2
    _go(g, 1.6)
    (kept,) = g.r.store.load_all()
    assert not kept.protect_id or kept.protect_id in kept.sent_docs


def test_a_trade_with_no_stop_is_closed_after_a_minute_as_on_a_good_disk(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    _stop(g, p, "missing", False)
    disk.full = True
    start = g.clock.t
    while p.state == "open":
        _go(g, 1.6)
    assert p.exit_reason == "protect-failed" and g.clock.t - start <= dt.timedelta(seconds=80)


def test_a_stop_given_up_closes_the_trade_in_the_same_poll(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    _stop(g, p, "given_up", False)
    disk.full = True
    assert _go(g, 1.6) == 1
    assert (p.state, p.exit_reason) == ("exiting", "protect-failed")


@pytest.mark.parametrize("state", ["resting", "none"])
def test_a_stop_that_rests_again_is_no_error_to_the_book(tmp_path: Path, disk: Disk, state: str) -> None:
    g, p = _healthy(tmp_path)
    p.unprotected_since = g.clock.t.isoformat()
    _stop(g, p, state, True)
    p.filled_at = g.clock.t.isoformat()
    disk.full = True
    assert g.r.book.sync_open(p, True if state == "resting" else None, 1) is None
    assert p.unprotected_since == "" and g.r.unsaved == {p.trade_id}


def test_a_stop_that_could_not_be_saved_is_reported_though_the_next_save_works(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    p.unprotected_since = g.clock.t.isoformat()
    _stop(g, p, "missing", False)
    disk.once = 1
    assert _go(g, 1.6) == 1
    assert g.gw.sent == [] and p.protect_sent == 0
