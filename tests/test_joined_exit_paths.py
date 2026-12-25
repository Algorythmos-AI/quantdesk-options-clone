"""The exit rules of two changes, together: a held exit is posted again and gives way once to a forced close; and an exit is saved
with its document, goes out on a full disk, and is never booked from a record that cannot be read whole. Each test is a case that
neither change had alone. Those named `guard_` also hold when one side's lines are taken as they were."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import Disk
from tests.test_runner_more import _exit_started, _poll
from tests.test_t1_held_exit import HELD, _ask, _held, _says


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


def _account(g: Rig, held: int) -> None:
    g.gw.positions = [it.HeldPosition(sc.OCC, held, "option", None, True, True)] if held else []


def _asks(g: Rig, p: OptionPlan, polls: int, reason: str = "flatten", held: int | None = 1) -> int:
    """How many of the polls failed on the disk."""
    failed = 0
    for _ in range(polls):
        try:
            _ask(g, p, reason, held)
        except OSError:
            failed += 1
    return failed


def _restart(g: Rig) -> OptionPlan:
    g.r.plans = g.r.book.store.load_all()
    for kept in (g.r.book.in_part, g.r.book.unreadable, g.r.unsaved, g.r.book.unposted, g.r.book.unknown):
        kept.clear()
    (p,) = g.r.plans
    return p


def _no_answer(_x: str) -> it.IntentStatus:
    raise it.GatewayError("status read: http 500")


def _damaged(_x: str) -> it.IntentStatus:
    raise it.RecordUnreadable()


def _no_price(x: str) -> it.IntentStatus:
    return it.IntentStatus(x, "filled", 1, None)


UNREAD: dict[str, Callable[[str], it.IntentStatus]] = {
    "no-answer": _no_answer,
    "damaged": _damaged,
    "sold-without-a-price": _no_price,
}


def _unread(g: Rig, xid: str, how: str) -> Callable[[], None]:
    """The record of `xid` as `how` has it, until the function given back is called."""
    real = g.gw.status
    bad = [True]
    setattr(g.gw, "status", lambda x: UNREAD[how](x) if x == xid and bad[0] else real(x))
    return lambda: bad.__setitem__(0, False)


def _flattens(g: Rig) -> list[dict[str, Any]]:
    return [d for d in g.gw.sent if d["kind"] == "flatten"]


# ---- a held exit, a forced close and a full disk -------------------------------------------------------------------------
@pytest.mark.parametrize("how", list(HELD))
def test_a_forced_close_takes_the_place_of_a_held_exit_on_a_full_disk(tmp_path: Path, disk: Disk, how: str) -> None:
    """The poll whose save of it failed sends nothing, the next one posts it: always one, and no wider."""
    g, p, xid = _held(tmp_path, how)
    disk.full = True
    assert _asks(g, p, 1) == 1 and _flattens(g) == []
    _asks(g, p, 1)
    (forced,) = _flattens(g)
    assert forced["order"]["limit_price"] == g.gw.sent[0]["order"]["limit_price"] and forced["qty"] == 1
    _says(g, forced["intent_id"], *HELD[how])
    _asks(g, p, 9)
    assert p.exit_ids == [xid, forced["intent_id"]] and p.exit_unsent == [xid]
    assert {d["intent_id"] for d in _flattens(g)} == {forced["intent_id"]}


@pytest.mark.parametrize("how", list(HELD))
def test_the_same_through_the_engines_own_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk: Disk, how: str
) -> None:
    g, p, xid = _held(tmp_path, how)
    monkeypatch.setattr(g.r, "flatten_for", lambda _p: g.clock.t)
    disk.full = True
    for _ in range(3):
        with contextlib.suppress(OSError):
            _poll(g)
    assert len({d["intent_id"] for d in _flattens(g)}) == 1 and len(p.exit_ids) == 2 and p.exit_unsent == [xid]
    disk.full = False
    _poll(g)
    (saved,) = g.r.book.store.load_all()
    assert saved.exit_ids == p.exit_ids and saved.exit_unsent == [xid]


def test_guard_a_held_exit_is_posted_again_on_a_full_disk(tmp_path: Path, disk: Disk) -> None:
    g, p, xid = _held(tmp_path)
    disk.full = True
    assert _asks(g, p, 4, "time") == 0
    assert [d["intent_id"] for d in g.gw.sent] == [xid] * 5 and p.exit_ids == [xid]


def test_no_write_holds_a_replaced_exit_without_the_one_that_took_its_place(tmp_path: Path, disk: Disk) -> None:
    """A restart between the two would otherwise count an exit as replaced that is still the only one."""
    g, p, xid = _held(tmp_path)
    disk.full, disk.room = True, 1
    _asks(g, p, 1)
    (saved,) = g.r.book.store.load_all()
    assert (saved.exit_ids, saved.exit_unsent) in (([xid], []), (p.exit_ids, [xid]))


def test_a_restart_that_does_not_know_of_the_forced_close_sends_one_no_wider(tmp_path: Path, disk: Disk) -> None:
    g, p, xid = _held(tmp_path)
    g.r.book.store.save(p)
    disk.full = True
    _asks(g, p, 2)
    assert len(_flattens(g)) == 1
    disk.full = False
    p = _restart(g)
    assert p.exit_ids == [xid]
    _asks(g, p, 1)
    last = _flattens(g)[-1]
    assert (p.exit_ids, p.exit_unsent) == ([xid, last["intent_id"]], [xid]) and last["qty"] == 1
    assert last["order"]["limit_price"] == g.gw.sent[0]["order"]["limit_price"]


def test_a_part_sold_late_by_the_replaced_exit_is_taken_once_though_the_save_failed(tmp_path: Path, disk: Disk) -> None:
    g, p, xid = _held(tmp_path, qty=3)
    _asks(g, p, 1, held=3)
    _says(g, xid, "cancelled", (), 1, 0.88)
    _says(g, p.exit_ids[-1], "cancelled")
    disk.full = True
    _asks(g, p, 8, held=2)
    assert p.own_qty == 2 and _flattens(g)[-1]["qty"] == 2 and len(p.exit_ids) == 3
    disk.full = False
    g.r.book.try_save(p)
    p = _restart(g)
    _asks(g, p, 2, held=2)
    assert p.own_qty == 2


# ---- a replaced exit that sold late, and whose record cannot be read whole -------------------------------------------------
@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("how", list(UNREAD))
@pytest.mark.parametrize("ended", ["refused", "cancelled"])
def test_a_late_sale_that_cannot_be_read_is_not_booked_until_it_can(
    tmp_path: Path, how: str, restarted: bool, ended: str
) -> None:
    g, p, xid = _held(tmp_path)
    _asks(g, p, 1)
    mended = _unread(g, xid, how)
    _says(g, p.exit_ids[-1], *(("rejected", ("NO_TRADE",)) if ended == "refused" else ("cancelled",)))
    if restarted:
        p = _restart(g)
    sent = len(g.gw.sent)
    _asks(g, p, 6, held=0)
    assert (p.state, p.own_qty, p.exit_fill) == ("exiting", 1, None) and len(g.gw.sent) == sent
    assert p.trade_id in g.r.book.unreadable  # what the runner pages
    _says(g, xid, "filled", (), 1, 0.88)
    mended()
    g.r.book.in_part.clear()  # as `sync_open` does at the start of every poll
    _asks(g, p, 1, held=0)
    assert (p.state, p.own_qty, p.exit_fill) == ("closed", 0, 0.88) and len(g.gw.sent) == sent


@pytest.mark.parametrize("how", list(UNREAD))
def test_an_earlier_exit_that_cannot_be_read_holds_back_no_forced_close(tmp_path: Path, how: str) -> None:
    """The account still holds a part: that part goes out, and never more than it."""
    g, p, xid = _held(tmp_path, qty=2)
    _asks(g, p, 1, held=2)
    _unread(g, xid, how)
    _says(g, p.exit_ids[-1], "cancelled")
    _asks(g, p, 4, held=1)
    assert len(p.exit_ids) == 3 and _flattens(g)[-1]["qty"] == 1 and p.own_qty == 2


def test_with_the_account_unread_too_nothing_is_guessed(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _asks(g, p, 1)
    _unread(g, xid, "no-answer")
    _says(g, p.exit_ids[-1], "cancelled")
    g.clock.advance(60)
    with pytest.raises(it.GatewayError):
        g.r.book.exit_now(p, "flatten", 0.9, None, False)
    assert len(p.exit_ids) == 2 and p.state == "exiting"


# ---- an id whose document was never saved ----------------------------------------------------------------------------------
def _without_a_document(g: Rig, p: OptionPlan) -> str:
    lost = p.entry_id[:-1] + "e"
    p.exit_ids.append(lost)
    return lost


@pytest.mark.parametrize("restarted", [False, True])
def test_a_forced_close_past_a_held_exit_and_an_id_without_a_document(tmp_path: Path, restarted: bool) -> None:
    g, p, xid = _held(tmp_path)
    _without_a_document(g, p)
    if restarted:
        g.r.book.store.save(p)
        p = _restart(g)
    _asks(g, p, 1)
    (forced,) = _flattens(g)
    assert (p.exit_ids, p.exit_unsent) == ([xid, forced["intent_id"]], [xid])
    assert forced["order"]["limit_price"] == g.gw.sent[0]["order"]["limit_price"]


def test_no_second_exit_goes_out_beside_a_held_one_when_the_id_after_it_was_never_posted(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _without_a_document(g, p)
    _asks(g, p, 3, "time")
    assert p.exit_ids == [xid] and {d["intent_id"] for d in g.gw.sent} == {xid} and len(g.gw.sent) == 4


@pytest.mark.parametrize("state", ["working", "unknown"])
def test_nor_beside_one_that_works_or_whose_outcome_is_not_known(tmp_path: Path, state: str) -> None:
    g, p, xid = _held(tmp_path)
    _says(g, xid, state)
    _without_a_document(g, p)
    _asks(g, p, 3)
    assert p.exit_ids == [xid] and {d["intent_id"] for d in g.gw.sent} == {xid}


def test_what_the_exit_before_it_sold_is_taken_before_new_lots_are_asked_for(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _without_a_document(g, p)
    _says(g, xid, "filled", (), 1, 0.88)
    _asks(g, p, 1, held=0)
    assert (p.state, p.exit_fill) == ("closed", 0.88) and len(g.gw.sent) == 1


def test_a_plan_of_an_earlier_version_with_such_an_id_credits_a_part_once(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    p.own_qty = 1  # two were held, and the earlier version has taken the one sold off already
    first = p.exit_ids[-1]
    _says(g, first, "cancelled", (), 1, 0.88)
    _without_a_document(g, p)
    g.r.book.store.save(p)
    path = g.r.book.store.path(p.trade_id)
    raw = json.loads(path.read_text())
    for name in ("exit_unsent", "exit_credits", "exit_settled"):
        raw.pop(name)
    raw["exit_credited_id"], raw["exit_credited_qty"] = first, 1
    path.write_text(json.dumps(raw))
    p = _restart(g)
    _asks(g, p, 1)
    assert (p.state, p.own_qty) == ("exiting", 1) and _flattens(g)[-1]["qty"] == 1
    _says(g, p.exit_ids[-1], "filled", (), 1, 0.8)
    _asks(g, p, 1, held=0)
    assert (p.state, p.own_qty, p.exit_fill) == ("closed", 0, 0.8)


# ---- the account's word on a trade with a held exit ------------------------------------------------------------------------
@pytest.mark.parametrize("reason", ["time", "flatten"])
def test_nothing_is_sent_for_a_held_exit_of_a_trade_that_is_over_and_cannot_be_read(
    tmp_path: Path, reason: str
) -> None:
    """`waits`: the entry's record, which tells how it ended, could not be read, and the account holds none."""
    g, p, xid = _held(tmp_path)
    _account(g, 0)
    _unread(g, p.entry_id, "damaged")
    sent = len(g.gw.sent)
    p.exit_reason = reason
    for _ in range(4):
        _poll(g)
    assert len(g.gw.sent) == sent and p.exit_ids == [xid] and p.state == "exiting"


def test_one_short_list_neither_replaces_a_held_exit_nor_books_the_trade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held exit is still posted again, as for any other reason; a second list decides."""
    g, p, xid = _held(tmp_path)
    twice = [False]
    monkeypatch.setattr(g.r.book, "short_twice", lambda _p: twice[0])
    _asks(g, p, 2, held=0)
    assert p.state == "exiting" and p.exit_ids == [xid] and [d["intent_id"] for d in g.gw.sent] == [xid] * 3
    assert p.exit_unsent == []
    _asks(g, p, 1, held=1)
    assert len(_flattens(g)) == 1 and p.exit_unsent == [xid]


def test_after_a_restart_only_the_forced_close_is_posted_again(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _asks(g, p, 1)
    forced = p.exit_ids[-1]
    _says(g, forced, *HELD["pending"])
    p = _restart(g)
    sent = len(g.gw.sent)
    _asks(g, p, 3)
    assert [d["intent_id"] for d in g.gw.sent[sent:]] == [forced] * 3 and p.exit_ids == [xid, forced]


# ---- three rules that no test held before ----------------------------------------------------------------------------------
def test_an_earlier_exit_that_is_not_found_is_not_had_and_the_trade_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two lists show none of the contract: the exit that is not found may be what sold it, so nothing is booked yet."""
    g, p, xid = _held(tmp_path)
    monkeypatch.setattr(g.r.book, "short_twice", lambda _p: True)
    _asks(g, p, 1)
    del g.gw.statuses[xid]
    _says(g, p.exit_ids[-1], "cancelled")
    sent = len(g.gw.sent)
    _asks(g, p, 6, held=0)
    assert p.state == "exiting" and len(g.gw.sent) == sent and p.trade_id in g.r.book.unreadable
    _says(g, xid, "filled", (), 1, 0.88)
    _asks(g, p, 1, held=0)
    assert (p.state, p.exit_fill) == ("closed", 0.88)


def test_a_held_exit_that_is_the_last_one_again_counts_as_replaced_once(tmp_path: Path) -> None:
    """Counted twice, the forced close after it would go out under a narrower collar than the exit it replaces."""
    g, p, xid = _held(tmp_path)
    _without_a_document(g, p)
    p.exit_unsent = [xid]
    _asks(g, p, 1)
    (forced,) = _flattens(g)
    assert p.exit_unsent == [xid] and p.exit_ids == [xid, forced["intent_id"]]
    assert forced["order"]["limit_price"] == g.gw.sent[0]["order"]["limit_price"]


def test_an_exit_that_was_never_posted_makes_no_other_wait(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    _says(g, p.exit_ids[-1], "cancelled")
    _without_a_document(g, p)
    p.exit_sent_at = g.clock.t.isoformat()  # of the one that was never posted
    sent = len(g.gw.sent)
    _ask(g, p, "time", 1)
    assert len(g.gw.sent) == sent + 1 and len(p.exit_ids) == 2


def test_what_a_replaced_exit_sells_after_all_is_booked_once_and_nothing_else_is_sold(tmp_path: Path) -> None:
    """On one narrow path the order service still runs the old one (held while its database was away, the trade's file not
    written, then a restart of it): one sell goes out, under the old id, and the new exit then finds no trade."""
    g, p, xid = _held(tmp_path)
    _asks(g, p, 1)
    new = p.exit_ids[-1]
    _says(g, xid, "filled", (), 1, 0.88)
    _says(g, new, "rejected", ("NO_TRADE",))
    sent = len(g.gw.sent)
    _asks(g, p, 4, held=0)
    assert (p.state, p.own_qty, p.exit_fill) == ("closed", 0, 0.88) and p.exit_credits == {xid: 1}
    assert len(g.gw.sent) == sent


def test_a_part_that_a_replaced_exit_sells_after_all_leaves_the_rest_to_the_new_one(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path, qty=2)
    _asks(g, p, 1, held=2)
    _says(g, xid, "cancelled", (), 1, 0.88)
    _says(g, p.exit_ids[-1], "cancelled")
    _asks(g, p, 4, held=1)
    assert p.own_qty == 1 and _flattens(g)[-1]["qty"] == 1 and p.exit_credits == {xid: 1}
