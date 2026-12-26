"""A forced close beside the bot's own exit, in the joined night (`test_fill_faults.py` has the night and its short form).

The bot's exit is posted at 10:28:50 and its sell rests at the broker over at least one poll of the service. At 10:29 the
bot's flatten time comes. Just before the bot's poll of that instant, and after the service's, the sell fills and the
stream tells the service. The broker's positions still list the lot for 2, 5 or 30 s.

`bot`: the bot is left alone. `bot_day_loss`: the bid is then so low that the day's loss stop calls for the forced close
too. `bot_no_price`: the sell is told as filled without its price for as long as the positions are late. `by_hand`: at that instant the forced close that the bot would make, with an id of its own, is
posted by the test. `bot_restarts`: the bot's process ends at 10:28:56 and the next one is up three seconds later, so its
first poll of 10:29 knows the exit from its disk alone. `service_restarts`: the service ends at 10:28:56 for 20 s, the sell
fills while nobody listens, and the next process takes the lease about 100 s later. The broker is lax (it takes a sell with nothing held) or strict (it refuses one)."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from tests.night.test_fill_faults import OCC, FillNight, Prop, _show


class CloseNight(FillNight):
    def __init__(self, tmp: Path, late_s: float, lax: bool, who: str, contracts: int = 1) -> None:
        super().__init__(tmp, contracts)
        if who != "bot_day_loss":
            self.cfg["day"]["flatten"] = "10:29"
        self.late_s, self.who = late_s, who
        self.b.holds_lots_back = not lax
        self.polls_with_the_sell = 0
        self.sold_at: dt.datetime | None = None
        self.hand: tuple[str, tuple[str, ...], Any] | None = None  # the answer to the close posted by hand
        self.rows_late = 0
        steps = [(self.at("10:27", 30), 1.80), (self.at("10:28", 50), 1.38)]
        self.script.bid_paths[OCC] = self._bid(steps)
        self.rig.sender.confirm_polls = 20  # as in production; the rig gives up after 4
        self.cancels_confirmed_after(3.0)  # so at 10:29 the sell is younger than the 10 s it is given
        positions = self.b.positions

        def late() -> list[Any]:
            rows = positions()
            if self.sold_at is None or not self._late():
                return rows
            self.rows_late += 1
            return [p for p in rows if p.symbol != OCC] + [
                dataclasses.replace(self.row, qty=self.contracts, qty_available=self.contracts)
            ]

        self.b.positions = late
        view = self.b.view

        def seen(x: Any, nested: bool = False) -> Any:
            o = view(x, nested)
            if who == "bot_no_price" and x.side == "sell" and x.filled and self._late():
                return dataclasses.replace(o, filled_avg_price=None, raw={**o.raw, "filled_avg_price": None})
            return o

        self.b.view = seen
        if who == "bot_restarts":
            self.bot_dies_at(self.at("10:28", 56), 3.0)
        if who == "service_restarts":
            self.dies_at(self.at("10:28", 56), 20.0)

    def _late(self) -> bool:
        return self.sold_at is None or (self.clock() - self.sold_at).total_seconds() < self.late_s

    def _bid(self, steps: list[tuple[dt.datetime, float]]) -> Any:
        def bid(t: dt.datetime) -> float:
            if self.who == "bot_day_loss" and t >= self.at("10:29"):
                return 0.30  # over the day's loss limit on one contract; the stop's order is gone by then
            if self._sells() and self.sold_at is None:
                return 1.20  # under the exit's limit and over the stop: the sell rests
            return [1.38, *(px for at, px in steps if at <= t)][-1]

        return bid

    def _sells(self) -> list[Any]:
        return [x for x in self.b.orders.values() if x.side == "sell" and x.type == "limit"]

    def gateway_poll(self) -> Exception | None:
        failed = super().gateway_poll()
        if [x for x in self._sells() if self.x.statuses.can_fill(x.status)] and self.sold_at is None:
            self.polls_with_the_sell += 1
        return failed

    def bot_step(self) -> None:
        works = [x for x in self._sells() if self.x.statuses.can_fill(x.status)]
        if self.sold_at is None and works and self.clock() >= self.at("10:29"):
            self.row = next(p for p in self.b.positions() if p.symbol == OCC)
            self.sold_at = self.clock()
            self.b.fill(works[0].id, str(works[0].limit), None)  # the stream's event goes to the service at once
            if self.who == "by_hand":
                self._post_by_hand()
        super().bot_step()

    def _post_by_hand(self) -> None:
        assert self.r is not None
        (p,) = self.r.plans
        doc = it.exit_intent(
            account_ref=self.r.book.account_ref,
            session=self.day,
            root=p.root,
            occ=p.symbol,
            qty=self.contracts,
            reference=1.38,
            collar_pct=3.0,
            why="flatten",
            attempt=len(p.exit_ids),
            forced=True,
            now=self.clock(),
            expiry_day=True,
        )
        ack = self.gateway.submit(doc)
        self.hand = (ack.status, tuple(ack.codes), ack.flat)


def _one_sell(tmp_path: Path, record_property: Prop, who: str, lax: bool, late_s: float, contracts: int) -> None:
    n = CloseNight(tmp_path, late_s, lax, who, contracts)
    n.whole()
    told = _show(
        n, record_property, f"C {who} {'lax' if lax else 'strict'} {contracts} lot(s), positions {late_s:g} s late"
    )
    placed = [(x["at"][11:19], x["type"], x["qty"]) for x in n.seen.placed if x["side"] == "sell"]
    print(f"  asked of the broker: {placed}\n  service polls with the sell working: {n.polls_with_the_sell}")
    print(f"  sold at: {n._t(n.sold_at)}; old rows given: {n.rows_late}; by hand: {n.hand}")
    if n.sold_at is None or not n.polls_with_the_sell:
        pytest.fail("the sell did not rest over a poll of the service")
    if (who == "bot_restarts") != (n.bot_up is not None) or (who == "service_restarts") != (len(n.lease_at) == 1):
        pytest.fail("the restart did not happen as named")
    if who == "by_hand" and n.hand is None:
        pytest.fail("no forced close was posted")
    told_flatten = [x for x in n.posts if x[1] == "flatten"]
    assert len(told_flatten) == (
        1 if who == "by_hand" else 0
    )  # the bot reads its own exit's record first: it is filled
    assert len([x for x in placed if x[1] == "limit"]) == 1  # no second sell is even asked for
    assert n.seen.violations == []
    assert [k for _, k, _, _ in n.posts].count("exit") == 1
    assert told["plans"][0][0] == "closed" and n.eod == 0
    assert n.flat() and sum(int(f.qty) for f in n.b.fill_log if f.side == "sell") == contracts


LAX = pytest.mark.parametrize("lax", [True, False], ids=["lax", "strict"])


@pytest.mark.parametrize("late_s", [2.0, 5.0, 30.0])
@LAX
@pytest.mark.parametrize("who", ["bot", "bot_day_loss", "bot_no_price", "by_hand"])
def test_c_a_forced_close_beside_the_bots_own_exit(
    tmp_path: Path, record_property: Prop, who: str, lax: bool, late_s: float
) -> None:
    _one_sell(tmp_path, record_property, who, lax, late_s, 1)


@pytest.mark.parametrize("late_s", [5.0, 30.0])
@LAX
@pytest.mark.parametrize("who", ["bot", "by_hand"])
def test_c_the_same_with_two_contracts(
    tmp_path: Path, record_property: Prop, who: str, lax: bool, late_s: float
) -> None:
    _one_sell(tmp_path, record_property, who, lax, late_s, 2)


@LAX
@pytest.mark.parametrize("who", ["bot_restarts", "service_restarts"])
def test_c_the_same_with_a_restart(tmp_path: Path, record_property: Prop, who: str, lax: bool) -> None:
    _one_sell(tmp_path, record_property, who, lax, 30.0, 1)
