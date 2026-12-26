"""T3 and M3 after the two reviews of the first fix: what a price is worth when a poll is slow or the quote is lost.

A quote is a fresh bid only up to `feeds.quote_max_age_s`; otherwise the price is the lower of the stale bid and the
broker's mark, aged by the newer; the trade is sold blind once that age passes `feeds.blind_exit_s`. None of that moves
here. What these tests hold:

1. A quote stamped ahead of the poll's clock is as old as it was when its own read was asked, never newer.
2. A mark timed ahead of the moment its state read was answered is no mark.
3. A state with a position row that is no object, or a quantity that is no finite whole number, is an unreadable state.
4. Five lines of the first fix that no test held: each has a test here that fails when the line is changed.
5. Pins of the registered price rule: with no bid from the poll's quote read, the broker's mark alone is the price.
   It reaches the target and it arms breakeven. By the rule, not a preference.

The tests named `guard_` pass without the change they stand beside; those named `pin_` hold a limit left as it is.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import chain
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.runner import Name
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import (
    BLIND_S,
    HEALTHY,
    LOST,
    Broker,
    _entry_poll,
    _healthy,
    _poll,
    _raises,
    _slow_account,
    _sold_blind_at_once,
)

US = dt.timedelta(microseconds=1)
Stamp = Callable[[dt.datetime, dt.datetime, dt.datetime], dt.datetime]  # from the poll's start, the ask and the answer


def _quotes(g: Rig, stamp: Stamp, read_s: float = 0.0, bid: float = HEALTHY) -> None:
    """market-data answers the position's quote read after `read_s`, with a quote stamped where `stamp` says."""
    start: list[dt.datetime] = []
    step = g.r.step

    def poll() -> None:
        start[:] = [g.clock.t]
        step()

    def quotes(symbols: Sequence[str]) -> dict[str, Any]:
        asked = g.clock.t
        g.clock.advance(read_s)
        g.data.broker_time = g.clock.t
        return {s: d.snapshot(bid, bid + 0.04, stamp(start[0], asked, g.clock.t)) for s in symbols}

    g.r.step = poll  # type: ignore[method-assign]
    g.data.quotes = quotes  # type: ignore[method-assign]


def _chain(g: Rig, start: dt.datetime, stamp: Stamp, read_s: Mapping[str, float]) -> None:
    """market-data answers each name's chain read after `read_s[root]`; SPY's quote is stamped where `stamp` says."""

    def chain(root: str, expiry: dt.date) -> dict[str, Any]:
        asked = g.clock.t
        g.clock.advance(read_s.get(root, 0.0))
        g.data.broker_time = g.clock.t
        if root != "SPY":
            return {}
        snap = d.snapshot(1.46, 1.50, stamp(start, asked, g.clock.t))
        snap["impliedVolatility"] = 0.5
        return {sc.OCC: snap}

    g.data.chain = chain  # type: ignore[method-assign]


def _a_name_read_before_spy(g: Rig) -> None:
    g.r.names["AAA"] = Name("AAA", list(sc.inputs().marks), {}, g.day)
    g.r.halts["AAA"] = HaltState(False)
    view = g.view  # type: ignore[attr-defined]
    view["bars"]["AAA"], view["tapes"]["AAA"] = view["bars"]["SPY"], sc.tape()


def _since_start(seconds: float) -> Stamp:
    return lambda start, asked, answered: start + dt.timedelta(seconds=seconds)


def _before_asked(seconds: float) -> Stamp:
    return lambda start, asked, answered: asked - dt.timedelta(seconds=seconds)


def _before_answered(seconds: float) -> Stamp:
    return lambda start, asked, answered: answered - dt.timedelta(seconds=seconds)


# ---- 1: a quote stamped ahead of the poll's clock is as old as it was when its own read was asked -------------------------
def test_m3_a_quote_from_before_its_own_read_does_not_hide_a_lower_mark(tmp_path: Path) -> None:
    """The state read took 30 s. The quote was stamped 3 s after the poll began: 27 s old when it was asked, and the
    broker's mark is under the stop. It is a stale bid beside a lower mark, never a new one."""
    g, p = _healthy(tmp_path, mark=1.0)
    _slow_account(g, 30.0)
    _quotes(g, _since_start(3.0))
    g.r.quote_ages.clear()
    _poll(g)
    assert [a for _, a in g.r.quote_ages] == [27.0]
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


@pytest.mark.parametrize("old_s", [5.0, 5.1, 27.9])  # 5.0 is the control: fresh by the ordinary rule
def test_m3_a_chain_quote_from_before_its_own_read_gets_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_s: float
) -> None:
    """The state read took 30 s; the chain quote was `old_s` old when the chain was asked."""

    def setup(g: Rig, start: dt.datetime) -> None:
        _slow_account(g, 30.0)
        _chain(g, start, _before_asked(old_s), {})

    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), 0.0, setup)
    if old_s <= 5.0:
        assert g.gw.kinds() == ["entry"], decided
    else:
        assert g.gw.kinds() == [] and "stale-quote" in str(decided)


def test_m3_each_chain_read_has_its_own_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The name read before SPY took 30 s. SPY's own read was quick, and its quote 27.9 s old when asked."""

    def setup(g: Rig, start: dt.datetime) -> None:
        _a_name_read_before_spy(g)
        _chain(g, start, _since_start(2.1), {"AAA": 30.0})

    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), 0.0, setup)
    assert g.gw.kinds() == [] and "stale-quote" in str(decided)


@pytest.mark.parametrize("state_s", [0.0, 30.0])
def test_guard_m3_a_quote_made_during_its_own_read_has_age_zero(tmp_path: Path, state_s: float) -> None:
    """The quote read took 3 s and the quote was made 0.2 s before its answer, whatever the poll did before."""
    g, p = _healthy(tmp_path, mark=1.0)
    if state_s:
        _slow_account(g, state_s)
    _quotes(g, _before_answered(0.2), read_s=3.0)
    g.r.quote_ages.clear()
    _poll(g)
    assert [a for _, a in g.r.quote_ages] == [0.0]
    assert g.gw.sent == [] and g.r.last_bid[p.trade_id] == HEALTHY


def test_guard_m3_a_chain_quote_made_during_its_own_read_is_entered_after_a_slow_earlier_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def setup(g: Rig, start: dt.datetime) -> None:
        _a_name_read_before_spy(g)
        _chain(g, start, _before_answered(0.2), {"AAA": 30.0, "SPY": 3.0})

    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), 0.0, setup)
    assert g.gw.kinds() == ["entry"], decided
    assert [a for _, a in g.r.quote_ages] == [0.0]


@pytest.mark.parametrize("ends_in_s", [3.0, -1.0])  # -1.0 is the control: the pause is over, and the entry goes
def test_guard_m3_a_slow_state_read_opens_no_time_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends_in_s: float
) -> None:
    """A halt pause ends 3 s after the poll began; the state read takes 30 s and the chain quote is 0.2 s old when
    asked. The poll's own clock decides the pause, as it does every time gate."""

    def setup(g: Rig, start: dt.datetime) -> None:
        pause = dt.timedelta(minutes=float(g.r.cfg["gates"]["halt_pause_min"]))
        g.r.halts["SPY"] = HaltState(False, None, start - pause + dt.timedelta(seconds=ends_in_s))
        _slow_account(g, 30.0)
        _chain(g, start, _before_asked(0.2), {})

    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), 0.0, setup)
    if ends_in_s < 0:
        assert g.gw.kinds() == ["entry"], decided
    else:
        assert g.gw.kinds() == [] and "halt" in str(decided[-1])


def test_guard_m3_a_slow_state_read_does_not_bring_the_flatten_forward(tmp_path: Path) -> None:
    """The poll begins 3 s before the trade's flatten time and its state read takes 30 s: not this poll's to flatten."""
    g = Rig(tmp_path, "15:09")
    p = g.open_plan()
    g.minute_rows("15:09")
    g.clock.t = g.r.flatten_for(p) - dt.timedelta(seconds=3)
    g.sync()
    _slow_account(g, 30.0)
    _quotes(g, _before_asked(0.2))
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    _poll(g)
    assert g.gw.kinds() == ["flatten"]


# ---- 2: a mark timed ahead of the moment its state read was answered is no mark -----------------------------------------
MarkTime = Callable[[dt.datetime, dt.datetime], dt.datetime]  # from the moment the state was asked and its answer


class State:
    """The order service's engine state (`engine_state@1`) as its gateway builds it, read through `parse_state`: each
    position row carries `broker_mark` (a number, or null) and `broker_mark_at` (when the gateway's read of the broker
    came back, in UTC; null with a null price), and `as_of` is the time of the answer."""

    def __init__(self, g: Rig, mark: float | None = None) -> None:
        self.mark = mark
        self.read_s = 0.0  # how long the engine waits for the answer
        self.mark_at: MarkTime = lambda asked, answered: answered
        self.rows: Callable[[list[dict[str, Any]]], Any] = lambda rows: rows
        real = g.gw.account

        def account() -> it.AccountView:
            asked = g.clock.t
            g.clock.advance(self.read_s)
            g.data.broker_time = g.gw.now = g.clock.t
            v = real()
            at = self.mark_at(asked, g.clock.t).astimezone(dt.UTC).isoformat()
            rows: list[dict[str, Any]] = [
                {
                    "intent_id": x.intent_id,
                    "asset_class": x.asset_class,
                    "symbol": x.symbol,
                    "occ": x.symbol,
                    "qty": x.qty,
                    "avg_price": 1.5,
                    "stop_price": 1.12,
                    "protected_at_broker": x.protected,
                    "stop_order_ids": [],
                    "broker_mark": self.mark,
                    "broker_mark_at": None if self.mark is None else at,
                }
                for x in v.positions
            ]
            return it.parse_state(
                {
                    "schema": "quantdesk-execution/engine_state@1",
                    "as_of": v.as_of.astimezone(dt.UTC).isoformat(),
                    "armed": v.armed,
                    "ledger_ok": v.ledger_ok,
                    "positions": self.rows(rows),
                    "reconcile": {"clean": v.ok, "codes": [], "as_of": v.as_of.astimezone(dt.UTC).isoformat()},
                }
            )

        g.gw.account = account  # type: ignore[method-assign]


def _after_answer(seconds: float) -> MarkTime:
    return lambda asked, answered: answered + dt.timedelta(seconds=seconds)


@pytest.mark.parametrize(("ahead_s", "a_mark"), [(2.0, True), (2.000001, False), (600.0, False)])
def test_t3_a_mark_timed_ahead_of_its_state_answer_is_no_mark(tmp_path: Path, ahead_s: float, a_mark: bool) -> None:
    """The first poll of a trade, and its quote read fails. The state read took 3 s and the mark's time is `ahead_s`
    after its answer. With a mark the trade is held; with none it is sold blind at once, as with no mark at all."""
    g = Rig(tmp_path)
    p = g.open_plan()
    state = State(g, HEALTHY)
    state.read_s, state.mark_at = 3.0, _after_answer(ahead_s)
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    start = g.clock.t
    g.r.step()
    if a_mark:
        assert g.gw.sent == [] and g.r.mark_seen == {sc.OCC: (HEALTHY, start)}
    else:
        assert _sold_blind_at_once(g, p) and g.r.mark_seen == {}


def test_t3_a_low_mark_timed_ahead_of_its_state_answer_sells_nothing(tmp_path: Path) -> None:
    """A healthy quote 6 s old, and a mark under the stop whose time is ten minutes after the state's answer."""
    g, p = _healthy(tmp_path)
    State(g, 1.0).mark_at = _after_answer(600.0)
    g.quote(HEALTHY, age_s=-4)
    _poll(g)
    assert g.gw.sent == [] and p.state == "open" and g.r.mark_seen == {}


def test_t3_a_mark_timed_ahead_of_its_state_answer_leaves_the_last_mark_standing(tmp_path: Path) -> None:
    """As a mark that goes null: the last good one stands and ages."""
    g, p = _healthy(tmp_path)
    state = State(g, HEALTHY)
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    seen = g.r.mark_seen[sc.OCC]
    state.mark, state.mark_at = 1.0, _after_answer(600.0)
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert g.gw.sent == [] and p.state == "open" and g.r.mark_seen == {sc.OCC: seen}


def test_guard_t3_a_mark_read_while_a_slow_state_read_ran_is_a_mark(tmp_path: Path) -> None:
    """The gateway read the broker 0.1 s before it answered, 4.9 s after the poll began: ahead of the poll's clock,
    never of the answer. The mark is as old as the poll's start, not newer."""
    g = Rig(tmp_path)
    p = g.open_plan()
    state = State(g, HEALTHY)
    state.read_s, state.mark_at = 5.0, _after_answer(-0.1)
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    start = g.clock.t
    g.r.step()
    assert g.gw.sent == [] and p.state == "open" and g.r.mark_seen == {sc.OCC: (HEALTHY, start)}


# ---- 3: a state that cannot be read is an unreadable state, never an exception out of the poll --------------------------
ROW: dict[str, Any] = {"intent_id": "", "asset_class": "option", "occ": sc.OCC, "qty": 1, "protected_at_broker": True}
NOT_A_ROW: dict[str, Any] = {"null": None, "number": 1, "text": "x", "list": [], "list-of-one": [1], "true": True}
NOT_A_QUANTITY: dict[str, Any] = {
    "infinite": float("inf"),
    "minus-infinite": float("-inf"),
    "not-a-number": float("nan"),
    "text": "1",
    "null": None,
    "a-fraction": 1.5,
    "true": True,
    "list": [1],
    "object": {},
}
NOT_A_STATE: dict[str, dict[str, Any]] = {
    "positions-are-text": {"positions": "abc"},
    "positions-are-null": {"positions": None},
    "positions-are-an-object": {"positions": {}},
    "positions-are-empty-text": {"positions": ""},
    "positions-are-a-filled-object": {"positions": {sc.OCC: ROW}},
    "an-infinite-kill-state": {"kill_state": float("inf")},
    "a-time-off-the-calendar": {"as_of": "9999-12-31T23:59:59-23:59"},
}


def _as_sent(body: Mapping[str, Any]) -> Any:
    """Through JSON text, as the engine's client reads the answer (`Infinity` and `NaN` come back as numbers)."""
    return json.loads(json.dumps(body))


def _state_body(**over: Any) -> dict[str, Any]:
    body = {"as_of": sc.at("11:00").isoformat(), "armed": True, "ledger_ok": True, "positions": [ROW]}
    return {**body, "reconcile": {"clean": True, "codes": []}, **over}


@pytest.mark.parametrize("row", list(NOT_A_ROW))
def test_a_state_with_a_position_row_that_is_no_object_is_unreadable(row: str) -> None:
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(positions=[ROW, NOT_A_ROW[row]])))


@pytest.mark.parametrize("qty", list(NOT_A_QUANTITY))
def test_a_state_with_a_quantity_that_is_no_finite_whole_number_is_unreadable(qty: str) -> None:
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(positions=[{**ROW, "qty": NOT_A_QUANTITY[qty]}])))


@pytest.mark.parametrize("what", list(NOT_A_STATE))
def test_a_state_that_cannot_be_read_never_raises_anything_else(what: str) -> None:
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(**NOT_A_STATE[what])))


@pytest.mark.parametrize(("qty", "read"), [(1, 1), (1.0, 1), (3, 3), (0, 0), (-1, -1), (2**63, 2**63)])
def test_guard_a_whole_quantity_is_read_as_it_is(qty: Any, read: int) -> None:
    (row,) = it.parse_state(_as_sent(_state_body(positions=[{**ROW, "qty": qty}]))).positions
    assert row.qty == read and type(row.qty) is int


NOT_A_NAME: dict[str, Any] = {"null": None, "empty": "", "blank": " ", "number": 1, "true": True, "list": [sc.OCC]}


@pytest.mark.parametrize("name", [*NOT_A_NAME, "missing"])
def test_a_state_with_an_option_row_that_names_no_contract_is_unreadable(name: str) -> None:
    """The underlying in `symbol` is not the contract's name: read as one, the held contract looks gone."""
    row = {**ROW, "symbol": "SPY", "occ": NOT_A_NAME.get(name)}
    if name == "missing":
        del row["occ"]
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(positions=[row])))


@pytest.mark.parametrize("name", list(NOT_A_NAME))
def test_a_state_with_a_share_row_that_names_no_symbol_is_unreadable(name: str) -> None:
    row = {**ROW, "asset_class": "stock", "symbol": NOT_A_NAME[name], "occ": None}
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(positions=[row])))


def test_guard_what_the_gateway_sends_is_read() -> None:
    """No position is an empty list. A share row has a null `occ` and goes by its `symbol`."""
    assert it.parse_state(_as_sent(_state_body(positions=[]))).positions == ()
    share = {**ROW, "asset_class": "stock", "symbol": "SPY", "occ": None}
    rows = it.parse_state(_as_sent(_state_body(positions=[{**ROW, "symbol": "SPY"}, share]))).positions
    assert [x.symbol for x in rows] == [sc.OCC, "SPY"]


BAD_STATES: dict[str, Callable[[list[dict[str, Any]]], Any]] = {
    "a-null-row": lambda rows: [*rows, None],
    "a-text-row": lambda rows: ["x", *rows],
    "a-list-row": lambda rows: [*rows, []],
    "rows-are-text": lambda rows: "abc",
    "rows-are-an-object": lambda rows: {},
    "rows-are-empty-text": lambda rows: "",
    "a-null-contract-name": lambda rows: [{**rows[0], "occ": None}],
    "an-empty-contract-name": lambda rows: [{**rows[0], "occ": ""}],
    "an-infinite-quantity": lambda rows: [{**rows[0], "qty": float("inf")}],
    "a-quantity-in-text": lambda rows: [{**rows[0], "qty": "1"}],
    "a-fraction-of-a-contract": lambda rows: [{**rows[0], "qty": 1.5}],
    "true-for-a-quantity": lambda rows: [{**rows[0], "qty": True}],
}


@pytest.mark.parametrize("bad", list(BAD_STATES))
def test_an_unreadable_state_is_one_gateway_fault_and_the_next_poll_goes_on(tmp_path: Path, bad: str) -> None:
    """The poll that cannot read the state raises nothing, sends nothing and counts the fault; the trade is managed
    again from the next state that can be read."""
    g, p = _healthy(tmp_path)
    state = State(g, HEALTHY)
    state.rows = lambda rows: _as_sent({"rows": BAD_STATES[bad](rows)})["rows"]
    g.quote(1.0, age_s=-9)  # under the stop: a poll that managed the trade would sell it
    _poll(g)
    assert g.r.gateway_faults == 1 and g.gw.sent == [] and p.state == "open"
    state.rows = lambda rows: rows
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.r.gateway_faults == 0 and g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


# ---- 4: five lines of the first fix that no test held -------------------------------------------------------------------
def test_t3_a_mark_read_during_a_slow_state_read_ages_from_the_polls_start(tmp_path: Path) -> None:
    """Holds the cap of a mark's time at the poll's clock (`min(now, ...)` in `step`). The state read took 15 s and the
    gateway read the broker 1 s before it answered. The mark then stands still and every quote read fails: the trade
    is sold blind by the first poll more than `blind_exit_s` after the poll that saw the mark began, not 14 s later."""
    g = Rig(tmp_path)
    p = g.open_plan()
    state = State(g, HEALTHY)
    state.read_s, state.mark_at = 15.0, _after_answer(-1.0)
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    start = g.clock.t
    g.r.step()
    assert g.r.mark_seen == {sc.OCC: (HEALTHY, start)}
    state.read_s = 0.0
    while not g.gw.sent and g.clock.t < start + dt.timedelta(seconds=300):
        _poll(g)
    assert _sold_blind_at_once(g, p) and (g.clock.t - start).total_seconds() == BLIND_S + 5


@pytest.mark.parametrize(("after_s", "a_price"), [(1.0, True), (2.0, True), (2.000001, False)])
def test_m3_a_quote_counts_as_made_during_its_read_up_to_two_seconds_after_the_answer(
    tmp_path: Path, after_s: float, a_price: bool
) -> None:
    """Holds the upper edge of the window (`<= after + ahead`). The quote read took 3 s; the quote is stamped `after_s`
    after its answer. Up to FUTURE_QUOTE_S it is a fresh bid of age 0; past it, it is stamped ahead of the clock and
    is no price (there is no mark here, so the trade is sold blind)."""
    g, p = _healthy(tmp_path)
    _quotes(g, lambda start, asked, answered: answered + dt.timedelta(seconds=after_s), read_s=3.0)
    g.r.quote_ages.clear()
    _poll(g)
    if a_price:
        assert g.gw.sent == [] and p.state == "open"
        assert [a for _, a in g.r.quote_ages] == [0.0] and g.r.last_bid[p.trade_id] == HEALTHY
    else:
        assert _sold_blind_at_once(g, p)


@pytest.mark.parametrize(
    ("since_s", "age_s", "reason"), [(1.5, -1.5, ""), (2.0, -2.0, ""), (2.000001, 27.999999, "premium")]
)
def test_pin_m3_a_quote_within_two_seconds_of_the_polls_clock_is_judged_on_that_clock(
    tmp_path: Path, since_s: float, age_s: float, reason: str
) -> None:
    """Holds the lower edge of the window (`start + ahead <`). The state read took 30 s; the quote is stamped `since_s`
    after the poll began and the mark is under the stop. Up to FUTURE_QUOTE_S the quote is judged on the poll's clock,
    as it always was, and is a fresh bid; past it, it is as old as it was when asked, and the lower mark is the price.
    A limit left as it is: after a slow earlier read such a quote is judged younger than it was when asked."""
    g, p = _healthy(tmp_path, mark=1.0)
    _slow_account(g, 30.0)
    _quotes(g, _since_start(since_s))
    g.r.quote_ages.clear()
    _poll(g)
    assert [a for _, a in g.r.quote_ages] == [age_s]
    assert p.exit_reason == reason and g.gw.kinds() == (["exit"] if reason else [])


def test_m3_the_window_and_the_age_it_gives() -> None:
    """Both edges and the age, on `chain.stamped_during` itself: a poll of clock `start`, a read asked 30 s later and
    answered 3 s after that."""
    contract = chain.parse_occ(sc.OCC)
    assert contract is not None
    start = sc.at("11:00")
    asked, after = start + dt.timedelta(seconds=30), start + dt.timedelta(seconds=33)

    def age(since_start_s: float | None) -> float | None:
        at = None if since_start_s is None else start + dt.timedelta(seconds=since_start_s)
        (q,) = chain.stamped_during([chain.Quote(contract, 1.0, 1.1, at, None, None, 0.0)], start, asked, after)
        return q.age_s(start)

    assert age(None) is None
    assert [age(-4.0), age(0.0), age(2.0)] == [4.0, 0.0, -2.0]  # the poll's clock: not in the window
    assert [age(2.000001), age(3.0), age(29.0)] == [27.999999, 27.0, 1.0]  # as old as when its read was asked
    assert [age(30.0), age(31.5), age(33.0), age(35.0)] == [0.0, 0.0, 0.0, 0.0]  # made during its own read
    assert age(35.000001) == -35.000001  # ahead of the answer: left as it is, and refused as stamped ahead


def test_m3_after_a_slow_chain_read_the_greeks_are_modelled_on_the_polls_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holds `with_model` on the poll's clock, not the clock after the answer: the time to expiry is a time gate like
    any other. The chain read took 5 s and brought no greeks, so the delta and the volatility are worked out here."""
    start = sc.at("10:30", 2)
    clocks: list[dt.datetime] = []
    real = chain.with_model

    def with_model(quotes: Sequence[chain.Quote], spot: float, now: dt.datetime) -> list[chain.Quote]:
        clocks.append(now)
        return real(quotes, spot, now)

    def setup(g: Rig, begun: dt.datetime) -> None:
        def no_greeks(root: str, expiry: dt.date) -> dict[str, Any]:
            g.clock.advance(5.0)
            g.data.broker_time = g.clock.t
            snap = d.snapshot(1.46, 1.50, g.clock.t - dt.timedelta(seconds=0.2))
            del snap["greeks"], snap["impliedVolatility"]
            return {sc.OCC: snap} if root == "SPY" else {}

        g.data.chain = no_greeks  # type: ignore[method-assign]
        monkeypatch.setattr(chain, "with_model", with_model)

    g, decided = _entry_poll(tmp_path, monkeypatch, start, 0.0, setup)
    assert g.gw.kinds() == ["entry"] and "'modelled': True" in str(decided)
    assert clocks == [start] and g.clock.t == start + dt.timedelta(seconds=5)


def test_m3_after_a_slow_state_read_the_greeks_are_modelled_on_the_polls_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above with the slow read before the chain's own: not the clock at which the chain was asked either."""
    start = sc.at("10:30", 2)
    clocks: list[dt.datetime] = []
    real = chain.with_model

    def with_model(quotes: Sequence[chain.Quote], spot: float, now: dt.datetime) -> list[chain.Quote]:
        clocks.append(now)
        return real(quotes, spot, now)

    def setup(g: Rig, begun: dt.datetime) -> None:
        _slow_account(g, 30.0)
        monkeypatch.setattr(chain, "with_model", with_model)

    g, decided = _entry_poll(tmp_path, monkeypatch, start, 0.0, setup)
    assert g.gw.kinds() == ["entry"], decided
    assert clocks == [start] and g.clock.t == start + dt.timedelta(seconds=30)


def test_t3_a_closed_trade_in_the_same_contract_does_not_keep_the_mark_new(tmp_path: Path) -> None:
    """Holds the mark being dropped for a new ACTIVE trade only, not for every plan of the day. A first trade has
    closed and a second is open in the same contract. Its mark stands still (the gateway reads it anew every poll) and
    every quote read fails: the mark ages, and the trade is sold blind `blind_exit_s` after the mark was first seen."""
    g, p = _healthy(tmp_path)
    Broker(g, HEALTHY)
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("filled", 1, 1.12, g.clock.t.isoformat())
    )
    g.gw.positions = []
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    assert p.state == "closed"
    before = len(g.gw.sent)
    p2 = g.open_plan(n=2)
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    seen = g.clock.t
    assert g.r.mark_seen == {sc.OCC: (HEALTHY, seen)} and len(g.gw.sent) == before
    while len(g.gw.sent) == before and g.clock.t < seen + dt.timedelta(seconds=300):
        _poll(g)
    assert p2.exit_reason == "blind" and (g.clock.t - seen).total_seconds() == BLIND_S + 10


# ---- 5: pins of the registered price rule: a mark alone is the price ----------------------------------------------------
@pytest.mark.parametrize("lost", list(LOST))
def test_pin_t3_by_the_rule_a_mark_alone_reaches_the_target_and_the_target_exit_is_sent(
    tmp_path: Path, lost: str
) -> None:
    """By the registered price rule, not a preference (#758; `docs/differences.md` 10a): when the poll's quote read
    brings no bid, the price is the broker's mark. Filled at 1.5, the target is 2.25; the last bid was 2.20 and the mark
    is 2.30. The mark reaches the target, and the target exit is sent."""
    g = Rig(tmp_path)
    p = g.open_plan()
    Broker(g, 2.30)
    g.minute_rows("11:00")
    g.quote(2.20)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "target" and p.state == "exiting"


@pytest.mark.parametrize("lost", list(LOST))
def test_pin_t3_by_the_rule_a_mark_alone_arms_breakeven(tmp_path: Path, lost: str) -> None:
    """By the registered price rule, not a preference (#758; `docs/differences.md` 10a): breakeven arms at 1.875. The
    bid was 1.6; on the one poll whose quote read brings no bid the mark is 1.9. The mark is the best price seen and it
    arms breakeven; nothing is sold, and breakeven stays armed when the bid is back."""
    g, p = _healthy(tmp_path, mark=1.9)
    good = g.data.quotes
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    _poll(g)
    assert p.breakeven and p.best_bid == 1.9 and g.gw.sent == [] and p.state == "open"
    g.data.quotes = good  # type: ignore[method-assign]
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    assert p.breakeven and p.best_bid == 1.9 and g.gw.sent == [] and p.state == "open"
