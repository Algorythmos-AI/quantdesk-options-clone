"""A switch for the joined nights: `NIGHT_FILL_FAULT` puts one fault of the broker's word into every night of this
folder. The nights and their own expectations are not changed. This file lies in the public try alone. Without the
variable it does nothing.

- `price_late`: the entry order says it filled and gives no price until one poll of the service later;
- `price_never`: it never gives one (the positions row does, and so do the day's fills at its end);
- `exit_filled`: the answer to the POST of a sell limit already says it filled, whenever the bid meets its limit then.

Every night proves that the fault struck it (`_struck`). Three things must differ because of a fault. Each is asserted as
exactly what it becomes, and a night that does not differ in that way fails:

1. `price_never`, every night with an entry: the service writes no `fill` row for an order whose price it was never told (a
   named limit in its docs/state-machine.md). `_fills_without_the_buys` asserts that just the buys' rows are missing and that
   the journal has their quantity; only then are the broker's own figures put in for them.
2. `price_late` and `price_never`, `test_a_night_with_one_entry_and_a_rule_exit`: the buy's `fill` row comes after the
   sell's (no price is read while a lot is held), or not at all.
3. `exit_filled`, `test_a_restart_just_after_the_broker_took_a_sell_that_does_not_fill`: that sell does fill, in its answer,
   so the lot is gone when the process ends and nothing was ever without a stop."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable, Generator
from decimal import Decimal
from typing import Any

import pytest

from tests.night import joined

FAULT = os.environ.get("NIGHT_FILL_FAULT", "")
FAULTS = ("price_late", "price_never", "exit_filled")
if FAULT and FAULT not in FAULTS:
    raise pytest.UsageError(f"NIGHT_FILL_FAULT={FAULT!r}: one of {FAULTS}")

NIGHTS: list[Any] = []  # the nights made so far, the last one last


def _price_missing(n: Any) -> None:
    view, first = n.b.view, [0]

    def seen(r: Any, nested: bool = False) -> Any:
        o = view(r, nested)
        if r.side != "buy" or not r.filled:
            return o
        first[0] = first[0] or n.seen.gateway_polls + 1  # the poll that first sees the fill has no price
        if FAULT == "price_late" and n.seen.gateway_polls > first[0]:
            return o
        n.fault_struck += 1
        return dataclasses.replace(o, filled_avg_price=None, raw={**o.raw, "filled_avg_price": None})

    n.b.view = seen


def _exit_filled(n: Any) -> None:
    place = n.b.place

    def answer(req: Any) -> Any:
        o = place(req)
        quote = n.script.quote(req.symbol)
        if req.side != "sell" or req.type != "limit" or quote is None:
            return o
        bid = Decimal(str(quote[0]))
        if bid < req.limit_price:
            return o
        n.fault_struck += 1
        n.b.fill(o.id, bid)
        return n.b.view(n.b.rec(o.id))

    n.b.place = answer


def _struck(n: Any) -> None:
    """The fault met every night that had what it needs: an entry that filled, or a sell limit that did."""
    side, kind = ("sell", "limit") if FAULT == "exit_filled" else ("buy", "limit")
    met = [x for x in n.b.orders.values() if x.side == side and x.type == kind and x.filled]
    print(f"FAULT {FAULT}: struck {n.fault_struck}, orders it applies to {len(met)}")
    assert (n.fault_struck > 0) == bool(met), "the fault did not strike this night"


def _fills_without_the_buys(n: Any, on_record: dict[str, tuple[int, float]]) -> dict[str, tuple[int, float]]:
    """Difference 1. The record as it would be with the buys' rows, once it is shown that they alone are missing."""
    buys = {x.id: x for x in n.b.orders.values() if x.side == "buy" and x.filled}
    for order_id, buy in buys.items():
        rows = [x for x in n.execution_rows() if x.get("broker_order_id") == order_id]
        assert order_id not in on_record and [x for x in rows if x.get("avg_price") is not None] == []
        assert max(int(x.get("qty_filled") or 0) for x in rows) == buy.filled
        assert [x for x in rows if x.get("broker_status") == "filled"] != []
        on_record = {**on_record, order_id: (int(buy.filled), float(buy.avg))}
    return on_record


def _install() -> None:
    night: Any = joined.Night
    init, end_of_day, fills = night.__init__, night.end_of_day, night.execution_fills

    def made(self: Any, *a: Any, **k: Any) -> None:
        init(self, *a, **k)
        self.fault_struck = 0
        NIGHTS.append(self)
        (_exit_filled if FAULT == "exit_filled" else _price_missing)(self)

    def ended(self: Any) -> Any:
        code = end_of_day(self)
        _struck(self)
        return code

    night.__init__, night.end_of_day = made, ended
    if FAULT == "price_never":
        night.execution_fills = lambda self: _fills_without_the_buys(self, fills(self))


# ---------------------------------------------------------------- the two tests that end otherwise
def _rule_exit(item: Any) -> None:
    """Difference 2: the order of the rows, then what the test asserts after it."""
    n = item.funcargs["clean"]
    events = [x["event"] for x in n.execution_rows() if x.get("schema") == "quantdesk/order_event@1"]
    late = ["fill"] if FAULT == "price_late" else []
    found = [x for x in events if x in ("fill", "protected", "cancel_confirmed")]
    assert found == ["protected", "cancel_confirmed", "fill", *late]
    sides = [
        n.b.orders[x["broker_order_id"]].side
        for x in n.execution_rows()
        if x.get("schema") == "quantdesk/order_event@1" and x["event"] == "fill"
    ]
    assert sides == (["sell", "buy"] if late else ["sell"])
    rows = [x["event"] for x in n.bot_rows() if x["event"] in ("entry_sent", "filled", "trade_closed")]
    assert rows == ["entry_sent", "filled", "trade_closed"]
    assert n.bot_rows("verify_flat")[0]["flat"] is True and n.bot_rows("verify_flat")[0]["reconcile_clean"] is True
    assert n.flat() and n.eod == 0


def _sell_that_did_fill(item: Any) -> None:
    """Difference 3: sold once, in the answer, before the process ended; and the night's own clean end."""
    n = NIGHTS[-1]
    (sell,) = [x for x in n.b.orders.values() if x.side == "sell" and x.type == "limit"]
    assert (sell.status, sell.filled, sell.avg) == ("filled", 1, Decimal("1.38"))
    assert sell.filled_at == n.died_at[0] and n.state_at(n.died_at[0]) == (0, 0, 0)
    assert len([x for x in n.seen.placed if x["side"] == "sell"]) == 2  # the stop and this sell: none after them
    item.module._clean_end(n)


# (fault, test): how it ends (the failing statement, or the message of its `pytest.fail`), and what holds instead
EVENTS = 'assert [x for x in events if x in ("fill", "protected", "cancel_confirmed")] == ['
RULE_EXIT = "test_a_night_with_one_entry_and_a_rule_exit"
NOT_FILLED = "test_a_restart_just_after_the_broker_took_a_sell_that_does_not_fill"
OTHERWISE: dict[tuple[str, str], tuple[str, Callable[[Any], None]]] = {
    ("price_late", RULE_EXIT): (EVENTS, _rule_exit),
    ("price_never", RULE_EXIT): (EVENTS, _rule_exit),
    ("exit_filled", NOT_FILLED): ("the stop was never away", _sell_that_did_fill),
}


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: Any) -> Generator[None, object, object]:
    end, instead = OTHERWISE.get((FAULT, pyfuncitem.originalname), ("", None))
    if instead is None:
        return (yield)
    try:
        yield
    except (AssertionError, pytest.fail.Exception) as e:
        info = pytest.ExceptionInfo.from_exception(e)
        at = info.traceback.filter(info)[-1]  # the test's own line, not the inside of `pytest.fail`
        said = e.msg if isinstance(e, pytest.fail.Exception) else str(at.statement).strip()
        if at.name != pyfuncitem.originalname or not str(said).startswith(end):
            raise
    else:
        pytest.fail(f"{pyfuncitem.originalname} was to end otherwise with {FAULT}")
    instead(pyfuncitem)
    print(f"ENDS OTHERWISE, exactly as named: {pyfuncitem.originalname} with {FAULT}")
    return True


if FAULT:
    try:
        joined.load()
    except joined.NotInstalled:
        pass  # the tests skip themselves
    else:
        _install()
