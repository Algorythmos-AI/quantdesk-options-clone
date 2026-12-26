"""A forced close beside the bot's own exit, in the joined night (`test_fill_faults.py` has the night and its short form).

The bot's exit is posted at 10:28:50 and its sell rests at the broker over at least one poll of the service. At 10:29 the
bot's flatten time comes. Just before the bot's poll of that instant, and after the service's, the sell fills and the
stream tells the service. The broker's positions still list the lot for 2, 5 or 30 s.

`bot`: the bot is left alone. `bot_day_loss`: the bid is then so low that the day's loss stop calls for the forced close
too. `bot_no_price`: the sell is told as filled without its price for as long as the positions are late. `by_hand`: at that instant the forced close that the bot would make, with an id of its own, is
posted by the test. `bot_restarts`: the bot's process ends at 10:28:56 and the next one is up three seconds later, so its
first poll of 10:29 knows the exit from its disk alone. `service_restarts`: the service ends at 10:28:56 for 20 s, the sell
fills while nobody listens, and the next process takes the lease about 100 s later.

`ends_in_post`: the bot's process ends inside its exit's post. The service has taken the exit and the bot never sees the
answer. What the dying process still wrote is taken back, so the next one finds the disk of that instant. The sell fills
while the bot is down, and the next process starts, and polls, after the flatten time and before the service's next poll.
`ends_in_post_try_lost`: the first request of its first read of the exit's record gets no answer (the connection is cut,
no time passes) and the client's own second try does. `ends_in_post_read_lost`: all three tries of that first read get
none, and the read of its next poll does.

The broker is lax (it takes a sell with nothing held) or strict (it refuses one)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_options_clone import intents as it
from tests.night.test_fill_faults import FillNight, Prop, _show
from tests.night.test_offline_night import OCC

IN_POST = {"ends_in_post": 0, "ends_in_post_try_lost": 1, "ends_in_post_read_lost": 3}  # requests without an answer


class BotEnded(BaseException):
    """The bot's process ended here. Not an `Exception`: no handler in it may survive its own end."""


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
        self.unanswered = IN_POST.get(who, 0)
        self.polling = False  # the service polls in this instant
        self.taken: int | None = None  # the service's answer to the exit's post that the bot never saw
        self._files: dict[Path, bytes] = {}  # the bot's disk at the instant its process ended
        self.disk: list[dict[str, Any]] = []  # the plans on disk as the next process finds them
        self.first_poll: dict[str, Any] = {}  # of the next process
        self.exit_calls: list[tuple[str, str]] = []  # when and why the next process went to its one way out
        self.polls_at_fill = 0
        through = self.wire.handle_request

        def wire(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if (
                self.bot_up is not None
                and self.unanswered
                and self.disk
                and path.endswith(self.disk[0]["exit_ids"][-1])
            ):
                self.unanswered -= 1
                self.api_log.append((self.clock(), request.method, path, 0))
                raise httpx.ReadError("connection reset", request=request)
            answer = through(request)
            if who in IN_POST and self.taken is None and request.method == "POST" and path.endswith("/intents"):
                if json.loads(request.read())["kind"] == "exit":
                    self.taken = answer.status_code
                    self.posts.append((self._t(self.clock()), "exit", "taken, the answer lost", None))
                    self._files = {f: f.read_bytes() for f in (self.tmp / "bot").rglob("*") if f.is_file()}
                    raise BotEnded
            return answer

        self.wire.handle_request = wire  # type: ignore[method-assign]
        steps = [(self.at("10:27", 30), 1.80), (self.at("10:28", 50), 1.38)]
        self.script.bid_paths[OCC] = self._bid(steps)
        self.rig.sender.confirm_polls = 20  # as in production; the rig gives up after 4
        self.cancels_confirmed_after(3.0)  # so at 10:29 the sell is younger than the 10 s it is given
        positions = self.b.positions

        def late() -> list[Any]:
            rows: list[Any] = positions()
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

    def _sell_fills(self) -> bool:
        works = [x for x in self._sells() if self.x.statuses.can_fill(x.status)]
        if self.sold_at is not None or not works or self.clock() < self.at("10:29"):
            return False
        self.row = next(p for p in self.b.positions() if p.symbol == OCC)
        self.sold_at, self.polls_at_fill = self.clock(), self.seen.gateway_polls
        self.b.fill(works[0].id, str(works[0].limit), None)  # the stream's event goes to the service at once
        return True

    def instant(self, poll: bool) -> Exception | None:
        self.polling = poll
        return super().instant(poll)

    def bot_starts(self) -> None:
        again = self._bot_until is not None and self.clock() >= self._bot_until
        if again and self.who in IN_POST:
            if self.polling:  # not in an instant in which the service polls before the bot does
                return
            self._sell_fills()  # the bot is still down
        if again:
            self.disk = [json.loads(f.read_text()) for f in sorted((self.tmp / "bot" / "state").rglob("plan_*.json"))]
        super().bot_starts()
        if again and self.r is not None:
            leave = self.r.exit

            def told(p: Any, reason: str, *a: Any) -> None:
                self.exit_calls.append((self._t(self.clock()), reason))
                leave(p, reason, *a)

            self.r.exit = told  # type: ignore[method-assign,assignment]

    def bot_step(self) -> None:
        if self.who not in IN_POST and self._sell_fills() and self.who == "by_hand":
            self._post_by_hand()
        if self.bot_up is not None and not self.first_poll:
            assert self.r is not None
            (p,) = self.r.plans
            self.first_poll = {
                "at": self.clock(),
                "flatten_due": self.r.flatten_for(p),
                "state": p.state,
                "service_polls_since_the_fill": self.seen.gateway_polls - self.polls_at_fill,
            }
        try:
            super().bot_step()
        except BotEnded:
            for f in [f for f in (self.tmp / "bot").rglob("*") if f.is_file() and f not in self._files]:
                f.unlink()
            for f, was in self._files.items():
                f.write_bytes(was)
            self.bot_died = self.clock()
            self._bot_until = max(self.clock(), self.at("10:29"))
            self.r = self.next_step = self.next_beat = None

    def restarted_in_the_gap(self) -> None:
        """The ground of a night in which the bot restarts: it was down between its exit's post and its first read of the
        exit's record, and at its first poll a forced close was due while the service had not polled since the fill."""
        assert self.bot_died is not None and self.bot_up is not None and self.sold_at is not None
        (plan,) = self.disk
        (exit_id,) = plan["exit_ids"]  # its id and its document were on disk before the post
        reads = [
            (at, status) for at, method, path, status in self.api_log if method == "GET" and path.endswith(exit_id)
        ]
        first = self.first_poll
        print(f"  down: {self._t(self.bot_died)} to {self._t(self.bot_up)}; first poll {self._t(first['at'])}")
        print(f"  flatten due: {self._t(first['flatten_due'])}; way out: {self.exit_calls}")
        print(f"  reads of the exit's record: {[(self._t(at), status) for at, status in reads]}")
        print(f"  notes on disk: {[x[1] for x in plan['notes']]}; service polls between: {first}")
        ground = {
            "on disk": plan["state"] == "exiting" and plan["sent_docs"][exit_id]["kind"] == "exit",
            "never read before": bool(reads) and reads[0][0] >= first["at"] >= self.bot_up > self.bot_died,
            "forced close due": first["at"] >= first["flatten_due"] and first["state"] == "exiting",
            "asked for as such": bool(self.exit_calls) and self.exit_calls[0][1] == "flatten",
            "before the service's poll": first["service_polls_since_the_fill"] == 0,
        }
        if self.who in IN_POST:
            lost = IN_POST[self.who]
            ground |= {
                "taken, the answer never seen": self.taken in (200, 202)
                and not {"exit-not-out-yet", "submit-unknown", "exit-refused"} & {x[1] for x in plan["notes"]},
                "filled while down": self.bot_died < self.sold_at <= self.bot_up,
                "reads lost, then answered": [status for _, status in reads][: lost + 1] == [0] * lost + [200],
            }
        if not all(ground.values()):
            pytest.fail(f"not the gap that was meant: {[k for k, v in ground.items() if not v]}")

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
    if (who == "bot_restarts" or who in IN_POST) != (n.bot_up is not None) or (who == "service_restarts") != (
        len(n.lease_at) == 1
    ):
        pytest.fail("the restart did not happen as named")
    if n.bot_up is not None:
        n.restarted_in_the_gap()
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
@pytest.mark.parametrize(("who", "late_s"), [("bot_restarts", 5.0), ("bot_restarts", 30.0), ("service_restarts", 30.0)])
def test_c_the_same_with_a_restart(tmp_path: Path, record_property: Prop, who: str, lax: bool, late_s: float) -> None:
    _one_sell(tmp_path, record_property, who, lax, late_s, 1)


@pytest.mark.parametrize("late_s", [5.0, 30.0])
@LAX
@pytest.mark.parametrize("who", list(IN_POST))
def test_c_the_bot_ends_inside_its_own_exits_post(
    tmp_path: Path, record_property: Prop, who: str, lax: bool, late_s: float
) -> None:
    _one_sell(tmp_path, record_property, who, lax, late_s, 1)
