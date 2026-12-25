"""No entry goes out while a plan cannot be saved: not beside an open trade whose save fails, not one that could not be saved itself,
and not one posted again because its outcome is unknown."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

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
    """Neither in its own poll nor in a later one. `room`: the saves of the entry that still succeed."""
    g = Rig(tmp_path, "10:58")
    disk.full, disk.room = True, room
    with pytest.raises(OSError):
        entering(g)
    _go(g, None, 5)
    assert g.gw.sent == [] and g.r.plans[0].state == "entering"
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
