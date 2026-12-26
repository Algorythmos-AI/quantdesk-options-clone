"""An entry whose own record cannot be had, whatever the reason, is said on one page, by the same time as one that is not found;
and the page to close by hand counts it when the account lists its contract."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig
from tests.test_runner_more import _poll, entering


def _raise(_x: str) -> it.IntentStatus:
    raise it.GatewayError("status read: http 500")


def _unreadable(x: str) -> it.IntentStatus:
    raise it.RecordUnreadable(None)


def _part(x: str) -> it.IntentStatus:
    return it.IntentStatus(x, "filled", 1, None, protection=it.ProtectionView("resting"))


BAD: dict[str, Callable[[str], it.IntentStatus]] = {
    "http-500": _raise,
    "unreadable": _unreadable,
    "no-price": _part,
    "404": lambda x: it.IntentStatus(x, "unknown"),
}


def _rig(tmp: Path, how: str, held: bool) -> Rig:
    g = Rig(tmp, "10:58")
    iid = entering(g)
    if held:
        g.gw.positions = [it.HeldPosition(g.r.plans[0].symbol, 1, "option", 1.5, True, True, iid)]
    real = g.gw.status
    setattr(g.gw, "status", lambda x: BAD[how](x) if x == iid else real(x))
    return g


def _to(g: Rig, hhmm: str, every: float = 10) -> None:
    while g.clock.t < sc.at(hhmm):
        _poll(g, every)


def _pages(g: Rig, what: str) -> list[str]:
    return [k for k in g.pages.keys() if what in k]


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("how", BAD)
def test_it_is_paged_once_by_the_same_time(tmp_path: Path, how: str, held: bool) -> None:
    g = _rig(tmp_path, how, held)
    ends = g.r.entry_deadline(g.r.plans[0])
    while (g.clock.t - ends).total_seconds() < 20:
        _poll(g)
    assert _pages(g, "entry-unknown") == []
    _poll(g, 20)
    assert len(_pages(g, "entry-unknown")) == 1
    _to(g, "11:30")
    assert len(_pages(g, "entry-unknown")) == 1 and [d for d in g.gw.sent if d["kind"] == "entry"] == g.gw.sent


@pytest.mark.parametrize("how", BAD)
def test_the_page_to_close_by_hand_counts_a_lot_the_account_lists(tmp_path: Path, how: str) -> None:
    g = _rig(tmp_path, how, held=True)
    g.clock.t = sc.at("15:24")
    _to(g, "15:26")
    assert len(_pages(g, "flatten-required")) == 1


@pytest.mark.parametrize("how", BAD)
def test_guard_it_does_not_count_one_the_account_does_not_list(tmp_path: Path, how: str) -> None:
    g = _rig(tmp_path, how, held=False)
    g.clock.t = sc.at("15:24")
    _to(g, "15:26")
    assert _pages(g, "flatten-required") == []


# ---- a named limit (docs/differences.md): the lot is not taken over from the account's word. What that rests on.


def _again(g: Rig, tmp: Path, hhmm: str, how: str | None) -> Rig:
    """The engine starts again at `hhmm` over the same files and the same order service; `how`: what its record still does."""
    n = Rig(tmp, hhmm)
    n.gw = n.r.gateway = n.r.book.g = g.gw
    iid = g.r.plans[0].entry_id
    if how is None:
        _back(n, iid)
    n.sync()
    n.r.arm()
    return n


def _back(g: Rig, iid: str) -> None:
    """The record of the entry can be read again: it filled at its true price."""
    g.gw.__dict__.pop("status", None)
    at = sc.at("10:59").isoformat()
    g.gw.statuses[iid] = it.IntentStatus(iid, "filled", 1, 1.47, at, "", it.ProtectionView("resting"))


def _kinds(g: Rig) -> list[str]:
    return [str(d["kind"]) for d in g.gw.sent]


def _rows(g: Rig, event: str) -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == event]


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("how", BAD)
def test_limit_for_an_hour_nothing_goes_out_but_the_entry_and_each_page_once(
    tmp_path: Path, how: str, again: bool
) -> None:
    """No second buy, and nothing that takes the stop at the broker away: no cancel, no exit, no new stop."""
    g = _rig(tmp_path, how, held=True)
    _to(g, "11:20", 60)
    said = g.pages.keys()
    if again:
        g = _again(g, tmp_path, "11:21", how)
    _to(g, "12:20", 60)
    said += g.pages.keys() if again else []
    assert set(_kinds(g)) == {"entry"} and len({d["intent_id"] for d in g.gw.sent}) == 1
    # only one that is not found is posted again, under its one id, for as long as `_may_repost` allows
    assert len(g.gw.sent) == 1 or how == "404"
    n = len(g.gw.sent)
    for _ in range(3):
        _poll(g, 60)
    assert len(g.gw.sent) == n
    assert len([k for k in said if "entry-unknown" in k]) == 1
    (p,) = g.r.plans
    assert p.state == "entering" and g.r.context().unknown_outstanding  # which holds every new entry back


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("how", BAD)
def test_limit_the_page_to_close_by_hand_goes_out_once_a_process(tmp_path: Path, how: str, again: bool) -> None:
    """After a restart it goes again under the same key, as for any open trade: the api lets a key through once a day."""
    g = _rig(tmp_path, how, held=True)
    g.clock.t = sc.at("15:20")
    _to(g, "15:40", 60)
    assert len(_pages(g, "flatten-required")) == 1
    if again:
        g = _again(g, tmp_path, "15:41", how)
        _to(g, "15:50", 60)
        assert _pages(g, "flatten-required") == ["options-clone:flatten-required"]
    assert set(_kinds(g)) == {"entry"}


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("hhmm", ["12:00", "15:12"])
@pytest.mark.parametrize("how", BAD)
def test_limit_when_the_record_is_back_it_is_a_trade_like_any_other(
    tmp_path: Path, how: str, hhmm: str, again: bool
) -> None:
    g = _rig(tmp_path, how, held=True)
    iid = g.r.plans[0].entry_id
    _to(g, "11:05", 60)
    g.clock.t = sc.at(hhmm)
    if again:
        g = _again(g, tmp_path, hhmm, None)
    else:
        _back(g, iid)
    _poll(g, 10, bid=1.47)
    (p,) = g.r.plans
    assert p.fill == 1.47 and p.own_qty == 1
    assert len(_rows(g, "filled")) == (
        0 if again else 1
    )  # found while arming: the plan and `trade_closed` have the price
    if p.state == "open":
        _poll(g, 10, bid=0.9)
    (xid,) = p.exit_ids
    assert p.state == "exiting"
    g.gw.statuses[xid] = it.IntentStatus(xid, "filled", 1, 0.9, g.clock.t.isoformat())
    g.gw.positions = []
    for _ in range(3):
        _poll(g)
    (row,) = _rows(g, "trade_closed")
    assert p.state == "closed" and (row["fill"], row["exit_fill"]) == (1.47, 0.9)
    assert _kinds(g).count("entry") == len([d for d in g.gw.sent if d["intent_id"] == iid]) and p.own_qty == 0
