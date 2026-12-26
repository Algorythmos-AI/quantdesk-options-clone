"""A lot that is gone from the account while no record of the engine's says who sold it: the order service lists its own booked
fills, so a sale of ours sold it, by an exit that this engine has no record of (posted on a full disk, then a restart). What
the day came to is then not known, so no new entry is made for the rest of that day."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk, _go, disk
from tests.test_t3_m3_blind_exit import _healthy

__all__ = ["disk"]  # the fixture


def _gone(g: Rig, p: OptionPlan) -> None:
    g.gw.positions = []
    _go(g, 1.0, 2)
    assert p.state == "unresolved"


def test_it_is_named_as_a_sale_the_engine_has_no_record_of(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _gone(g, p)
    ((_, title, msg, prio),) = [x for x in g.pages.texts if "by-hand" in x[0]]
    assert "no record of" in title + msg and "sold by hand" not in title + msg
    assert "SPY" not in title + msg and prio == 5


def test_no_entry_is_made_for_the_rest_of_the_day(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    assert g.r.context().entries_off is None
    _gone(g, p)
    assert g.r.context().entries_off
    _go(g, 1.6, 3)
    assert g.r.context().entries_off


@pytest.mark.parametrize("day, off", [(d.DAY, True), (d.DAY + dt.timedelta(days=1), False)])
def test_nor_after_a_restart_on_that_day(tmp_path: Path, day: dt.date, off: bool) -> None:
    g, p = _healthy(tmp_path)
    _gone(g, p)
    n = Rig(tmp_path, "11:30", day=day)
    n.r.arm()
    assert ("result-unknown" in n.r.off) == off


def test_a_lot_of_an_earlier_day_counts_on_the_day_it_is_found_gone(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    g.r.store.save(p)
    n = Rig(tmp_path, "09:40", day=d.DAY + dt.timedelta(days=1))
    n.gw.statuses = g.gw.statuses
    n.r.arm()
    _go(n, 1.0, 3)
    assert n.r.plans[0].state == "unresolved" and "result-unknown" in n.r.off


def test_an_exit_posted_unsaved_that_sold_before_a_restart(tmp_path: Path, disk: Disk) -> None:
    """The whole way: a full disk, the exit goes out unsaved and fills, the engine starts again and does not know of it."""
    g, p = _healthy(tmp_path)
    g.r.store.save(p)
    disk.full = True
    g.clock.t = sc.at("15:12")
    _go(g, 1.0, 3)
    assert [x["kind"] for x in g.gw.sent][-1] == "flatten"
    disk.full = False
    n = Rig(tmp_path, "15:13")
    n.gw.statuses = {p.entry_id: g.gw.statuses[p.entry_id]}
    n.r.arm()
    _go(n, 1.0, 3)
    (q,) = n.r.plans
    assert q.state == "unresolved" and "result-unknown" in n.r.off and n.gw.sent == []


def test_guard_a_trade_whose_end_is_on_record_leaves_entries_on(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    g.gw.positions = []
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("filled", 1, 1.4)
    )
    _go(g, 1.6, 2)
    assert p.state == "closed" and g.r.context().entries_off is None
