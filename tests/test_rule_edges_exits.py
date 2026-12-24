"""The exit rules at their edges: the blind exit's 120 seconds, the +50% target, breakeven after +25%, the 25% premium
stop, the 5-minute time stop, profit at the next level, and the 2% entry buffer. The numbers are written here as
config/options_clone.yaml has them, so a changed value fails a test.

Left alone on purpose: what the engine does when a quote read gives no price at all, and what a failed stock-bars read
does. Every blind-exit case here has a priced bid with a known age."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import chain, decide
from tests import edges as e
from tests import scenario as sc
from tests.rig import Rig

NOW = sc.at("11:00")


def _exit(**kw: Any) -> str | None:
    """`decide.exit_reason` on the shipped rules for a call filled at 2.00 two minutes ago, quoted 2.05 a second ago."""
    base: dict[str, Any] = {
        "now": NOW,
        "side": "call",
        "fill": 2.00,
        "filled_at": NOW - dt.timedelta(minutes=2),
        "breakeven": False,
        "invalidation": 95.0,
        "next_level": None,
        "bid": 2.05,
        "quote_age_s": 1.0,
        "bars": [],
        "tape": None,
        "stalled": False,
        "day_pnl": 0.0,
        "day_loss_latch": 1e9,
        "flatten": sc.at("15:10"),
    }
    return decide.exit_reason(decide.ExitInputs(**{**base, **kw}), sc.cfg())


def _held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bid: float, fill: float = 2.00, **plan: Any) -> Rig:
    """One poll with a call open at `fill` and quoted at `bid` a second ago."""
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms("11:00:00")
    e.ready(g)
    p = g.open_plan(symbol=e.OCC_LATER, fill=fill)
    for k, v in plan.items():
        setattr(p, k, v)
    g.quote(bid, symbol=e.OCC_LATER)
    e.poll(g, monkeypatch)
    return g


# ---- feeds.blind_exit_s (120) --------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("age_s", "blind"),
    [
        (6.0, False),
        (60.0, False),
        (61.0, False),
        (119.0, False),
        (120.0, False),
        (120.5, True),
        (121.0, True),
        (240.0, True),
    ],
)
def test_a_price_older_than_120_seconds_sells_blind_and_one_of_120_does_not(age_s: float, blind: bool) -> None:
    assert _exit(quote_age_s=age_s) == ("blind" if blind else None)


def test_the_blind_exit_outranks_the_price_rules_it_cannot_trust() -> None:
    """A two-minute-old bid at the target, or under the stop, is not acted on as a target or a stop."""
    assert _exit(bid=3.00, quote_age_s=119.0) == "target" and _exit(bid=3.00, quote_age_s=121.0) == "blind"
    assert _exit(bid=1.40, quote_age_s=119.0) == "premium" and _exit(bid=1.40, quote_age_s=121.0) == "blind"


# ---- exits.target_pct (50) -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("bid", "target"), [(2.80, False), (2.99, False), (3.00, True), (3.01, True), (3.20, True)])
def test_the_target_is_a_bid_50_percent_over_the_fill(bid: float, target: bool) -> None:
    assert _exit(bid=bid) == ("target" if target else None)


@pytest.mark.parametrize(("bid", "sells"), [(2.99, False), (3.00, True)])
def test_the_runner_sells_at_the_target_and_not_a_cent_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bid: float, sells: bool
) -> None:
    g = _held(tmp_path, monkeypatch, bid)
    (p,) = g.r.plans
    if sells:
        assert p.exit_reason == "target" and g.gw.kinds() == ["exit"]
    else:
        assert p.state == "open" and g.gw.sent == []


# ---- exits.breakeven_after_pct (25) --------------------------------------------------------------------------------------
@pytest.mark.parametrize(("bid", "armed"), [(2.30, False), (2.49, False), (2.50, True), (2.51, True), (2.70, True)])
def test_breakeven_arms_once_the_bid_is_25_percent_over_the_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bid: float, armed: bool
) -> None:
    g = _held(tmp_path, monkeypatch, bid)
    (p,) = g.r.plans
    assert p.breakeven is armed and p.state == "open" and g.gw.sent == []


@pytest.mark.parametrize(("fill", "bid"), [(1.00, 1.25), (1.20, 1.50), (2.40, 3.00), (4.00, 5.00)])
def test_a_bid_exactly_25_percent_over_other_fills_arms_breakeven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fill: float, bid: float
) -> None:
    g = _held(tmp_path, monkeypatch, bid, fill=fill)
    (p,) = g.r.plans
    assert p.breakeven


@pytest.mark.parametrize(("fill", "bid"), [(0.28, 0.35), (1.12, 1.40), (1.84, 2.30), (2.24, 2.80)])
@pytest.mark.xfail(
    strict=True,
    reason="src/quantdesk_options_clone/runner.py:1063 compares the bid with fill * 1.25 in floating point and with no "
    "tolerance, so at these fills a bid exactly 25% over the fill does not arm breakeven (1.12 * 1.25 is a hair over "
    "1.40); the target and the premium stop carry a 1e-9 tolerance for this (decide.py:359-388)",
)
def test_a_bid_exactly_25_percent_over_the_fill_arms_breakeven_at_every_cent_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fill: float, bid: float
) -> None:
    g = _held(tmp_path, monkeypatch, bid, fill=fill)
    (p,) = g.r.plans
    assert p.breakeven


@pytest.mark.parametrize(("bid", "sells"), [(2.01, False), (2.00, True), (1.99, True)])
def test_once_armed_the_trade_is_sold_when_the_bid_is_back_at_the_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bid: float, sells: bool
) -> None:
    g = _held(tmp_path, monkeypatch, 2.50)  # +25%: breakeven arms
    (p,) = g.r.plans
    assert p.breakeven
    g.clock.advance(10)
    g.quote(bid, symbol=e.OCC_LATER)
    e.poll(g, monkeypatch)
    if sells:
        assert p.exit_reason == "breakeven" and g.gw.kinds() == ["exit"]
    else:
        assert p.state == "open" and g.gw.sent == []


def test_a_bid_back_at_the_fill_sells_nothing_before_breakeven_is_armed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _held(tmp_path, monkeypatch, 2.00)
    (p,) = g.r.plans
    assert not p.breakeven and p.state == "open" and g.gw.sent == []


# ---- exits.premium_stop_pct (25): the software rule, on the fill ----------------------------------------------------------
@pytest.mark.parametrize(("bid", "stopped"), [(1.70, False), (1.51, False), (1.50, True), (1.49, True), (1.30, True)])
def test_the_premium_stop_is_a_bid_25_percent_under_the_fill(bid: float, stopped: bool) -> None:
    assert _exit(bid=bid) == ("premium" if stopped else None)


@pytest.mark.parametrize(("bid", "sells"), [(1.51, False), (1.50, True)])
def test_the_runner_sells_at_the_premium_stop_and_not_a_cent_above(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bid: float, sells: bool
) -> None:
    g = _held(tmp_path, monkeypatch, bid)
    (p,) = g.r.plans
    assert (p.exit_reason, g.gw.kinds()) == (("premium", ["exit"]) if sells else ("", []))


# ---- exits.time_stop_min (5) ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("held_for", "bid", "timed_out"),
    [
        (dt.timedelta(minutes=3), 2.00, False),
        (dt.timedelta(minutes=4, seconds=59), 2.00, False),
        (dt.timedelta(minutes=5), 2.00, True),
        (dt.timedelta(minutes=5, seconds=1), 2.00, True),
        (dt.timedelta(minutes=8), 2.00, True),
        (dt.timedelta(minutes=8), 2.01, False),  # in profit: the time stop leaves it
    ],
)
def test_a_trade_not_in_profit_5_minutes_after_its_fill_is_sold(
    held_for: dt.timedelta, bid: float, timed_out: bool
) -> None:
    assert _exit(bid=bid, filled_at=NOW - held_for) == ("time" if timed_out else None)


# ---- exits.take_profit_at_next_level (true) -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("side", "next_level", "close", "taken"),
    [
        ("call", 102.0, 101.9, False),
        ("call", 102.0, 102.0, True),
        ("call", 102.0, 102.1, True),
        ("put", 98.0, 98.1, False),
        ("put", 98.0, 98.0, True),
        ("put", 98.0, 97.9, True),
    ],
)
def test_profit_is_taken_when_the_stock_closes_at_the_next_level(
    side: str, next_level: float, close: float, taken: bool
) -> None:
    tape = dataclasses.replace(sc.tape(), close=close)
    inv = 95.0 if side == "call" else 105.0
    assert _exit(side=side, invalidation=inv, next_level=next_level, tape=tape) == ("next-level" if taken else None)


def test_a_trade_with_no_next_level_is_not_sold_for_one() -> None:
    assert _exit(next_level=None, tape=dataclasses.replace(sc.tape(), close=500.0)) is None


@pytest.mark.parametrize(("next_level", "sells"), [(100.1, False), (100.0, True)])
def test_the_runner_takes_profit_at_the_next_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, next_level: float, sells: bool
) -> None:
    """The rig's stock closes its bar at 100.0."""
    g = _held(tmp_path, monkeypatch, 2.05, next_level=next_level)
    (p,) = g.r.plans
    assert (p.exit_reason, g.gw.kinds()) == (("next-level", ["exit"]) if sells else ("", []))


# ---- order.entry_buffer_pct (2) ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("ask", "limit"),
    [
        (1.50, 1.50),  # 2% over is 1.53: no grid price in reach above the ask, so the ask itself
        (2.45, 2.45),  # 2.499: a hair under the next nickel
        (2.50, 2.55),  # 2.55 exactly
        (5.00, 5.10),  # the dime grid from 3.00
        (10.00, 10.20),
    ],
)
def test_the_entry_limit_is_the_highest_grid_price_within_2_percent_over_the_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ask: float, limit: float
) -> None:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms("11:00:00")
    e.ready(g, bid=round(ask - 0.04, 2), ask=ask)
    assert e.line_reason(e.look(g, monkeypatch)) is None
    (sent,) = e.entries_sent(g)
    assert sent["order"]["limit_price"] == limit and g.r.plans[-1].limit == limit
    assert chain.entry_limit(ask, 2.0, 15.00) == limit


# ---- feeds.bar_stall_s (120): by the age of the last minute bar only ------------------------------------------------------
@pytest.mark.parametrize(
    ("when", "stalled"),
    [("11:01:00", False), ("11:01:59", False), ("11:02:00", False), ("11:02:01", True), ("11:04:00", True)],
)
def test_a_stock_feed_whose_last_minute_ended_more_than_120_seconds_ago_is_stalled_and_takes_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, stalled: bool
) -> None:
    """The last minute bar the feed has is 10:59 to 11:00. The read itself succeeds: only the bar's age is in play."""
    g = Rig(tmp_path, "11:00")
    g.minute_rows("11:00")
    g.clock.t = e.hms(when)
    e.ready(g)
    bars, _tapes, stale, bars_ok = g.r.read_tape(g.clock.t)
    assert bars_ok == {"SPY": True} and bars["SPY"][-1].end == e.hms("11:00:00")
    assert ("SPY" in stale) is stalled
    blocks, why = g.r.blocks("SPY", g.r.names["SPY"], g.clock.t, stale, False, 0, None, bars_ok)
    assert (blocks.get("stalled") == "stalled") is stalled and why["stalled"] == {"max_s": 120.0}
    dec = e.decided(monkeypatch, dataclasses.replace(e.inputs(g.clock.t), blocks=blocks, block_why=why))
    assert (e.reason(dec) == "stock-feed-stalled") is stalled
