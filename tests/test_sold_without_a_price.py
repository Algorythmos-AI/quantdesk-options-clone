"""A record that says a lot was sold and gives no price above 0 for it is as good as unread: the trade is never booked without its
price. It waits, is paged, and is booked by the first record that has the price. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import _healthy
from tests.test_trade_over_record_unread import CLOSE, OVER, STOP, Record, _booked, _go, _waits
from tests.test_unreadable_record import _pages

NO_PRICE: list[Any] = [None, 0, 0.0, -1.0, float("nan"), float("inf")]


@pytest.mark.parametrize("price", NO_PRICE, ids=str)
@pytest.mark.parametrize("codes", [[], "x"], ids=["codes-good", "codes-damaged"])
@pytest.mark.parametrize("leg", ["stop", "gateway-close"])
def test_a_stop_or_a_gateway_close_waits_for_its_price(tmp_path: Path, leg: str, codes: Any, price: Any) -> None:
    g, p = _healthy(tmp_path)
    sold = STOP if leg == "stop" else CLOSE
    record = Record(g.gw, p.entry_id, {**OVER, "legs": [sold]}, codes=codes, legs=[{**sold, "avg_price": price}])
    g.gw.positions = []
    _go(g, 12)
    _waits(g, p)
    record.mended()
    _go(g, 1)
    assert g.gw.sent == []
    _booked(g, p)


@pytest.mark.parametrize("price", NO_PRICE, ids=str)
def test_a_stop_that_was_sent_again_waits_for_its_price(tmp_path: Path, price: Any) -> None:
    g, p = _healthy(tmp_path)
    p.protect_id, p.protect_sent = p.entry_id[:-1] + "f", 1
    p.protect_sent_at = (g.clock.t - dt.timedelta(minutes=10)).isoformat()
    Record(g.gw, p.entry_id, {**OVER, "state": "exiting", "legs": []})
    whole = {**OVER, "kind": "protect", "state": "done"}
    record = Record(g.gw, p.protect_id, whole, legs=[{**STOP, "avg_price": price}])
    g.gw.positions = []
    _go(g, 12)
    _waits(g, p)
    record.mended()
    _go(g, 1)
    assert g.gw.sent == []
    _booked(g, p)


@pytest.mark.parametrize("held", [0, 1])
@pytest.mark.parametrize("price", NO_PRICE, ids=str)
def test_an_exit_of_its_own_waits_for_its_price(tmp_path: Path, price: Any, held: int) -> None:
    g, p = _healthy(tmp_path)
    _go(g, 1)
    whole = {**OVER, "kind": "exit", "state": "done", "legs": [{**CLOSE, "kind": "exit"}]}
    record = Record(g.gw, p.exit_ids[0], whole, legs=[{**CLOSE, "kind": "exit", "avg_price": price}])
    if not held:
        g.gw.positions = []
    _go(g, 12)
    _waits(g, p, ["exit"])
    record.mended()
    _go(g, 1)
    assert g.gw.kinds() == ["exit"]
    _booked(g, p)


def test_one_price_of_two_is_no_price(tmp_path: Path) -> None:
    """An average over a leg without a price would be a price too low."""
    g, p = _healthy(tmp_path)
    _go(g, 1)
    p.own_qty = 2
    legs = [{**CLOSE, "kind": "exit"}, {**CLOSE, "kind": "exit", "avg_price": None}]
    Record(g.gw, p.exit_ids[0], {**OVER, "kind": "exit", "state": "done"}, legs=legs)
    g.gw.positions = []
    _go(g, 12)
    _waits(g, p, ["exit"])


def test_an_entry_that_filled_and_was_stopped_without_a_price_is_open_and_waits(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.state, p.fill, p.filled_at, p.own_qty, p.signal_bar, p.quoted_ask = "entering", None, "", 0, "11:00", 1.53
    record = Record(g.gw, p.entry_id, OVER, legs=[{**STOP, "avg_price": None}])
    g.gw.positions = []
    _go(g, 3)
    now = dataclasses.asdict(p)
    assert (now["state"], now["fill"]) == ("open", 1.5) and g.gw.sent == [] and len(_pages(g)) == 1
    record.mended()
    _go(g, 1)
    assert dataclasses.asdict(p)["state"] == "closed" and p.exit_fill == 1.05


def test_guard_a_leg_that_sold_nothing_needs_no_price(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    rests = {**STOP, "state": "oto_leg", "broker_status": "new", "filled_qty": 0, "avg_price": None}
    Record(g.gw, p.entry_id, {**OVER, "state": "open", "legs": [rests]})
    _go(g, 3, 1.6)
    assert p.state == "open" and _pages(g) == [] and "exit" not in g.gw.kinds()


def test_guard_the_reader_itself_still_tells_what_the_record_says() -> None:
    s = it.parse_status("x", {**OVER, "legs": [{**CLOSE, "avg_price": None}]})
    assert s.gateway_close == (1, None)
