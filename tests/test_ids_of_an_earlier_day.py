"""An intent carries the day of its session in its id, and is taken on that day only. A trade that is carried into a later
session with an exit or an entry of an earlier one goes on under new ids. Tests named `guard_` pass without the change."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ids

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_runner_more import entering

NEXT = d.DAY + dt.timedelta(days=1)
OCC = "SPY261204C00100000"  # not expiring on either day
CLOSES = ("exit", "flatten")


def _of_today_only(g: Rig) -> None:
    """As `HttpGateway.submit` does before it sends."""
    real = g.gw.submit

    def submit(intent: Any) -> it.Ack:
        ids.verify_intent_id(intent, session_date=g.clock.t.date())
        return real(intent)

    g.gw.submit = submit  # type: ignore[method-assign]


def _step(g: Rig, polls: int = 1, bid: float = 1.0) -> None:
    for _ in range(polls):
        g.clock.advance(10)
        g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.quote(bid, symbol=OCC)
        g.r.step()


def _carried(tmp: Path, yesterday: str, record: str, sold: int = 0, held: int = 1) -> tuple[Rig, OptionPlan, str]:
    """The next day's engine, over a lot of which yesterday's last exit reads `record`."""
    g = Rig(tmp)
    g.minute_rows("11:00")
    p = g.open_plan(symbol=OCC)
    _of_today_only(g)
    if yesterday == "flatten":
        g.clock.t = sc.at("15:10", 2)
        g.sync()
    g.quote(1.0, symbol=OCC)
    g.r.step()
    old = p.exit_ids[-1]
    n = Rig(tmp, "09:25", day=NEXT)
    n.gw.statuses = dict(g.gw.statuses)
    n.gw.positions = [it.HeldPosition(OCC, held, "option", None, True, True, p.entry_id)] if held else []
    if record != "unknown":
        state, _, code = record.partition(":")
        n.gw.statuses[old] = it.IntentStatus(old, state, sold, 1.0 if sold else None, codes=(code,) if code else ())
    _of_today_only(n)
    n.r.arm()
    return n, n.r.plans[0], old


def _closes(g: Rig) -> list[dict[str, Any]]:
    return [x for x in g.gw.sent if x["kind"] in CLOSES]


RECORDS = ["pending", "unknown", "rejected:LEASE_EXPIRED", "rejected:BROKER_UNREADABLE", "working", "partially_filled"]


@pytest.mark.parametrize("yesterday", ["time", "flatten"])
@pytest.mark.parametrize("record", [*RECORDS, "cancelled"])
def test_an_exit_of_an_earlier_day_gives_way_to_one_of_today(tmp_path: Path, yesterday: str, record: str) -> None:
    g, p, old = _carried(tmp_path, yesterday, record)
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g)
    (sent,) = _closes(g)
    assert sent["intent_id"] != old and ids.parse_intent_id(sent["intent_id"])[1] == NEXT
    assert sent["qty"] == 1 and p.state == "exiting" and p.exit_ids == [old, sent["intent_id"]]


@pytest.mark.parametrize("yesterday", ["time", "flatten"])
@pytest.mark.parametrize("record", RECORDS)
@pytest.mark.parametrize("today", ["working", "pending", "unknown"])
def test_today_has_one_exit_at_a_time(tmp_path: Path, yesterday: str, record: str, today: str) -> None:
    """While the new one works, is held or has no known outcome, no other id goes out, save the one forced close."""
    g, p, _ = _carried(tmp_path, yesterday, record)
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g)
    new = p.exit_ids[-1]
    if today != "unknown":
        g.gw.statuses[new] = it.IntentStatus(new, today)
    _step(g, polls=12)
    assert {x["intent_id"] for x in _closes(g)} == {new}
    g.clock.t = sc.at("15:12", 0, NEXT)
    _step(g, polls=12)
    assert len({x["intent_id"] for x in _closes(g)}) <= 2
    assert today != "working" or len({x["intent_id"] for x in _closes(g)}) == 1


def test_what_the_earlier_exit_sells_after_all_is_booked_once(tmp_path: Path) -> None:
    g, p, old = _carried(tmp_path, "time", "working")
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g)
    new = p.exit_ids[-1]
    assert new != old
    g.gw.statuses[new] = it.IntentStatus(new, "rejected", codes=("NO_TRADE",))
    g.gw.statuses[old] = it.IntentStatus(old, "filled", 1, 1.2)
    g.gw.positions = []
    _step(g, polls=5)
    assert p.state == "closed" and p.exit_fill == 1.2 and p.own_qty == 0
    assert len({x["intent_id"] for x in _closes(g)}) == 1


@pytest.mark.parametrize("record", ["unknown", "working", "pending"])
def test_nothing_is_sold_when_the_account_holds_none(tmp_path: Path, record: str) -> None:
    g, _, _ = _carried(tmp_path, "time", record, held=0)
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g, polls=5)
    assert _closes(g) == []


@pytest.mark.parametrize("record", ["unknown", "working"])
def test_how_it_ended_is_waited_for_when_the_account_holds_none(tmp_path: Path, record: str) -> None:
    """The earlier exit may have sold it: its price is in that record, and the loss must not go missing."""
    g, p, old = _carried(tmp_path, "time", record, held=0)
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g, polls=5)
    assert p.state == "exiting" and _closes(g) == []
    g.gw.statuses[old] = it.IntentStatus(old, "filled", 1, 1.1)
    _step(g)
    assert p.state == "closed" and p.exit_fill == 1.1


def test_an_earlier_exit_that_sold_a_part_leaves_only_the_rest_to_sell(tmp_path: Path) -> None:
    g, p, _ = _carried(tmp_path, "time", "unknown")
    p.own_qty = 2  # one of them sold under the exit that is not found: the account holds the other
    g.clock.t = sc.at("10:00", 2, NEXT)
    _step(g)
    assert [x["qty"] for x in _closes(g)] == [1]


# ---- an entry of an earlier day --------------------------------------------------------------------------------------


def _entry_carried(tmp: Path) -> tuple[Rig, OptionPlan]:
    entering(Rig(tmp, "10:58"))
    g = Rig(tmp, "09:25", day=NEXT)
    _of_today_only(g)
    assert g.r.arm() is not None
    return g, g.r.plans[0]


def test_an_entry_of_an_earlier_day_that_never_arrived_ends_and_blocks_nothing(tmp_path: Path) -> None:
    """Its id is refused from the next day on, so it can open nothing any more, and the account holds none of it."""
    g, p = _entry_carried(tmp_path)
    g.clock.t = sc.at("11:30", 2, NEXT)
    _step(g, polls=5)
    assert p.state == "cancelled" and g.gw.sent == [] and not g.r.context().unknown_outstanding
    assert "gateway" not in g.r.off


def test_it_does_not_end_on_one_read_of_the_account(tmp_path: Path) -> None:
    g, p = _entry_carried(tmp_path)
    assert p.state == "entering" and g.r.context().unknown_outstanding


@pytest.mark.parametrize("why", ["held", "resolving", "account", "same-read"])
def test_it_stays_pending_while_anything_says_it_may_have_bought(tmp_path: Path, why: str) -> None:
    g, p = _entry_carried(tmp_path)
    if why == "held":
        g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id)]
    elif why == "resolving":
        g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "unknown", codes=("OUTCOME_UNKNOWN",), answer="unknown")
    elif why == "account":
        g.gw.account_down = True
    g.clock.t = sc.at("11:30", 2, NEXT)
    for _ in range(12):
        g.clock.advance(10)
        if why != "same-read":
            g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.r.step()
    assert p.state == "entering" and g.gw.sent == [] and g.r.context().unknown_outstanding
    assert len([k for k in g.pages.keys() if "entry-unknown" in k]) == (why != "account")


def test_a_fill_of_an_earlier_day_is_taken_over_and_closed(tmp_path: Path) -> None:
    g, p = _entry_carried(tmp_path)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("resting"))
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id)]
    g.clock.t = sc.at("15:12", 0, NEXT)
    _step(g, polls=2)
    assert p.fill == 1.5 and [x["kind"] for x in _closes(g)] == ["flatten"]
