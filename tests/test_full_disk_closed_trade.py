"""A trade that closes while its plan cannot be saved is in the journal and paged the same day: one `trade_closed` row and one exit
page, also with a restart in between. It counts as recorded only once the disk has it."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk, _go, disk
from tests.test_t3_m3_blind_exit import _healthy

__all__ = ["disk"]  # the fixture

HOW = ["stop", "own-exit", "gateway-close", "by-hand"]
STATE = {"by-hand": "unresolved"}


def _rows(g: Rig) -> int:
    return sum(r["event"] == "trade_closed" for r in ledger.read(g.journal.path))


def _exits(g: Rig, kind: str = "exit") -> int:
    return len([k for k in g.pages.keys() if f":{kind}-2026" in k])


def _closes(g: Rig, p: OptionPlan, how: str) -> None:
    """From now on the order service says that the trade is over."""
    if how == "own-exit":
        _go(g, 1.0)
        x = p.exit_ids[-1]
        g.gw.statuses[x] = it.IntentStatus(x, "filled", 1, 1.05)
    elif how == "gateway-close":
        g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, gateway_close=(1, 1.05))
    elif how == "stop":
        sold = it.ProtectionView("filled", 1, 1.05, None)
        g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=sold)
    g.gw.positions = []


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("full", [1, 3, 8])
def test_it_is_booked_and_paged_once_the_same_day(tmp_path: Path, disk: Disk, how: str, full: int) -> None:
    g, p = _healthy(tmp_path)
    _closes(g, p, how)
    disk.full = True
    assert _go(g, 1.0, full) == full  # it goes on being told that the disk is full
    if full > 2:
        assert _rows(g) == 1 and _exits(g) == 1 and not p.recorded
    disk.full = False
    assert _go(g, 1.0, 5) == 0
    assert p.state == STATE.get(how, "closed") and p.recorded
    assert _rows(g) == 1 and _exits(g) == 1
    assert len([k for k in g.pages.keys() if "by-hand" in k]) == (how == "by-hand")
    (kept,) = g.r.store.load_all()
    assert kept.state == p.state and kept.recorded and kept.exit_fill == p.exit_fill


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("full", [1, 3])
@pytest.mark.parametrize("back", [True, False])
def test_a_restart_in_between_adds_no_row_and_no_page(
    tmp_path: Path, disk: Disk, how: str, full: int, back: bool
) -> None:
    """`back`: the disk is good again when the new engine starts, or only some polls later."""
    g, p = _healthy(tmp_path)
    _closes(g, p, how)
    disk.full = True
    _go(g, 1.0, full)
    disk.full = not back
    g2 = Rig(tmp_path)
    g2.clock.t = g.clock.t + dt.timedelta(seconds=10)
    g2.gw = g2.r.gateway = g2.r.book.g = g.gw
    g2.sync()
    try:
        g2.r.arm()
    except OSError:
        assert not back
    _go(g2, 1.0, 4)
    disk.full = False
    assert _go(g2, 1.0, 4) == 0
    assert _rows(g2) == 1 and _exits(g) + _exits(g2) == 1
    assert g2.r.plans[0].recorded and g2.r.store.load_all()[0].recorded


@pytest.mark.parametrize("how", HOW)
def test_a_trade_of_an_earlier_day_too(tmp_path: Path, disk: Disk, how: str) -> None:
    g, p = _healthy(tmp_path)
    p.date = "2026-12-01"
    _closes(g, p, how)
    disk.full = True
    _go(g, 1.0, 3)
    assert _rows(g) == 1 and _exits(g) == 1
    disk.full = False
    _go(g, 1.0, 3)
    assert _rows(g) == 1 and _exits(g) == 1 and g.r.store.load_all()[0].state == p.state


def test_guard_a_trade_booked_on_an_earlier_day_is_not_paged_from_a_full_disk(tmp_path: Path, disk: Disk) -> None:
    """Its row is of the day before: the arm sends no page for it, and neither do the polls that try to mark it recorded."""
    old, p = _healthy(tmp_path)
    p.state, p.own_qty, p.exit_fill, p.exit_at = "closed", 0, 1.05, old.clock.t.isoformat()
    old.r.store.save(p)
    old.journal.write("trade_closed", trade_id=p.trade_id)
    disk.full = True
    g = Rig(tmp_path, "09:40", dt.date(2026, 12, 3))
    g.r.arm()
    assert _go(g, None, 2) == 2 and _exits(g) == 0 and _rows(g) == 1
    disk.full = False
    _go(g, None, 2)
    assert _exits(g) == 0 and _rows(g) == 1


def test_guard_a_journal_that_is_back_gets_the_row_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The row, too, is written again until it is there."""
    g, p = _healthy(tmp_path)
    _closes(g, p, "stop")
    real = g.r.write
    monkeypatch.setattr(g.r, "write", lambda e, **k: False if e == "trade_closed" else real(e, **k))
    _go(g, 1.0, 3)
    assert not p.recorded and _exits(g) == 1
    monkeypatch.setattr(g.r, "write", real)
    _go(g, 1.0, 3)
    assert p.recorded and _rows(g) == 1 and _exits(g) == 1
