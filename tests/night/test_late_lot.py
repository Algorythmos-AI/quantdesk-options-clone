"""The bot's own exit while the broker shows the lot as free late: 5 s after the stop's cancel, or never. An exit then
waits for the lot inside the bot's own post, and the bot's client gives up after its read timeout.

The joined night serves a post at once and to its end, however long that takes. Here the client gives up at its timeout,
counted from the moment it asked, and the order service goes on with the post, as its own thread does: until it is done
(`busy`) every other request that needs its lock waits, a request that was given up while it waited is still served, a
poll of the service that is due takes its turn, and nothing at the broker happens twice. A read of the state gets the
kept answer after a second, as in the service. The heartbeat goes by the clock and not by the bot's poll: it has a thread
of its own. One contract; every call to the broker takes `call_s`, a cancel lands `cancel_s` after it was asked."""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_options_clone.intents import ENGINE
from tests.night import joined
from tests.night.test_fill_faults import UNTIL, Prop, _show
from tests.night.test_offline_night import OCC
from tests.night.test_unread_stop import FIRST_POST, UnreadStop

CALLS = ("account", "positions", "position", "open_orders", "orders_since", "get", "get_by_client_id", "place")
NEVER = 1e9
STATE_WAIT_S = 1.0  # the service's STATE_LOCK_S
GATEWAY_POLL_S = 2.0
STOP_HIT = "10:37"  # a lot that is never free: here the bid falls through the stop, which ends the trade


class LateLot(UnreadStop):
    def __init__(self, tmp: Path, why: str, late: float, cancel_s: float, call_s: float, top: str) -> None:
        super().__init__(tmp, why, 0.0)
        self.first = self.at(FIRST_POST[why][:5])
        self.late, self.cancel_s, self.call_s, self.top = late, cancel_s, call_s, top
        self.busy, self.poll_due = self.clock(), self.clock()
        self.beating = False
        self.polls: list[tuple[dt.datetime, dt.datetime]] = []
        # what was asked: when it came in, method, path, the id's end, when the service was done, did the bot give up
        self.asked: list[tuple[dt.datetime, str, str, str, dt.datetime, bool]] = []
        self.beats: list[dt.datetime] = []
        self.touched: list[dt.datetime] = []
        self.kills: list[tuple[str, str]] = []
        self.came: dt.datetime | None = None
        self.hidden_free = 0  # reads of the position that held the free lot back
        self.free: list[tuple[float, int]] = []
        self.due: dict[str, dt.datetime] = {}
        self.spans: list[tuple[str, dt.datetime]] = []
        self.kept: list[tuple[float, Any]] = []
        self.rig.sender.confirm_polls = 20  # production's
        self.rig.gw.hb.monotonic = self._epoch
        path = self.script.bid_paths[OCC]
        if late >= NEVER:
            self.script.bid_paths[OCC] = lambda t: 0.60 if t >= self.at(STOP_HIT) else path(t)
        self._broker()
        self._client()
        self._keep_log()
        self.clock.on_sleep += [self.land, self.comes, self.heartbeat_thread, self.sample, self.told_by_page]
        touch = self.beat.touch

        def touched() -> None:
            self.touched.append(self.clock())
            touch()

        self.beat.touch = touched  # type: ignore[method-assign]

    # ---- the broker
    def _slow(self) -> bool:
        return bool(self.clock() >= self.first - dt.timedelta(seconds=30))

    def _broker(self) -> None:
        b: Any = self.b

        def shown(p: Any) -> Any:
            if p is None or p.symbol != OCC:
                return p
            free = min(self.shown_free(), p.qty)
            self.hidden_free += free < min(self.free[-1][1], p.qty)
            return dataclasses.replace(p, qty_available=free)

        def timed(name: str) -> None:
            real = getattr(b, name)

            def call(*a: Any, **k: Any) -> Any:
                if self._slow():
                    self.clock.sleep(self.call_s)
                out = real(*a, **k)
                self.land()
                return out

            setattr(b, name, call)

        for name in CALLS:
            timed(name)
        one, every, cancel = b.position, b.positions, b.cancel
        b.position = lambda s: shown(one(s))
        b.positions = lambda *a, **k: [shown(p) for p in every(*a, **k)]

        def late_cancel(oid: str, **k: Any) -> None:
            self.clock.sleep(self.call_s if self._slow() else 0)
            if self.cancel_s and self._slow() and self.x.statuses.can_fill(b.orders[oid].status):
                self.due.setdefault(oid, self.clock() + dt.timedelta(seconds=self.cancel_s))
                return
            cancel(oid, **k)
            self.land()

        b.cancel = late_cancel

    def land(self) -> None:
        """The cancels that have landed by now, and how many lots are free since when."""
        if self.clock() < self.busy:
            return
        for oid, at in list(self.due.items()):
            if self.clock() >= at:
                del self.due[oid]
                self.b._cancel_now(self.b.orders[oid])
        held = int(self.b.pos.get(OCC, [0])[0])
        n = max(held - sum(x.qty - x.filled for x in self.b.working(OCC) if x.side == "sell" and x.status != "held"), 0)
        if not self.free or self.free[-1][1] != n:
            self.free.append((self._epoch(), n))

    def shown_free(self) -> int:
        """The fewest lots that were free at any moment of the last `late` seconds."""
        self.land()
        since = self._epoch() - self.late
        before = [n for at, n in self.free if at <= since][-1:]
        return min([*before, *(n for at, n in self.free if at > since)], default=0)

    # ---- the bot's client and the service's lock
    def _client(self) -> None:
        through = self.wire.handle_request

        def ask(q: httpx.Request) -> httpx.Response:
            path, came = q.url.path, self.clock()
            if path.endswith("/heartbeat"):
                self.beats.append(came)
                return through(q)
            if not path.startswith(joined.LOCKED_ROUTES):
                return through(q)
            limit = joined._read_timeout(q)
            self.busy, self.wire.free_at = max(self.busy, self.wire.free_at or self.busy), None
            if self.busy > came and self.poll_due < came:  # the service's own poll stands in the line before this
                self.clock.t = self.busy
                self.gateway_poll()
                self.busy = self.clock()
            if path.startswith("/v1/state/") and (self.busy - came).total_seconds() > STATE_WAIT_S:
                self.clock.t = came + dt.timedelta(seconds=STATE_WAIT_S)
                if (kept := self.kept_then()) is not None:
                    return httpx.Response(200, json=kept)
            self.clock.t = max(came, self.busy)
            if came < self.busy:  # what the broker did in this time is done
                self.land()
            answer = through(q)
            done, gives_up = self.clock(), came + dt.timedelta(seconds=limit)
            late = done > gives_up
            end = json.loads(q.read())["intent_id"][-6:] if q.method == "POST" else path[-6:]
            self.asked.append((came, q.method, path.split("/")[2] if "/v1/" in path else path, end, done, late))
            if not late:
                return answer
            self.busy, self.clock.t = done, gives_up
            raise httpx.ReadTimeout("no answer yet", request=q)

        self.wire.handle_request = ask  # type: ignore[method-assign,assignment]

    def _keep_log(self) -> None:
        """Every state answer the service kept, and when it kept none any more."""
        gw: Any = self.rig.gw

        def logged(name: str) -> None:
            real = getattr(gw, name)

            def call(*a: Any) -> None:
                real(*a)
                self.kept.append((self._epoch(), gw._kept.get(ENGINE)))

            setattr(gw, name, call)

        for name in ("_keep", "_drop_kept", "_drop_kept_on_kill"):
            logged(name)

    def kept_then(self) -> Any:
        """The service's kept answer as it was at this moment: what it does later in the same post is not in it."""
        gw: Any = self.rig.gw
        now, was = gw._kept, [k for at, k in self.kept if at <= self._epoch()][-1:]
        gw._kept = {ENGINE: was[0]} if was and was[0] else {}
        answer = gw._kept_answer(ENGINE)
        gw._kept = now
        return answer

    def gateway_poll(self) -> Exception | None:
        self.clock.t = max(self.clock(), self.busy)
        began = self.clock()
        failed = super().gateway_poll()
        self.polls.append((began, self.clock()))
        self.poll_due = self.clock() + dt.timedelta(seconds=GATEWAY_POLL_S)
        return failed

    def bot_step(self) -> None:
        self.busy = max(self.busy, self.wire.free_at or self.busy)
        super().bot_step()
        until = self.at(UNTIL)
        while self.next_step is not None and self.next_step < min(self.busy, until) and self.r and not self.r.done():
            self.clock.t = self.next_step  # the bot's next poll comes while the service is still at the post
            super().bot_step()

    def match(self) -> None:
        if self.clock() >= self.busy:
            super().match()

    def look(self) -> None:
        self.clock.t = max(self.clock(), self.busy)
        super().look()

    def heartbeat_thread(self) -> None:
        if self.beating or self.next_beat is None or self.clock() < self.next_beat:
            return
        self.beating, self.next_beat = True, self.clock() + dt.timedelta(seconds=joined.HEARTBEAT_S)
        self.beat.beat()
        self.beating = False

    # ---- what comes on top, and what is seen
    def posted(self) -> list[tuple[dt.datetime, str, str, str, dt.datetime, bool]]:
        return [x for x in self.asked if x[1] == "POST" and x[0] >= self.first]

    def comes(self) -> None:
        if not self.top or self.came is not None or self.clock() < self.first + dt.timedelta(seconds=3):
            return
        self.came = self.clock()
        if self.top == "kill":
            self.rig.kill(3)
        else:
            lim = self.rig.gw.lim
            close = self.clock() + max(lim.flat_before_close, lim.option_flat_before_close)
            self.rig.gw._close_at = lambda: close

    def sample(self) -> None:
        if self.clock() < self.busy:
            return
        held = int(self.b.pos.get(OCC, [0])[0])
        live = [x for x in self.b.working(OCC) if x.side == "sell" and x.status != "held"]
        kind = "+".join(sorted("stop" if x.type == "stop" else "sell" for x in live)) or "NOTHING"
        kind = kind if held else "flat"
        if not self.spans or self.spans[-1][0] != kind:
            self.spans.append((kind, self.clock()))

    def told_by_page(self) -> None:
        """The pages at the moment they were sent."""
        old = {(who, k) for _, who, k in self.rung}
        service = [] if self.clock() < self.busy else list(self.rig.pages)
        for who, k in [*(("service", k) for k in service), *(("bot", k) for k in self.pages.keys())]:
            if (who, k) not in old:
                old.add((who, k))
                self.rung.append((self._t(self.clock()), who, k))

    def instant(self, poll: bool) -> Exception | None:
        for f in (self.land, self.comes, self.sample):
            f()
        failed = super().instant(poll)
        self.sample()
        self.told_by_page()
        state = str(self.rig.gw.kill.reading(ENGINE, self.rig.gw.market_halt).state)
        if not self.kills or self.kills[-1][1] != state:
            self.kills.append((self._t(self.clock()), state))
        return failed


def _longest(at: list[dt.datetime], since: dt.datetime) -> float:
    late = [x for x in at if x >= since - dt.timedelta(seconds=30)]
    return max((float((b - a).total_seconds()) for a, b in itertools.pairwise(late)), default=0.0)


def _seen(n: LateLot, record_property: Prop) -> dict[str, Any]:
    told = _show(n, record_property, "L")
    posts, sells = n.posted(), [x for x in n.b.orders.values() if x.side == "sell" and x.type != "stop"]
    (trade,) = n.rig.oms.trades.values()

    def s(t: Any) -> float:
        return round(float((t - n.first).total_seconds()), 1)

    bare = [
        (round(s(b) - s(a), 1), s(a)) for (k, a), (_, b) in zip(n.spans, n.spans[1:], strict=False) if k == "NOTHING"
    ]
    return {
        "posts": [(s(a), s(d), "GAVE UP" if late else "") for a, _, _, _, d, late in posts],
        "sent": [x for x in n.sent if x[0] >= n._t(n.first)],
        "ids": len({x[3] for x in posts}),
        "reads_given_up": [(s(a), p, s(d)) for a, m, p, _, d, late in n.asked if late and m == "GET"],
        "sells": [(s(x.submitted_at), x.status, x.filled) for x in sells],
        "nothing_longest": max((x for x in bare if x[1] >= 0), default=(0, 0)),
        "nothing_total": round(sum(x[0] for x in bare if x[1] >= 0), 1),
        "beat_gap": _longest(n.beats, n.first),
        "poll_gap": _longest(n.touched, n.first),
        "kill": n.kills,
        "bot": [(p[0], p[3], p[4]) for p in told["plans"]],
        "service": (trade.state, trade.exit_reason, trade.held),
        "booked": n.trades_in_bot_journal(),
        "eod": n.eod,
        "violations": n.seen.violations,
        "faults": told["faults"],
        "hid": n.hidden_free,
        "lot_waits": getattr(trade, "lot_waits", None),
        "arming_refused": n.arm_codes,
        "off": n.r and n.r.off,
        "rung": [x for x in n.rung if x[0] >= n._t(n.first)],
        "notes": told["notes"],
    }


def _one_exit(n: LateLot, record_property: Prop, why: str, sold: int) -> dict[str, Any]:
    n.whole()
    c = _seen(n, record_property)
    print("  L " + json.dumps(c, default=str))
    if not n.hidden_free:
        pytest.fail("the free lot was never held back")
    exits = {x[2] for x in n.sent if x[1] != "protect" and x[0] >= n._t(n.first)}
    assert len(exits) == 1  # the same exit each time; a post that was given up is asked again
    assert [x[2] for x in c["sells"]] == [1] * sold and c["violations"] == [] and c["eod"] == 0
    assert c["bot"][0][:2] == ("closed", why) and c["service"][0] == "closed" and len(c["booked"]) == 1
    assert c["beat_gap"] < 30 and c["poll_gap"] < 120  # kill 1 by the service, and the bot's own silence
    return c


def test_the_bots_client_gives_up_and_the_service_goes_on(tmp_path: Path, record_property: Prop) -> None:
    c = _one_exit(LateLot(tmp_path, "target", 5.0, 0.0, 0.1, ""), record_property, "target", 1)
    (at, done, _) = next(x for x in c["posts"] if x[2])
    assert done - at > 5 and at < c["sells"][0][0] <= done  # sold inside the post that the bot had given up


@pytest.mark.parametrize("top", ["", "kill", "close"])
@pytest.mark.parametrize("call_s", [0.1, 1.0])
@pytest.mark.parametrize("cancel_s", [0.0, 1.0])
@pytest.mark.parametrize("why", list(FIRST_POST))
def test_a_lot_shown_free_late_is_sold_once(
    tmp_path: Path, record_property: Prop, why: str, cancel_s: float, call_s: float, top: str
) -> None:
    c = _one_exit(LateLot(tmp_path, why, 5.0, cancel_s, call_s, top), record_property, why, 1)
    assert c["sells"][0][0] <= 30 and c["arming_refused"] == []


@pytest.mark.parametrize("top", ["", "kill", "close"])
@pytest.mark.parametrize("call_s", [0.1, 1.0])
def test_a_lot_never_shown_free_keeps_its_stop(tmp_path: Path, record_property: Prop, call_s: float, top: str) -> None:
    """Nothing is sold by the exit; the stop goes back after every try, and ends the trade when the bid falls to it."""
    c = _one_exit(LateLot(tmp_path, "target", NEVER, 0.0, call_s, top), record_property, "target", 0)
    assert c["nothing_longest"][0] <= 10
