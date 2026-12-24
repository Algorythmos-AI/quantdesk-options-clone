"""T3 and M3 of the 24 Dec 2026 review (quantdesk-infra, docs/handover).

The registered rule (`feeds.blind_exit_s`): in a trade, sell when the quote and the position mark are both OLDER than
120 seconds. Execution's account carries no mark, so the quote alone decides.

T3: one read that fails, or answers without the contract, is not a price 120 seconds old: it sells nothing.
M3: a poll reads the clock once, at its start. When its reads are slow, a quote stamped while it ran looks stamped ahead
    of the clock. It is the freshest price there is: it neither sells a healthy trade nor loses a signal.

The tests named `guard_` pass without the fix: they hold the rule a careless fix would break.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.marketdata import DataError
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig

BLIND_S = 120  # config/options_clone.yaml, feeds.blind_exit_s
HEALTHY = 1.6  # filled at 1.5, stop 1.125, target 2.25: no exit rule applies at this bid


def _poll(g: Rig, seconds: float = 10) -> None:
    g.clock.advance(seconds)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"))
    g.r.step()


def _healthy(tmp_path: Path) -> tuple[Rig, Any]:
    """An open trade that has just been polled with a fresh, healthy quote."""
    g = Rig(tmp_path)
    p = g.open_plan()
    g.minute_rows("11:00")
    g.quote(HEALTHY)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    return g, p


def _raises(symbols: Sequence[str]) -> dict[str, Any]:
    raise DataError("down")


def _empty(symbols: Sequence[str]) -> dict[str, Any]:
    return {}


def _no_quote(symbols: Sequence[str]) -> dict[str, Any]:
    return {s: {"usable": True} for s in symbols}


LOST: dict[str, Callable[[Sequence[str]], dict[str, Any]]] = {
    "read-failed": _raises,
    "contract-missing": _empty,
    "no-quote-in-answer": _no_quote,
}


# ---- T3 ----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("lost", list(LOST))
def test_t3_one_lost_quote_read_never_sells_a_healthy_trade(tmp_path: Path, lost: str) -> None:
    g, p = _healthy(tmp_path)
    good = g.data.quotes
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"
    g.data.quotes = good  # type: ignore[method-assign]
    g.quote(HEALTHY)
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"


@pytest.mark.parametrize("lost", list(LOST))
def test_t3_lost_reads_sell_only_once_the_last_price_is_older_than_blind_exit_s(tmp_path: Path, lost: str) -> None:
    g, p = _healthy(tmp_path)
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    waited = 0
    while not g.gw.sent and waited < 300:
        _poll(g)
        waited += 10
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"
    assert BLIND_S <= waited <= BLIND_S + 10
    assert g.gw.sent[0]["order"]["limit_price"] == it.collared_limit(HEALTHY, 10.0)  # the last price, the blind collar


def test_t3_reads_that_fail_now_and_then_never_add_up_to_a_blind_exit(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    good = g.data.quotes
    for i in range(40):  # nearly seven minutes, two reads of three lost
        g.data.quotes = good if i % 3 == 0 else _raises  # type: ignore[method-assign]
        g.quote(HEALTHY, age_s=-10)  # stamped as this poll will read it
        _poll(g)
    assert g.gw.sent == [] and p.state == "open"


def test_guard_t3_a_lost_read_does_not_hold_back_the_flatten(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:09")
    p = g.open_plan()
    g.minute_rows("15:09")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.clock.t = g.r.flatten_for(p)
    g.sync()
    g.r.step()
    assert g.gw.kinds() == ["flatten"] and p.exit_reason == "flatten"


def test_guard_t3_a_quote_that_stops_moving_still_goes_blind(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)  # the same quote is served again and again: its stamp gets older
    for _ in range(11):
        _poll(g)
    assert g.gw.sent == []
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"


# ---- M3 ----------------------------------------------------------------------------------------------------------------
def _slow_account(g: Rig, seconds: float) -> None:
    """Execution answers its state after `seconds` (its client waits up to 5): the poll's clock is behind by then."""
    real = g.gw.account

    def slow() -> it.AccountView:
        g.clock.advance(seconds)
        g.data.broker_time = g.clock.t
        return real()

    g.gw.account = slow  # type: ignore[method-assign]


def _live_quote(g: Rig, bid: float) -> None:
    """market-data answers with a quote stamped just before the moment it is asked."""

    def now_quote(symbols: Sequence[str]) -> dict[str, Any]:
        return {s: d.snapshot(bid, bid + 0.04, g.clock.t - dt.timedelta(seconds=0.2)) for s in symbols}

    g.data.quotes = now_quote  # type: ignore[method-assign]


@pytest.mark.parametrize("slow_s", [1.0, 3.0, 5.0, 14.0])  # 1.0 passes without the fix: inside the 2 s allowance
def test_m3_a_slow_poll_never_sells_a_healthy_trade(tmp_path: Path, slow_s: float) -> None:
    g, p = _healthy(tmp_path)
    _slow_account(g, slow_s)
    _live_quote(g, HEALTHY)
    for _ in range(3):
        _poll(g)
    assert g.gw.sent == [] and p.state == "open"


def test_m3_a_slow_poll_still_sells_at_the_stop_and_calls_it_the_stop(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _slow_account(g, 3.0)
    _live_quote(g, 1.0)  # under the premium stop of 1.125
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


@pytest.mark.parametrize("slow_s", [0.0, 3.0, 5.0])  # 0.0 is the control: it passes without the fix
def test_m3_a_slow_chain_read_does_not_lose_the_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_s: float
) -> None:
    g = Rig(tmp_path, "10:30")
    monkeypatch.setattr(decide, "find_signals", lambda two, *a, **k: ([], [sc.signal("10:30")]))
    name = g.r.names["SPY"]
    name.oi, name.marks = {sc.OCC: 5000.0}, list(sc.inputs().marks)
    g.r.halts["SPY"] = HaltState(False)
    refused: list[Mapping[str, Any]] = []
    monkeypatch.setattr(g.r, "decision", lambda rec: refused.append(rec))

    def chain(root: str, expiry: dt.date) -> dict[str, Any]:
        g.clock.advance(slow_s)
        snap = d.snapshot(1.46, 1.50, g.clock.t - dt.timedelta(seconds=0.2))
        snap["impliedVolatility"] = 0.5
        return {sc.OCC: snap}

    g.data.chain = chain  # type: ignore[method-assign]
    g.r.entries(g.clock.t, {"SPY": [sc.bar("10:30")]}, {"SPY": sc.tape()}, set(), 0, None, False, False, None)
    assert g.gw.kinds() == ["entry"], refused


def test_guard_m3_a_quote_really_stamped_ahead_is_still_no_price(tmp_path: Path) -> None:
    """A slow poll explains a quote from while it ran, never one from ten minutes ahead (#725)."""
    g, p = _healthy(tmp_path)
    _slow_account(g, 3.0)
    ahead = 600.0

    def future(symbols: Sequence[str]) -> dict[str, Any]:
        return {s: d.snapshot(0.5, 0.54, g.clock.t + dt.timedelta(seconds=ahead)) for s in symbols}

    g.data.quotes = future  # type: ignore[method-assign]
    _poll(g)
    assert g.r.last_bid[p.trade_id] == HEALTHY and p.exit_reason != "premium"


# ---- the other ways one read brings no price ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["no-bid", "stamped-ahead"])
def test_t3_one_quote_that_is_no_price_never_sells_a_healthy_trade(tmp_path: Path, bad: str) -> None:
    g, p = _healthy(tmp_path)
    g.clock.advance(10)
    g.sync()
    if bad == "no-bid":
        g.quote(0.0)
    else:
        g.quote(HEALTHY, age_s=-600)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"


def test_t3_one_lost_read_right_after_a_restart_never_sells_a_healthy_trade(tmp_path: Path) -> None:
    before, was = _healthy(tmp_path)
    g = Rig(tmp_path)  # a new process on the same state folder
    g.clock.t, g.gw = before.clock.t, before.gw
    g.r.gateway = g.r.book.g = before.gw
    g.r.plans = g.r.store.load_all()
    (p,) = g.r.plans
    assert p is not was and p.state == "open"
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"
    for _ in range(12):
        if not g.gw.sent:
            _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"
    assert g.gw.sent[0]["order"]["limit_price"] == it.collared_limit(HEALTHY, 10.0)  # the last bid, not the fill


def test_t3_the_entrys_own_quote_stands_when_the_first_read_after_the_fill_is_lost(tmp_path: Path) -> None:
    g = _SignalRig(tmp_path)
    g.enter()
    p = g.rig.r.plans[0]
    assert p.last_quote_bid == 1.46 and dt.datetime.fromisoformat(p.last_quote_at) <= g.rig.clock.t
    p.state, p.fill, p.filled_at, p.own_qty = "open", 1.5, g.rig.clock.t.isoformat(), 1
    g.rig.data.quotes = _raises  # type: ignore[method-assign]
    price, age = g.rig.r.last_price(p, g.rig.clock.t, *g.rig.r.bid(p, g.rig.clock.t))
    assert price == 1.46 and age is not None and age < BLIND_S


def test_guard_t3_an_exit_with_no_bid_to_read_keeps_the_wide_collar(tmp_path: Path) -> None:
    """The remembered quote feeds the exit rules only. A sell sent when no bid was read is priced as before."""
    g, p = _healthy(tmp_path)
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.clock.advance(10)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"), price=90.0)  # the stock closes through the invalidation (95)
    p.filled_at = sc.at("10:50").isoformat()
    g.r.step()
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "chart"
    assert g.gw.sent[0]["order"]["limit_price"] == it.collared_limit(HEALTHY, 10.0)


# ---- an entry's own reads ------------------------------------------------------------------------------------------------
class _SignalRig:
    """A finished 10:30 bar with a signal that passes every gate, judged once."""

    def __init__(self, tmp_path: Path) -> None:
        self.rig = Rig(tmp_path, "10:30")
        name = self.rig.r.names["SPY"]
        name.oi, name.marks = {sc.OCC: 5000.0}, list(sc.inputs().marks)
        self.rig.r.halts["SPY"] = HaltState(False)
        snap = d.snapshot(1.46, 1.50, self.rig.clock.t - dt.timedelta(seconds=1))
        snap["impliedVolatility"] = 0.5
        self.rig.data.snapshots = {sc.OCC: snap}

    def enter(self) -> None:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(decide, "find_signals", lambda two, *a, **k: ([], [sc.signal("10:30")]))
            bars, tapes = {"SPY": [sc.bar("10:30")]}, {"SPY": sc.tape()}
            for _ in range(2):  # the second poll finds the bar judged
                self.rig.r.entries(self.rig.clock.t, bars, tapes, set(), 0, None, False, False, None)


@pytest.mark.parametrize("read", ["chain", "usable"])
@pytest.mark.parametrize(("lost", "sent"), [(1, ["entry"]), (2, [])])
def test_t3_one_lost_read_does_not_lose_the_signal_and_two_refuse_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, lost: int, sent: list[str]
) -> None:
    g = _SignalRig(tmp_path)
    real, asked = getattr(g.rig.data, read), []

    def flaky(*a: Any) -> Any:
        asked.append(a)
        if len(asked) <= lost:
            raise DataError("down")
        return real(*a)

    monkeypatch.setattr(g.rig.data, read, flaky)
    g.enter()
    assert g.rig.gw.kinds() == sent and len(asked) == 2


def test_guard_t3_a_contract_market_data_calls_not_usable_is_asked_once_and_refused(tmp_path: Path) -> None:
    g = _SignalRig(tmp_path)
    asked = []

    def no(occ: str) -> bool:
        asked.append(occ)
        return False

    g.rig.data.usable = no  # type: ignore[method-assign]
    g.enter()
    assert g.rig.gw.sent == [] and len(asked) == 1
