"""What the engine does once, at a change of state, is not lost when the save of that change fails: the fill's record, its page and
the exit of a fill over the cap; the page of an exit that does not fill."""

from __future__ import annotations

from pathlib import Path

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk, _go, disk
from tests.test_runner_more import entering
from tests.test_t3_m3_blind_exit import _healthy

__all__ = ["disk"]  # the fixture


def _rows(g: Rig, event: str) -> int:
    return sum(r["event"] == event for r in ledger.read(g.journal.path))


@pytest.mark.parametrize("over", [False, True])
def test_a_fill_found_on_a_full_disk(tmp_path: Path, disk: Disk, over: bool) -> None:
    g = Rig(tmp_path, "10:58")
    entry = entering(g)
    price = float(g.r.cfg["contract"]["max_ask"]) + 0.5 if over else 1.5
    rests = it.ProtectionView("resting")
    g.gw.statuses[entry] = it.IntentStatus(entry, "filled", 1, price, protection=rests)
    p = g.r.plans[0]
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, entry)]
    disk.full = True
    assert _go(g, price) == 1
    assert _rows(g, "filled") == 1 and len([k for k in g.pages.keys() if ":entry-2026" in k]) == 1
    assert p.exit_reason == ("operational" if over else "") and ("fill-over-cap" in g.r.off) is over
    _go(g, price, 3)
    exits = g.gw.sent[1:]
    assert {d["kind"] for d in exits} == ({"flatten"} if over else set())
    assert {d["intent_id"] for d in exits} == set(p.exit_ids) and len(p.exit_ids) == over
    disk.full = False
    _go(g, price, 2)
    assert _rows(g, "filled") == 1 and len([k for k in g.pages.keys() if ":entry-2026" in k]) == 1


def test_an_entry_that_ended_unfilled_on_a_full_disk_is_journaled(tmp_path: Path, disk: Disk) -> None:
    g = Rig(tmp_path, "10:58")
    entry = entering(g)
    g.gw.statuses[entry] = it.IntentStatus(entry, "cancelled")
    disk.full = True
    assert _go(g, None, 2) == 2
    assert g.r.plans[0].state == "cancelled" and _rows(g, "entry_unfilled") == 1
    disk.full = False
    assert _go(g, None) == 0
    assert g.r.store.load_all()[0].state == "cancelled" and _rows(g, "entry_unfilled") == 1


def test_an_exit_that_does_not_fill_is_paged_on_a_full_disk(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    _go(g, 1.0)
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "working")
    disk.full = True
    _go(g, 1.0, 40)
    assert len([k for k in g.pages.keys() if "exit-failed" in k]) == 1 and g.gw.kinds() == ["exit"]


def test_an_exit_that_was_posted_unsaved_is_on_the_disk_once_it_is_back(tmp_path: Path, disk: Disk) -> None:
    """Also with no bid, whose marks would be saved: a restart must know of it."""
    g, p = _healthy(tmp_path)
    disk.full = True
    _go(g, None, 4)
    assert g.gw.sent
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "working")
    disk.full = False
    _go(g, None)
    (kept,) = g.r.store.load_all()
    assert kept.exit_ids == p.exit_ids and kept.state == "exiting" and kept.exit_posted_at == p.exit_posted_at


def test_the_time_of_a_post_is_saved_once_the_disk_is_back(tmp_path: Path, disk: Disk) -> None:
    """The disk fills after the exit itself was saved: only the time of its post is missing, and the poll says so."""
    g, p = _healthy(tmp_path)
    disk.full, disk.room = True, 2
    assert _go(g, None) == 1
    assert g.gw.kinds() == ["exit"] and p.exit_posted_at and not g.r.store.load_all()[0].exit_posted_at
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "working")
    disk.full = False
    assert _go(g, None) == 0
    assert g.r.store.load_all()[0].exit_posted_at == p.exit_posted_at


def test_a_part_that_was_sold_is_on_the_disk_once_it_is_back(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    p.own_qty = 2
    g.gw.positions = [it.HeldPosition(p.symbol, 2, "option", None, True, True, p.entry_id)]
    _go(g, None)
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "partially_filled", 1, 1.0)
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id)]
    disk.once = 1
    assert _go(g, None) == 1
    assert _go(g, None) == 0
    assert p.own_qty == 1 and g.r.store.load_all()[0].own_qty == 1
