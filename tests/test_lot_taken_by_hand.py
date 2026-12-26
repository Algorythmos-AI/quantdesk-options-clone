"""A lot is booked as taken by hand only when two reads of the account in a row, each with a broker positions time of its own, show
fewer contracts than the engine's. One short list books nothing and sends nothing. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable
from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import _healthy
from tests.test_trade_over_record_unread import OVER, Record, _go
from tests.test_unreadable_record import _pages

OPEN = {**OVER, "state": "open", "legs": []}  # no stop rests


def _held(p: OptionPlan, qty: int = 1) -> list[it.HeldPosition]:
    return [it.HeldPosition(p.symbol, qty, "option", None, True, True, p.entry_id)]


def _rests(g: Rig, p: OptionPlan) -> None:
    """The entry's record is good and says that its stop rests: none is sent again."""
    rests = it.ProtectionView("resting")
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=rests)


def _by_hand(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "by-hand" in k]


@pytest.mark.parametrize("bid", [1.0, 1.6])  # an exit is due, or none
def test_one_empty_list_books_and_sends_nothing_and_the_exit_goes_out_after_it(tmp_path: Path, bid: float) -> None:
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OPEN)
    g.gw.positions = []
    _go(g, 1, bid)
    assert g.gw.sent == [] and p.active and _by_hand(g) == []
    g.gw.positions = _held(p)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("resting"))
    _go(g, 1, 1.0)
    assert g.gw.kinds()[-1] == "exit" and p.state == "exiting"


def test_two_in_a_row_are_a_lot_taken_by_hand(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _rests(g, p)
    g.gw.positions = []
    _go(g, 1)
    assert p.active
    _go(g, 1)
    assert p.state == "unresolved" and g.gw.sent == [] and len(_by_hand(g)) == 1


def test_a_list_between_them_that_shows_the_lot_starts_the_count_again(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _rests(g, p)
    for _ in range(3):
        g.gw.positions = []
        _go(g, 1, 1.6)
        g.gw.positions = _held(p)
        _go(g, 1, 1.6)
    g.gw.positions = []
    _go(g, 1)
    assert p.active and _by_hand(g) == []


def test_so_does_a_read_that_failed(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _rests(g, p)
    g.gw.positions = []
    _go(g, 1)
    g.gw.account_down = True
    _go(g, 1)
    g.gw.account_down = False
    _go(g, 1)
    assert p.active
    _go(g, 1)
    assert p.state == "unresolved"


@pytest.mark.parametrize("kept", ["same-time", "no-time", "older"])
def test_a_kept_answer_is_not_a_second_one(tmp_path: Path, kept: str) -> None:
    g, p = _healthy(tmp_path)
    _rests(g, p)
    g.gw.positions = []
    real, start = g.gw.account, g.clock.t
    polls = [0]

    def account() -> it.AccountView:
        polls[0] += 1
        at = {"same-time": start, "no-time": None, "older": start - dt.timedelta(seconds=polls[0])}[kept]
        return dataclasses.replace(real(), positions_read_at=at)

    setattr(g.gw, "account", account)
    _go(g, 12)
    assert p.active and g.gw.sent == [] and _by_hand(g) == []
    setattr(g.gw, "account", real)
    _go(g, 2)
    assert p.state == "unresolved"


def test_guard_an_exit_refused_for_want_of_a_trade_needs_one_read(tmp_path: Path) -> None:
    """The order service itself says, in the same poll, that it has no such trade: that is the second word."""
    g, p = _healthy(tmp_path)
    _go(g, 1)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "rejected", code="NO_TRADE", codes=("NO_TRADE",), answer="refused")
    g.gw.positions = []
    _go(g, 1)
    assert p.state == "unresolved" and g.gw.kinds() == ["exit"]


@pytest.mark.parametrize("record", ["damaged", "not-had"])
def test_with_an_unread_record_the_exit_goes_on_for_what_is_held(tmp_path: Path, record: str) -> None:
    g, p = _healthy(tmp_path)
    p.own_qty = 2
    g.gw.positions = _held(p, 1)
    if record == "damaged":
        Record(g.gw, p.entry_id, OPEN, legs=None)
    else:
        real = g.gw.status

        def status(intent: str) -> it.IntentStatus:
            if intent == p.entry_id:
                raise it.GatewayError("status read: http 500")
            return real(intent)

        setattr(g.gw, "status", status)
    _go(g, 4)
    assert {d["qty"] for d in g.gw.sent} == {1} and len({d["intent_id"] for d in g.gw.sent}) == 1
    assert p.state == "exiting" and _by_hand(g) == [] and len(_pages(g)) == 1


def test_with_a_good_record_a_part_of_the_lot_missing_twice_is_taken_by_hand(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    p.own_qty = 2
    g.gw.positions = _held(p, 1)
    Record(g.gw, p.entry_id, OPEN)
    _go(g, 1)
    assert p.active and g.gw.sent == []
    _go(g, 1)
    assert p.state == "unresolved" and g.gw.sent == []


def test_an_arm_that_reads_an_empty_list_sends_no_stop(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    Record(g.gw, p.entry_id, OPEN)
    g.gw.positions = []
    assert g.r.connect_at_arm() is True and g.gw.sent == [] and p.state == "open"


def _lists(g: Rig, p: OptionPlan, empty: Callable[[int], bool]) -> list[int]:
    """The account's list by the number of its read, each read a second later than the one before; every exit ends unfilled."""
    real, status, reads = g.gw.account, g.gw.status, [0]

    def account() -> it.AccountView:
        reads[0] += 1
        rows = () if empty(reads[0]) else tuple(_held(p))
        return dataclasses.replace(real(), positions=rows, positions_read_at=g.gw.now + dt.timedelta(seconds=reads[0]))

    setattr(g.gw, "account", account)
    setattr(g.gw, "status", lambda i: status(i) if i == p.entry_id else it.IntentStatus(i, "cancelled"))
    return reads


def test_the_two_reads_of_the_poll_at_1520_are_not_two_in_a_row(tmp_path: Path) -> None:
    """The list is empty during that one poll only, and the lot is still held: it goes on being sold."""
    g, p = _healthy(tmp_path)
    _rests(g, p)
    g.clock.t = sc.at("15:09") - dt.timedelta(seconds=10)
    _lists(g, p, lambda _n: sc.at("15:20") <= g.clock.t < sc.at("15:20") + dt.timedelta(seconds=10))
    while g.clock.t < sc.at("15:20"):
        _go(g, 1, 1.6)
    assert g.r.verified and p.active and _by_hand(g) == []
    sent = len(p.exit_ids)
    _go(g, 12, 1.6)
    assert p.active and len(p.exit_ids) > sent


def test_guard_a_flat_check_that_lists_the_lot_starts_the_count_again(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _rests(g, p)
    g.clock.t = sc.at("15:19") + dt.timedelta(seconds=50) - dt.timedelta(seconds=10)
    reads = _lists(
        g, p, lambda n: n in (2, 4)
    )  # the polls of 15:20:00 and 15:20:10; the check's own read is between them
    _go(g, 3, 1.6)
    assert reads[0] == 4 and g.r.verified and p.active and _by_hand(g) == [] and not g.r.short_twice(p)
