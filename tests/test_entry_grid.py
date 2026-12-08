"""Finding 23: the entry limit goes out on the gateway's option grid, and an entry whose stop has no tick below its
limit is refused here instead of by the gateway (ENTRY_STOP_NOT_BELOW)."""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import pytest

from quantdesk_options_clone import chain
from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig


def gateway_tick(price: Decimal, up: bool) -> Decimal:
    """execution broker/ticks.py `to_tick` for an option, copied: the coarser grid of each band, $3 the boundary."""
    inc = Decimal("0.05") if price < 3 else Decimal("0.10")
    q = (price / inc).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * inc
    return q if q > 0 else inc


def cents(lo: int, hi: int) -> list[float]:
    return [c / 100 for c in range(lo, hi + 1)]


@pytest.mark.parametrize(
    ("ask", "limit"),
    [
        (1.00, 1.00),
        (1.01, 1.05),
        (1.03, 1.05),
        (1.04, 1.05),
        (1.05, 1.05),
        (2.96, 3.00),
        (2.99, 3.00),
        (3.00, 3.00),
        (3.01, 3.10),
        (3.05, 3.10),
        (0.14, 0.15),
        (14.97, 15.00),
    ],
)
def test_the_entry_limit_is_on_the_grid(ask: float, limit: float) -> None:
    assert chain.entry_limit(ask, 2, 15.00) == limit


def test_every_entry_limit_survives_the_gateway_and_is_at_or_above_the_ask() -> None:
    for ask in cents(1, 1500):
        lim = chain.entry_limit(ask, 2, 15.00)
        d = Decimal(str(lim))
        assert gateway_tick(d, up=False) == d, ask  # the gateway's round-down leaves it where it is
        assert lim >= ask, ask  # it can fill against the ask it was priced on
        # never more than the buffer above the ask, unless the buffer reaches no grid price at all
        assert lim <= ask * 1.02 + 1e-9 or lim == float(gateway_tick(Decimal(str(ask)), up=True)), ask


def test_the_cap_is_rounded_down_onto_the_grid() -> None:
    assert chain.entry_limit(2.00, 2, 2.03) == 2.00
    assert chain.entry_limit(5.00, 2, 5.08) == 5.00


def test_the_stop_check_is_the_gateways_rule() -> None:
    for lim in cents(1, 1500):
        for pct in (10, 25, 50):
            stop = round(lim * (1 - pct / 100), 2)
            want = stop > 0 and gateway_tick(Decimal(str(stop)), up=True) < gateway_tick(Decimal(str(lim)), up=False)
            assert chain.stop_below_limit(stop, lim) == want, (lim, pct)


def plan(g: Rig, limit: float) -> OptionPlan:
    return OptionPlan(
        f"{g.day.isoformat()}-O-1",
        g.day.isoformat(),
        "SPY",
        sc.OCC,
        "call",
        "retest",
        "PDH",
        99.5,
        95.0,
        None,
        limit,
        limit,
        1.0,
        "10:30",
    )


def test_an_entry_whose_stop_has_no_tick_below_its_limit_is_refused_and_not_sent(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    p = plan(g, 0.15)  # a 25 % stop is 0.11, which rests at 0.15: the gateway would refuse it
    g.r.book.enter(p, g.clock.t + dt.timedelta(minutes=1), g.clock.t)
    assert g.gw.sent == [] and p.state == "rejected"
    assert g.r.book.refused == {"by": "guard", "code": "stop-not-below-limit", "limit": 0.15, "stop": 0.11}


def test_an_entry_with_a_tick_below_its_limit_is_sent_on_the_grid(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    p = plan(g, 0.25)
    g.r.book.enter(p, g.clock.t + dt.timedelta(minutes=1), g.clock.t)
    assert len(g.gw.sent) == 1 and g.gw.sent[0]["order"]["limit_price"] == 0.25 and p.state != "rejected"


def test_a_limit_capped_below_the_ask_is_refused_and_not_sent(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    p = plan(g, 14.90)
    p.quoted_ask = 14.93  # a cap of 14.97 rounds down to 14.90, under the ask: it could never fill
    g.r.book.enter(p, g.clock.t + dt.timedelta(minutes=1), g.clock.t)
    refused = g.r.book.refused
    assert g.gw.sent == [] and p.state == "rejected" and refused is not None and refused["code"] == "limit-below-ask"
