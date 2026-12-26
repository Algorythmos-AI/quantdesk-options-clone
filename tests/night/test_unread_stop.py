"""The bot's own exit while the order service cannot read the stop: the read of one order by the broker's id answers with
the right id and `legs: 7`, from 5 s before the bot's first post of the exit, for 10, 60 or 300 s. Every read goes through
the order service's real adapter (its own `doubles.real_reads`). `target`: the bid is at the target. `breakeven`: the
bot's stop rule, the stop raised to the entry's price at +25 %. `flatten`: the flatten time, set to 10:29. One contract."""

from __future__ import annotations

import datetime as dt
import json
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.night.test_fill_faults import PATHS, FillNight, Prop, _show
from tests.night.test_offline_night import OCC

FIRST_POST = {"target": "10:30:00", "breakeven": "10:30:00", "flatten": "10:29:00"}  # on the clean night (0 s)


class UnreadStop(FillNight):
    def __init__(self, tmp: Path, why: str, bad_s: float) -> None:
        super().__init__(tmp)
        steps = [(self.at(t), px) for t, px in PATHS["time" if why == "flatten" else why]]
        self.script.bid_paths[OCC] = lambda t: [1.38, *(px for at, px in steps if at <= t)][-1]
        if why == "flatten":
            self.cfg["day"]["flatten"] = "10:29"
        self.bad_from = self.at(FIRST_POST[why][:5], int(FIRST_POST[why][6:])) - dt.timedelta(seconds=5)
        self.bad_to = self.bad_from + dt.timedelta(seconds=bad_s)
        self.spoilt: list[str] = []
        self.words: list[tuple[str, str, str, list[str], int]] = []  # when, status, state, codes, legs of the exit read
        self.sent: list[tuple[str, str, str, str, Any]] = []  # when, kind, the end of the id, answer, codes
        self.rung: list[tuple[str, str, str]] = []
        self.reads = import_module("doubles.real_reads").RealReads(self.rig)

        def change(kind: str, _key: str, body: Any) -> Any:
            if kind != "id" or not self.bad_from <= self.clock() < self.bad_to:
                return body
            self.spoilt.append(self._t(self.clock()))
            return {**body, "legs": 7}

        self.reads.change = change
        through = self.wire.handle_request

        def wire(request: httpx.Request) -> httpx.Response:
            answer = through(request)
            path = request.url.path
            if request.method == "POST" and path.endswith("/intents"):
                doc, told = json.loads(request.read()), json.loads(answer.read())
                if doc["kind"] != "entry":
                    self.sent.append(
                        (self._t(self.clock()), doc["kind"], doc["intent_id"][-6:], told["status"], told.get("codes"))
                    )
            elif "/intents/" in path and answer.status_code == 200:
                x = json.loads(answer.read())
                if x["kind"] in ("exit", "flatten"):
                    self.words.append((self._t(self.clock()), x["status"], x["state"], x["codes"], len(x["legs"])))
            return answer

        self.wire.handle_request = wire  # type: ignore[method-assign]

    def instant(self, poll: bool) -> Exception | None:
        failed = super().instant(poll)
        for who, keys in (("service", list(self.rig.pages)), ("bot", list(self.pages.keys()))):
            for k in keys:
                if (who, k) not in [(w, x) for _, w, x in self.rung]:
                    self.rung.append((self._t(self.clock()), who, k))
        return failed


def _asked_again(tmp: Path, record_property: Prop, why: str, bad_s: float, restarts: str = "") -> UnreadStop:
    n = UnreadStop(tmp, why, bad_s)
    first = n.bad_from + dt.timedelta(seconds=5)
    if restarts == "bot":
        n.bot_dies_at(first + dt.timedelta(seconds=3), 10.0)
    if restarts == "service":
        n.dies_at(first + dt.timedelta(seconds=3), 20.0)
    n.whole()
    told = _show(
        n, record_property, f"D {why} {restarts}, unread for {bad_s:g} s from {n._t(n.bad_from)} to {n._t(n.bad_to)}"
    )
    print(f"  D sent: {n.sent}\n  D words: {n.words}\n  D rung: {n.rung}")
    print(f"  D spoilt: {len(n.spoilt)} {n.spoilt[:1]} {n.spoilt[-1:]}; off: {n.r and n.r.off}")
    if n.sent[0][0] != FIRST_POST[why] or bool(bad_s) != bool(n.spoilt):
        pytest.fail("the read was not wrong at the first post of the exit")
    if (restarts == "bot") != (n.bot_up is not None) or (restarts == "service") != (len(n.lease_at) == 1):
        pytest.fail("the restart did not happen as named")
    sells = [x for x in n.b.orders.values() if x.side == "sell" and x.type != "stop"]
    assert n.seen.violations == [] and n.flat() and n.eod == 0
    assert [x.filled for x in sells] == [1]
    assert len({x[2] for x in n.sent}) == 1  # the same exit each time, never a new one
    assert [(p[0], p[3]) for p in told["plans"]] == [("closed", why)]
    return n


def _wait_after_the_read(n: UnreadStop) -> float:
    """Seconds from the moment the exit can go out (the read is right, and the next service has the lease) to the sell."""
    (sell,) = [x for x in n.b.orders.values() if x.side == "sell" and x.type != "stop"]
    return float((sell.submitted_at - max([n.bad_to, *n.lease_at])).total_seconds())


@pytest.mark.parametrize("bad_s", [0.0, 10.0, 60.0, 300.0])
@pytest.mark.parametrize("why", list(FIRST_POST))
def test_the_exit_is_asked_again(tmp_path: Path, record_property: Prop, why: str, bad_s: float) -> None:
    n = _asked_again(tmp_path, record_property, why, bad_s)
    assert 0 <= _wait_after_the_read(n) <= 10  # one poll of the bot


@pytest.mark.parametrize(("restarts", "bad_s"), [("bot", 60.0), ("service", 60.0), ("service", 300.0)])
@pytest.mark.parametrize("why", list(FIRST_POST))
def test_the_exit_is_asked_again_after_a_restart(
    tmp_path: Path, record_property: Prop, why: str, restarts: str, bad_s: float
) -> None:
    """Three seconds after the first post the bot ends for 10 s, or the order service for 20 s. The next service waits for
    the lease until the 60 s are over: only the 300 s show it the wrong read."""
    n = _asked_again(tmp_path, record_property, why, bad_s, restarts)
    assert 0 <= _wait_after_the_read(n) <= 10
