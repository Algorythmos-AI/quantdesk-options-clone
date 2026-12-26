"""Whole joined nights with the broker's word about a fill at fault. Both programs are untouched.

A, the entry's price: every answer about the entry order (by id, by client id, open and list rows, the stream's event)
says it filled, how many, and gives no `filled_avg_price`: until one poll later, or never. The positions row is right,
except in the control, where its average price is 0 as well.
B, the exit answered "filled": the answer to the POST of the exit's sell already says that it filled, whole or in part.

Each night runs once with both programs up and once with a restart of each in the middle. It prints what it saw (`-rA`).

NIGHT_SHORT=1 runs only the trade: from 10:12 to 10:40, then the day's end at once. The whole night is the real test."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.regime import NEW_YORK
from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

from tests.night.faulted import ARMED_AT, FaultedNight
from tests.night.test_offline_night import OCC, _network_blocked

SHORT = os.environ.get("NIGHT_SHORT") == "1"
START, ARM, UNTIL = ("10:12", "10:13", "10:40") if SHORT else ("09:20", ARMED_AT, "16:05")
BOT_FROM = "10:14" if SHORT else "09:20"  # a short night's bot starts once the service has armed and read the account
Prop = Callable[[str, object], None]


class _From(joined.Night):
    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp, start=START)


class FillNight(FaultedNight, _From):
    def __init__(self, tmp: Path, contracts: int = 1) -> None:
        super().__init__(tmp)
        self.contracts = contracts
        self.cfg["order"]["contracts"] = contracts
        self.limits = dataclasses.replace(self.limits, max_contracts=contracts)
        self.hidden = 0  # answers about the entry that had no price
        self.answered: list[tuple[str, int, int]] = []  # the sells whose own answer said what they filled
        self.posts: list[tuple[str, str, str, Any]] = []  # the bot's own: when, kind, answer, flat
        self.arm_codes: list[tuple[str, list[str]]] = []  # when the service began to refuse the arming, and why
        self.bot_died: dt.datetime | None = None
        self.bot_up: dt.datetime | None = None
        self._bot_until: dt.datetime | None = None
        self._bot_dies: tuple[dt.datetime, float] | None = None
        self._stream()
        post = self.gateway.submit

        def submit(doc: Any, *a: Any, **k: Any) -> Any:
            ack = post(doc, *a, **k)
            self.posts.append((self._t(self.clock()), str(doc["kind"]), ack.status, ack.flat))
            return ack

        self.gateway.submit = submit  # type: ignore[method-assign,assignment]

    def _t(self, t: dt.datetime | None) -> str:
        return "" if t is None else t.astimezone(NEW_YORK).strftime("%H:%M:%S")

    # ---- the broker
    def _stream(self) -> None:
        """The trade stream's event of every fill, as its reader hands it on. (The stream counts as down here, so the
        service still polls at its own pace.)"""
        from importlib import import_module

        update = import_module("quantdesk_execution.broker.stream").TradeUpdate
        fill = self.b.fill

        def filled(ref: str, price: Any, qty: int | None = None) -> None:
            fill(ref, price, qty)
            if not self._down():
                r = self.b.rec(ref)
                self.rig.gw.on_trade_update(
                    update(r.status, self.b.view(r), None, r.filled, None, f"x-{len(self.b.fill_log)}", "")
                )

        self.b.fill = filled

    def entry_price_missing(self, form: str) -> None:
        view, positions, first = self.b.view, self.b.positions, [0]

        def seen(r: Any, nested: bool = False) -> Any:
            o = view(r, nested)
            if r.side != "buy" or not r.filled:
                return o
            first[0] = first[0] or self.seen.gateway_polls + 1  # the poll after the fill still has no price
            if form == "late" and self.seen.gateway_polls > first[0]:
                return o
            self.hidden += 1
            return dataclasses.replace(o, filled_avg_price=None, raw={**o.raw, "filled_avg_price": None})

        self.b.view = seen
        if form == "never_row_0":
            self.b.positions = lambda: [dataclasses.replace(p, avg_entry_price=Decimal(0)) for p in positions()]

    def sell_answered_filled(self, lots: int | None) -> None:
        """The first sell limit. `lots`: how many its answer says it filled (None: all of it)."""
        place = self.b.place

        def answer(req: Any) -> Any:
            o = place(req)
            if self.answered or req.side != "sell" or req.type != "limit":
                return o
            quote = self.script.quote(req.symbol)
            assert quote is not None
            self.b.fill(o.id, str(quote[0]), lots)
            self.answered.append((self._t(self.clock()), req.qty, lots or req.qty))
            return self.b.view(self.b.rec(o.id))

        self.b.place = answer

    def owner_arms(self) -> None:
        """For two contracts the arming's limit for one trade is twice the test helper's; else it buys one."""
        self.rig.arm(per_trade_max_loss_usd=200 * self.contracts)

    # ---- the end of the bot's process, and the next one
    def bot_dies_at(self, when: dt.datetime, down_s: float) -> None:
        self._bot_dies = (when, down_s)

    def instant(self, poll: bool) -> Exception | None:
        if self._bot_dies is not None and self.clock() >= self._bot_dies[0]:
            self.bot_died = self.clock()
            self._bot_until = self.clock() + dt.timedelta(seconds=self._bot_dies[1])
            self._bot_dies = self.r = self.next_step = self.next_beat = None
        failed = super().instant(poll)
        if (codes := list(self.rig.gw.arm_refused)) != (self.arm_codes[-1][1] if self.arm_codes else []):
            self.arm_codes.append((self._t(self.clock()), codes))
        return failed

    def bot_starts(self) -> None:
        if self.clock() < self.at(BOT_FROM):
            return
        if self._bot_until is not None:
            if self.clock() < self._bot_until:
                return
            self.journal = Journal(self.tmp / "bot" / "journal" / "options_clone.jsonl", now=self.clock)
            self.bot_up = self.clock()
        super().bot_starts()

    def whole(self) -> None:
        with _network_blocked():
            self.run(UNTIL, arm_at=ARM)
            if SHORT:
                self.clock.t = self.at("15:20")
                self.rig.beat()
                self.gateway_poll()
                self.gateway_poll()
                self.bot_ends()
            self.end_of_day()

    # ---- reading it back
    def told(self) -> dict[str, Any]:
        assert self.r is not None
        trade = next(iter(self.rig.oms.trades.values()), None)
        if trade is None:
            pytest.fail("no entry was made: the night shows nothing")
        sells = [x for x in self.b.orders.values() if x.side == "sell"]
        return {
            "orders": [
                f"{self._t(x.submitted_at)} {x.side} {x.type} {x.qty} @{x.stop or x.limit} {x.status} "
                f"{x.filled} {self._t(x.filled_at)} {x.avg}"
                for x in self.b.orders.values()
            ],
            "posts": self.posts,
            "plans": [(p.state, p.fill, p.breakeven, p.exit_reason, p.exit_fill) for p in self.r.plans],
            "exits": self.exits(),
            "stops": [str(x.stop) for x in sells if x.type == "stop"],
            "service": (trade.state, trade.exit_reason, str(trade.avg_entry), trade.filled_qty, trade.held),
            "notes": [n[1] for n in trade.notes],
            "session_end": [
                {k: x[k] for k in ("trades", "day", "open", "flat_at_check")} for x in self.bot_rows("session_end")
            ],
            "booked": self.trades_in_bot_journal(),
            "eod": self.eod,
            "refusals": self.refusals(),
            "arming_refused": self.arm_codes,
            "bot_pages": self.pages.keys(),
            "service_pages": list(dict.fromkeys(self.rig.pages)),
            "violations": self.seen.violations,
            "faults": (self.seen.loop_errors, self.seen.poll_failures, self.seen.serve_log),
            "hidden": self.hidden,
            "answered": self.answered,
            "restarts": [self._t(x) for x in (*self.died_at, *self.up_at, *self.lease_at, self.bot_died, self.bot_up)],
            "without_stop_or_sell_s": self.seen.unprotected_s,
        }


# ---------------------------------------------------------------- the checks both faults share
def _fills_on_record(n: FillNight) -> dict[str, tuple[int, float]]:
    """`Night.execution_fills` with the part fills: order id -> (how many, average price), the last row of each."""
    return {
        str(x["broker_order_id"]): (int(x["qty_filled"]), float(x["avg_price"]))
        for x in n.execution_rows()
        if x.get("schema") == "quantdesk/order_event@1" and x.get("event") in ("fill", "partial_fill")
    }


def _sold_once_and_booked(n: FillNight, exits: int, untold: bool = False) -> None:
    """Never more sold than held; the lots bought are sold; `exits` exits of the bot; the books are the broker's."""
    assert n.seen.violations == [] and n.seen.max_positions == 1 and n.seen.max_contracts == n.contracts
    log = [(f.side, int(f.qty), float(f.price)) for f in n.b.fill_log]
    assert [sum(q for s, q, _ in log if s == side) for side in ("buy", "sell")] == [n.contracts, n.contracts]
    assert len([x for x in n.b.orders.values() if x.side == "buy"]) == 1  # no entry beside it
    assert n.flat() and n.r is not None and n.r.flat is True
    kinds = [x["kind"] for x in n.execution_rows() if x.get("schema") == "quantdesk/intent@1"]
    assert len([k for k in kinds if k in ("exit", "flatten")]) == exits
    at_broker = n.broker_fills()
    if untold:  # a named limit of the service: no `fill` row without the order's own price
        at_broker = {k: v for k, v in at_broker.items() if n.b.orders[k].side != "buy"}
    assert _fills_on_record(n) == at_broker
    ((occ, qty, buy, sell),) = n.trades_at_broker()
    if exits == 2:  # the bot keeps the price of the sell that took the last lot, not the average of the two (`_credit`)
        sell = next(float(f.price) for f in reversed(n.b.fill_log) if f.side == "sell")
    assert n.trades_in_bot() == [(occ, qty, buy, sell)]
    assert n.trades_in_bot_journal() == [(occ, buy, sell)]
    assert sell is not None
    end = n.bot_rows("session_end")[-1]
    assert end["trades"] == 1 and end["open"] == [] and end["flat_at_check"] is True
    # The bot is made for one contract and counts its result for one, also in the nights that buy two (`plan.pnl`).
    assert end["day"] == pytest.approx((sell - buy) * 100 - 0.06, abs=0.011)
    assert n.refusals() == []
    assert n.seen.loop_errors == [] and n.seen.poll_failures == [] and n.seen.serve_log == []


def _show(n: FillNight, record_property: Prop, name: str) -> dict[str, Any]:
    told = n.told()
    print(name)
    for k, v in told.items():
        print(f"  {k}: {json.dumps(v, default=str)}")
    record_property("told", json.dumps(told, default=str))
    return told


# ---------------------------------------------------------------- A: the entry's price
# The bot raises its own stop to the entry's price at +25 % (`breakeven`) and sells itself when the bid is back there; the
# stop that rests at the broker is not moved.
PATHS: dict[str, tuple[tuple[str, float], ...]] = {  # the contract's bid, from each time on
    "target": (("10:20", 1.38), ("10:29", 1.80), ("10:30", 2.15)),
    "breakeven": (("10:20", 1.38), ("10:29", 1.80), ("10:30", 1.38)),
    "time": (("10:20", 1.38),),
}


def _entry_night(tmp: Path, path: str, form: str, restarts: bool) -> FillNight:
    n = FillNight(tmp)
    steps = [(n.at(t), px) for t, px in PATHS[path]]
    n.script.bid_paths[OCC] = lambda t: [px for at, px in steps if at <= t][-1] if t >= steps[0][0] else 1.38
    if form != "clean":
        n.entry_price_missing(form)
    if restarts:  # the service 20 s after the fill, the bot while the next service still waits for the lease
        n.dies_at(n.at("10:26", 20), 20.0)
        n.bot_dies_at(n.at("10:27", 5), 20.0)
    n.whole()
    return n


def _same(told: dict[str, Any]) -> dict[str, Any]:
    """What must not differ from the clean night of the same path."""
    return {k: told[k] for k in ("orders", "exits", "stops", "booked", "session_end", "bot_pages")}


@pytest.mark.parametrize("restarts", [False, True], ids=["clean_run", "restarts"])
@pytest.mark.parametrize("form", ["late", "never"])
@pytest.mark.parametrize("path", list(PATHS))
def test_a_the_entrys_price_is_missing(
    tmp_path: Path, record_property: Prop, path: str, form: str, restarts: bool
) -> None:
    clean = _entry_night(tmp_path / "clean", path, "clean", restarts)
    told_clean = _show(clean, record_property, f"A {path} clean restarts={restarts}")
    n = _entry_night(tmp_path / "fault", path, form, restarts)
    told = _show(n, record_property, f"A {path} {form} restarts={restarts}")
    if not n.hidden or clean.hidden:
        pytest.fail("the price was never missing")
    if restarts and (len(n.lease_at) != 1 or n.bot_up is None):
        pytest.fail("the two programs did not restart")
    _sold_once_and_booked(clean, 1)
    assert [reason for reason, _ in clean.exits()] == [path] and clean.eod == 0
    _sold_once_and_booked(n, 1, untold=form == "never")
    assert _same(told) == _same(told_clean)
    assert n.eod == 0


@pytest.mark.parametrize("restarts", [False, True], ids=["clean_run", "restarts"])
def test_a_control_no_price_anywhere(tmp_path: Path, record_property: Prop, restarts: bool) -> None:
    """Neither the order nor the position tells a price: the bot opens no plan, and the service's rule closes the trade."""
    n = _entry_night(tmp_path, "time", "never_row_0", restarts)
    told = _show(n, record_property, f"A control restarts={restarts}")
    assert n.r is not None and n.hidden
    assert [p.fill for p in n.r.plans] == [None] and [x for x in n.posts if x[1] != "entry"] == []
    assert n.seen.violations == [] and n.seen.max_contracts == 1
    assert told["service"][:2] == ("closed", "EXPIRY_FLAT")
    assert [(f.side, int(f.qty)) for f in n.b.fill_log] == [("buy", 1), ("sell", 1)]


# ---------------------------------------------------------------- B: the exit answered "filled"
@pytest.mark.parametrize("restarts", [False, True], ids=["clean_run", "restarts"])
@pytest.mark.parametrize("case", ["one", "two", "two_part", "two_part_rest_waits"])
def test_b_the_exits_own_answer_says_filled(tmp_path: Path, record_property: Prop, case: str, restarts: bool) -> None:
    """`two_part`: one of two in the answer, the other a moment later. `two_part_rest_waits`: the bid falls under the
    sell's limit after the first, so the other goes out with an exit of its own."""
    n = FillNight(tmp_path, 1 if case == "one" else 2)
    waits = case == "two_part_rest_waits"
    n.script.bid_paths[OCC] = lambda t: 1.25 if waits and n.answered else 1.38
    n.sell_answered_filled(1 if case.startswith("two_part") else None)
    if restarts:  # the bot has the answer and has not booked it; the service has booked it or not
        n.dies_at(n.at("10:31", 12), 20.0)
        n.bot_dies_at(n.at("10:31", 14), 30.0)
    n.whole()
    told = _show(n, record_property, f"B {case} restarts={restarts}")
    if len(n.answered) != 1 or n.answered[0][1] != n.contracts:
        pytest.fail("no sell was answered filled")
    if restarts and (len(n.lease_at) != 1 or n.bot_up is None):
        pytest.fail("the two programs did not restart")
    assert [flat for _, kind, _, flat in n.posts if kind == "exit"] == ([False, True] if waits else [True])
    _sold_once_and_booked(n, 2 if waits else 1)
    usual = ("options-clone:names-", "options-clone:entry-2026", "options-clone:exit-2026")
    assert [p for p in told["bot_pages"] if not p.startswith(usual)] == []
    assert told["service"][0] == "closed" and told["service"][1].startswith("EXIT_TIME")
    assert n.eod == 0
