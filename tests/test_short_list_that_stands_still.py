"""A list of positions whose read time stands still counts once, however often it is given: it never proves that a lot is gone,
so the exit waits. That is said on one page after a few minutes, and no sale is made up."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from tests import scenario as sc
from tests.rig import Rig
from tests.test_t1_held_exit import HELD, _held
from tests.test_t3_m3_blind_exit import _healthy


def _stands_still(g: Rig) -> None:
    real, at = g.gw.account, g.clock.t
    setattr(g.gw, "account", lambda: dataclasses.replace(real(), positions_read_at=at))


def _polls(g: Rig, n: int, bid: float = 1.0) -> None:
    for _ in range(n):
        g.clock.advance(10)
        g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.quote(bid)
        g.r.step()


def _said(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "exit-failed" in k or "short-list" in k]


@pytest.mark.parametrize("how", list(HELD))
def test_a_held_exit_behind_it_is_paged_once(tmp_path: Path, how: str) -> None:
    g, p, xid = _held(tmp_path, how)
    _stands_still(g)
    g.gw.positions = []
    _polls(g, 10)
    assert _said(g) == []
    _polls(g, 50)
    assert len(_said(g)) == 1 and p.state == "exiting" and p.exit_ids == [xid]
    assert {d["intent_id"] for d in g.gw.sent if d["kind"] in ("exit", "flatten")} == {xid}


@pytest.mark.parametrize("bid", [1.0, 1.6])
def test_so_is_an_open_trade_behind_it(tmp_path: Path, bid: float) -> None:
    """No exit has gone out, or none is due."""
    g, p = _healthy(tmp_path)
    _polls(g, 1, 1.6)
    _stands_still(g)
    g.gw.positions = []
    _polls(g, 60, bid)
    assert len(_said(g)) == 1 and p.active and p.exit_ids == [] and p.symbol == sc.OCC
