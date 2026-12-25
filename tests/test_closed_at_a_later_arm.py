"""A trade of an earlier day that the reconcile of the next arm finds closed gets its `trade_closed` row and its exit page, once."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests.rig import Rig

NEXT = dt.date(2026, 12, 3)
STOPPED = it.ProtectionView("filled", 1, 1.05, None)


def _next_day(tmp: Path, state: str = "open") -> tuple[Rig, OptionPlan]:
    p = Rig(tmp / "before", "15:59").open_plan()
    p.state = state
    PlanStore(tmp / "state" / "plans").save(p)
    return _engine(tmp, "09:20"), p


def _engine(tmp: Path, hhmm: str) -> Rig:
    g = Rig(tmp, hhmm, NEXT)
    g.gw.positions = []
    iid = PlanStore(tmp / "state" / "plans").load_all()[0].entry_id
    g.gw.statuses[iid] = it.IntentStatus(iid, "filled", 1, 1.5, protection=STOPPED)
    return g


def _rows(g: Rig) -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == "trade_closed"]


def _exits(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "exit-2026" in k]


@pytest.mark.parametrize("state", ["open", "exiting"])
def test_it_is_booked_and_paged_once(tmp_path: Path, state: str) -> None:
    g, p = _next_day(tmp_path, state)
    g.r.arm()
    (row,) = _rows(g)
    assert row["trade_id"] == p.trade_id and row["pnl"] < 0 and row["counts"] is True
    assert len(_exits(g)) == 1 and not [k for k in g.pages.keys() if "entry-2026" in k]
    assert g.r.plans[0].recorded and g.r.pnl_view()[1] < 0
    again = _engine(tmp_path, "09:25")
    again.r.arm()
    assert len(_rows(again)) == 1 and _exits(again) == []


def test_a_gateway_that_is_back_only_at_a_later_try_books_it_then(tmp_path: Path) -> None:
    g, _ = _next_day(tmp_path)
    g.gw.account_down = True
    g.r.arm()
    assert _rows(g) == [] and _exits(g) == []
    g.gw.account_down = False
    g.clock.advance(61)
    g.sync()
    g.r.step()
    assert len(_rows(g)) == 1 and len(_exits(g)) == 1


def test_a_page_that_was_lost_between_the_row_and_the_page_goes_at_the_next_start(tmp_path: Path) -> None:
    g, _ = _next_day(tmp_path)
    setattr(g.r, "exit_page", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stopped here")))
    g.r.arm()
    assert len(_rows(g)) == 1 and _exits(g) == []
    again = _engine(tmp_path, "09:25")
    again.r.arm()
    assert len(_rows(again)) == 1 and len(_exits(again)) == 1


def test_guard_a_trade_that_closed_on_an_earlier_day_is_not_paged(tmp_path: Path) -> None:
    g, p = _next_day(tmp_path)
    p.state, p.exit_fill, p.exit_at, p.recorded = "closed", 1.05, "2026-12-02T15:30:00-05:00", True
    g.r.store.save(p)
    g.r.arm()
    assert _exits(g) == [] and _rows(g) == []


@pytest.mark.parametrize("late", [False, True])
def test_a_stop_whose_record_says_it_filled_the_day_before_is_booked_and_paged_too(tmp_path: Path, late: bool) -> None:
    g, p = _next_day(tmp_path)
    filled = it.ProtectionView("filled", 1, 1.05, "2026-12-02T15:59:30-05:00")
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=filled)
    g.gw.account_down = late
    g.r.arm()
    if late:
        g.gw.account_down = False
        g.clock.advance(61)
        g.sync()
        g.r.step()
    assert len(_rows(g)) == 1 and len(_exits(g)) == 1


def test_a_page_lost_after_the_row_goes_at_the_next_start_whatever_the_time_of_the_fill(tmp_path: Path) -> None:
    g, p = _next_day(tmp_path)
    filled = it.ProtectionView("filled", 1, 1.05, "2026-12-02T15:59:30-05:00")
    done = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=filled)
    g.gw.statuses[p.entry_id] = done
    setattr(g.r, "exit_page", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stopped here")))
    g.r.arm()
    assert len(_rows(g)) == 1 and _exits(g) == []
    for hhmm, pages in (("09:25", 1), ("09:28", 0)):
        again = _engine(tmp_path, hhmm)
        again.r.arm()
        assert len(_rows(again)) == 1 and len(_exits(again)) == pages


def test_a_close_of_the_day_before_that_got_no_row_then_is_paged_with_its_row(tmp_path: Path) -> None:
    g, p = _next_day(tmp_path)
    p.state, p.exit_fill, p.exit_at = "closed", 1.05, "2026-12-02T15:59:30-05:00"
    g.r.store.save(p)
    g.r.arm()
    assert len(_rows(g)) == 1 and len(_exits(g)) == 1


def test_guard_a_row_of_the_day_before_without_its_page_is_not_paged(tmp_path: Path) -> None:
    before = Rig(tmp_path, "15:59")
    p = before.open_plan()
    p.state, p.exit_fill, p.exit_at, p.recorded = "closed", 1.05, "2026-12-02T15:59:30-05:00", True
    before.r.store.save(p)
    before.r.write("trade_closed", trade_id=p.trade_id)
    g = _engine(tmp_path, "09:20")
    g.r.arm()
    assert len(_rows(g)) == 1 and _exits(g) == []


def test_guard_a_close_whose_row_is_of_the_day_before_gets_no_second_row_and_no_page(tmp_path: Path) -> None:
    """The row was written and the plan's own save was lost: the arm finds it open, and closes it again."""
    before = Rig(tmp_path, "15:59")
    p = before.open_plan()
    before.r.store.save(p)
    before.r.write("trade_closed", trade_id=p.trade_id)
    g = _engine(tmp_path, "09:20")
    g.r.arm()
    assert g.r.plans[0].state == "closed" and len(_rows(g)) == 1 and _exits(g) == []
