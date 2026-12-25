"""No entry goes out while a plan cannot be saved: not beside an open trade whose save fails, not one that could not be saved itself,
and not one posted again because its outcome is unknown."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk, _go, _pages, disk
from tests.test_runner_more import entering
from tests.test_t3_m3_blind_exit import _healthy

__all__ = ["disk"]  # the fixture


def test_with_a_trade_open_no_entry_is_looked_for_while_its_save_fails(
    tmp_path: Path, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    g, _ = _healthy(tmp_path)
    looked: list[Any] = []
    monkeypatch.setattr(g.r, "look_for_entries", lambda *a: looked.append(a))
    disk.full = True
    _go(g, 1.6, 4)
    assert looked == []
    disk.full = False
    _go(g, 1.6)
    assert len(looked) == 1


@pytest.mark.parametrize("room", [0, 1])
def test_an_entry_that_could_not_be_saved_does_not_go_out_on_a_full_disk(tmp_path: Path, disk: Disk, room: int) -> None:
    """Neither in its own poll nor in a later one. `room`: the saves of the entry that still succeed. Without its document it
    was never posted, and has ended; with it, it goes out when the disk is back in time."""
    g = Rig(tmp_path, "10:58")
    disk.full, disk.room = True, room
    with pytest.raises(OSError):
        entering(g)
    _go(g, None, 5)
    assert g.gw.sent == [] and g.r.plans[0].state == ("rejected", "entering")[room]
    disk.full = False
    _go(g, None)
    assert [d["intent_id"] for d in g.gw.sent] == [g.r.plans[0].entry_id] * room


def test_an_entry_whose_answer_was_lost_is_not_posted_again_on_a_full_disk(tmp_path: Path, disk: Disk) -> None:
    g = Rig(tmp_path, "10:58")
    g.gw.lose_sends = True
    entry = entering(g)
    assert len(g.gw.sent) == 1
    disk.full, g.gw.lose_sends = True, False
    assert _go(g, None, 3) == 3
    assert len(g.gw.sent) == 1 and len(_pages(g)) == 1
    disk.full = False
    assert _go(g, None) == 0
    assert [d["intent_id"] for d in g.gw.sent] == [entry, entry]


def test_nor_by_the_arm_of_a_restart(tmp_path: Path, disk: Disk) -> None:
    g = Rig(tmp_path, "10:58")
    g.gw.lose_sends = True
    entry = entering(g)
    disk.full, g.gw.lose_sends = True, False
    g2 = Rig(tmp_path, "10:58")
    g2.gw = g2.r.gateway = g2.r.book.g = g.gw
    with pytest.raises(OSError):
        g2.r.arm()
    _go(g2, None, 2)
    assert len(g.gw.sent) == 1 and g2.r.plans[0].state == "entering"
    disk.full = False
    _go(g2, None)
    assert [d["intent_id"] for d in g.gw.sent] == [entry, entry]


# ---- an entry that was never posted ends -------------------------------------------------------------


def _next(tmp: Path, day: int, hhmm: str = "09:40") -> Rig:
    g = Rig(tmp, hhmm, dt.date(2026, 12, day))
    g.r.arm()
    return g


def _on_disk(g: Rig) -> list[str]:
    return [p.state for p in g.r.store.load_all()]


@pytest.mark.parametrize("room", [0, 1])
@pytest.mark.parametrize("polls", [0, 3])
@pytest.mark.parametrize("day", [2, 3])
def test_one_without_its_document_blocks_no_entry_after_a_restart(
    tmp_path: Path, disk: Disk, room: int, polls: int, day: int
) -> None:
    """The engine stops at the failed save, or some polls after it; the next one starts on a good disk."""
    g = Rig(tmp_path, "10:58")
    disk.full, disk.room = True, room
    with pytest.raises(OSError):
        entering(g)
    _go(g, None, polls)
    disk.full = False
    g2 = _next(tmp_path, day, "11:05" if day == 2 else "09:40")
    assert g2.gw.sent == [] and not g2.r.context().unknown_outstanding
    assert [p.state for p in g2.r.plans] == _on_disk(g2) == ["rejected"] * room


def test_one_without_its_document_is_ended_on_the_disk_once_it_is_back(tmp_path: Path, disk: Disk) -> None:
    g = Rig(tmp_path, "10:58")
    disk.full = True
    with pytest.raises(OSError):
        entering(g)
    _go(g, None, 3)
    disk.full = False
    assert _go(g, None, 2) == 0
    assert _on_disk(g) == ["rejected"] and not g.r.context().unknown_outstanding and g.gw.sent == []


@pytest.mark.parametrize("polls", [12, 200])
def test_one_that_was_never_posted_ends_when_its_time_is_up(tmp_path: Path, disk: Disk, polls: int) -> None:
    """Its document is there and the disk is back, but its signal is over."""
    g = Rig(tmp_path, "10:58")
    disk.full, disk.room = True, 1
    with pytest.raises(OSError):
        entering(g)
    _go(g, None, polls)
    disk.full = False
    _go(g, None, 12)
    assert g.gw.sent == [] and g.r.plans[0].state == "rejected" and _on_disk(g) == ["rejected"]
    assert not g.r.context().unknown_outstanding and not [k for k in g.pages.keys() if "overrun" in k]
    assert g.clock.t >= g.r.entry_deadline(g.r.plans[0])


def test_one_whose_answer_was_lost_is_only_read_once_its_time_is_up(tmp_path: Path, disk: Disk) -> None:
    """It may be at the order service, so it stays pending; posted now, one that is not there would open a trade late."""
    g = Rig(tmp_path, "10:58")
    g.gw.lose_sends = True
    entry = entering(g)
    disk.full, g.gw.lose_sends = True, False
    _go(g, None, 30)
    disk.full = False
    _go(g, None)
    assert [d["intent_id"] for d in g.gw.sent] == [entry]
    assert g.r.plans[0].state == "entering" and g.r.context().unknown_outstanding


def test_guard_after_a_restart_one_with_its_document_goes_by_the_contract(tmp_path: Path, disk: Disk) -> None:
    """The new engine cannot tell whether it was posted. Its time is up, so it is read, and keeps every new entry off."""
    g = Rig(tmp_path, "10:58")
    g.gw.lose_sends = True
    entry = entering(g)
    g2 = _next(tmp_path, 2, "11:30")
    assert g2.gw.sent == [] and [p.entry_id for p in g2.r.plans if p.state == "entering"] == [entry]
    assert g2.r.context().unknown_outstanding


def test_guard_one_without_its_document_that_the_order_service_knows_is_its_own_record(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:58")
    entry = entering(g)
    p = g.r.plans[0]
    p.sent_docs = {}
    g.gw.statuses[entry] = it.IntentStatus(entry, "filled", 1, 1.5, protection=it.ProtectionView("resting"))
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, entry)]
    _go(g, 1.5)
    assert p.state == "open"


def test_no_plan_on_disk_holds_the_document_of_an_entry_that_was_not_posted(tmp_path: Path, disk: Disk) -> None:
    """An engine that starts from it could not tell it from one whose answer was lost."""
    g = Rig(tmp_path, "10:58")
    disk.full, disk.room = True, 1
    with pytest.raises(OSError):
        entering(g)
    disk.full, disk.once = False, 1
    assert _go(g, None) == 1
    assert g.gw.sent == [] and g.r.store.load_all()[0].sent_docs == {}
