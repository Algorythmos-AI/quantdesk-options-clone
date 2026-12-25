"""An entry whose own record cannot be had, whatever the reason, is said on one page, by the same time as one that is not found;
and the page to close by hand counts it when the account lists its contract."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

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
