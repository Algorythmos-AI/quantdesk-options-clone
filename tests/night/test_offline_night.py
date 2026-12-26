"""The offline night: the real runner and the real execution gateway run a whole session by themselves, with no market
open, in one process and on one test clock (the rig is `tests/night/joined.py`).

The tests need a checkout of quantdesk-execution installed editable in the same environment (its test doubles are
used: the broker, the lease store, the owner's arming). Without it they skip.

    uv pip install --no-deps -e ../quantdesk-execution    # with its requirements installed

The day is the ported script's (`tests.ported.world`): invented prices, a break of the day-before high, a retest, one
entry at 10:26 New York. No recorded market data is read.

Each night runs from 09:20 to 16:05 New York: the owner arms at 09:21, the runner arms at 09:25, the session opens at
09:30 and closes at 16:00, and execution's end-of-day reconcile runs at 16:45.

What the rig cannot run, because the code takes no clock or no client (each is a seam a later change could add):

- `session_job.run` builds its own HTTP clients and its pager and reads `dt.datetime.now`, `time.sleep` and
  `time.monotonic` directly, so its loop and its heartbeat thread are repeated by the rig's driver.
- `HttpMarketData.calendar` reads the host's date for the range it asks for; the service here ignores that range.
- execution's `runtime.build` wires real clients and `utcnow`; the gateway here is built by execution's own test rig.
- execution's trade stream, its minute tick (off-host ping, event publisher) and its Postgres lease are not run.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import itertools
import json
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import chain
from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:  # this repository's own environment does not install execution
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

OCC = "SPY261202C00581000"  # the contract the script's signal picks
QUIET_NIGHTS = ("clean", "stopped", "quiet")
ALL_NIGHTS = (*QUIET_NIGHTS, "md_down", "slow_broker")
MD_DOWN_S = 90.0
SLOW_READ_S = 6.0


@contextlib.contextmanager
def _network_blocked() -> Iterator[None]:
    """The block `tests/conftest.py` puts on every test, held for a night that a module fixture runs."""

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("network access attempted in a test")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(socket.socket, "connect", refuse)
        m.setattr(socket.socket, "connect_ex", refuse)
        m.setattr(socket, "create_connection", refuse)
        m.setattr(socket, "getaddrinfo", refuse)
        yield


def _night(tmp: Path, prepare: Callable[[joined.Night], None] | None = None) -> joined.Night:
    with _network_blocked():
        n = joined.Night(tmp)
        if prepare is not None:
            prepare(n)
        n.run()
        n.end_of_day()
    return n


@pytest.fixture(scope="module")
def clean(tmp_path_factory: pytest.TempPathFactory) -> joined.Night:
    """The script as written: one entry, then a flat tape, so the time rule closes the trade."""
    return _night(tmp_path_factory.mktemp("clean"))


@pytest.fixture(scope="module")
def stopped(tmp_path_factory: pytest.TempPathFactory) -> joined.Night:
    """The same entry, then the contract's bid falls through the resting stop at 10:28:03."""

    def prepare(n: joined.Night) -> None:
        drop = n.at("10:28", 3)
        n.script.bid_paths[OCC] = lambda t: 1.38 if t < drop else 1.00

    return _night(tmp_path_factory.mktemp("stopped"), prepare)


@pytest.fixture(scope="module")
def quiet(tmp_path_factory: pytest.TempPathFactory) -> joined.Night:
    """The stock never breaks its level: a session with no signal."""

    def prepare(n: joined.Night) -> None:
        n.script.entry_signal = False

    return _night(tmp_path_factory.mktemp("quiet"), prepare)


@pytest.fixture(scope="module")
def md_down(tmp_path_factory: pytest.TempPathFactory) -> joined.Night:
    """Market-data answers 503 to both programs for 90 s from 10:27:00, with the position open."""

    def prepare(n: joined.Night) -> None:
        n.faults.add("market_data", "failing", n.at("10:27"), MD_DOWN_S)

    return _night(tmp_path_factory.mktemp("md_down"), prepare)


@pytest.fixture(scope="module")
def slow_broker(tmp_path_factory: pytest.TempPathFactory) -> joined.Night:
    """The broker's account read takes 6 s in the one gateway poll that starts at 10:28:00, the instant a runner poll
    starts too, with the position open."""

    def prepare(n: joined.Night) -> None:
        n.faults.add("broker", "slow", n.at("10:28"), 1.0, seconds=SLOW_READ_S, calls=("account",))

    return _night(tmp_path_factory.mktemp("slow_broker"), prepare)


def _get(request: pytest.FixtureRequest, name: str) -> joined.Night:
    n = request.getfixturevalue(name)
    assert isinstance(n, joined.Night)
    return n


# ---------------------------------------------------------------- level 1: the night runs, and the invariants hold
@pytest.mark.parametrize("name", QUIET_NIGHTS)
def test_both_programs_ran_the_whole_session_by_themselves(name: str, request: pytest.FixtureRequest) -> None:
    """A night that did nothing would pass every invariant: this is the proof that it ran."""
    n = _get(request, name)
    assert n.clock() >= n.at("16:45")
    # the runner: armed on the gateway, traded its names, polled every 10 s to its own end, and ended the session
    armed = n.bot_rows("armed")
    assert len(armed) == 1 and armed[0]["armed"] is True and armed[0]["names"] == ["SPY"]
    assert not n.bot_rows("arm_error") and not n.bot_rows("loop_error") and not n.seen.loop_errors
    assert n.bot_done and len(n.bot_rows("session_end")) == 1
    assert n.seen.runner_polls >= (n.at("15:20") - n.at("09:25")).total_seconds() / n.poll_s
    assert n.seen.heartbeats >= (n.at("15:20") - n.at("09:25")).total_seconds() / joined.HEARTBEAT_S
    assert n.journal.broken() == []
    # execution: polled every 2 s from before the open to after the close, and never failed a poll
    assert n.seen.gateway_polls >= (n.at("16:05") - n.at("09:20")).total_seconds() / joined.GATEWAY_POLL_S
    assert n.seen.poll_failures == [] and n.seen.serve_log == []
    assert not n.rig.gw.disarmed and n.rig.journal.healthy
    # every request either program made was answered, and none was refused
    assert {status for _, _, _, status in n.api_log} <= {200, 202}
    assert {status for _, _, _, status in n.md_log} == {200}
    assert {who for _, who, _, _ in n.md_log} == {"runner", "execution"}
    assert not n.wire.waits


@pytest.mark.parametrize("name", ALL_NIGHTS)
def test_the_invariants_hold_all_night(name: str, request: pytest.FixtureRequest) -> None:
    """Read at the broker, whatever either program believed. They hold on the faulted nights too."""
    n = _get(request, name)
    # never a market order on an option, never a sell larger than the lots held (nor than the lots not already offered)
    assert n.seen.violations == []
    # never more than one position
    assert n.seen.max_positions <= 1
    # every lot that filled had a stop resting at the broker, inside execution's own limit for an unprotected lot
    delays = n.stop_delays()
    assert len(delays) == sum(1 for x in n.b.orders.values() if x.side == "buy" and x.filled)
    assert all(x <= n.rig.oms.cfg.h1_timer_s for x in delays), delays
    assert n.seen.unprotected_s <= n.rig.oms.cfg.h1_timer_s
    # flat by the end of the session: at the broker, in execution, and in the runner; and the runner's own check agrees
    assert n.flat()
    assert n.state_at(n.at("16:00")) == (0, 0, 0)
    assert n.r is not None and n.r.flat is True
    # the broker's fills, execution's journal and the runner's records agree
    assert n.execution_fills() == n.broker_fills()
    assert n.trades_in_bot() == n.trades_at_broker()
    assert n.trades_in_bot_journal() == [(s, buy, sell) for s, _, buy, sell in n.trades_at_broker()]
    assert n.eod == 0  # execution's own end-of-day reconcile of its journal against the broker's fills


def test_fill_to_resting_stop_is_measured(clean: joined.Night, record_property: Callable[[str, object], None]) -> None:
    """The seconds from the entry's fill at the broker to its stop resting there: measured, not chosen (the invariants
    hold it to execution's own limit). Nothing but the gateway's 2 s poll sees a fill here (no trade stream runs), so
    the poll's phase decides it. Run with `-rA` to read it."""
    (delay,) = clean.stop_delays()
    record_property("fill_to_resting_stop_s", delay)
    record_property("longest_unprotected_s", clean.seen.unprotected_s)
    print(f"fill to resting stop: {delay} s; longest unprotected: {clean.seen.unprotected_s} s")
    assert delay >= 0


# ---------------------------------------------------------------- level 2: one trade, end to end
def test_a_night_with_one_entry_and_a_rule_exit(clean: joined.Night) -> None:
    """Entry -> stop rested -> the time rule's exit -> flat -> end-of-day reconcile."""
    n = clean
    orders = [(x.side, x.type, x.status, x.filled) for x in n.b.orders.values()]
    assert orders == [("buy", "limit", "filled", 1), ("sell", "stop", "canceled", 0), ("sell", "limit", "filled", 1)]
    buy, stop, sell = n.b.orders.values()
    assert buy.symbol == stop.symbol == sell.symbol == OCC
    assert buy.filled_at < stop.submitted_at < sell.submitted_at
    assert n.state_at(n.at("10:30")) == (1, 1, 1)  # held, and the stop resting, until the exit
    assert n.exits() == [("time", "10:31:20")]
    events = [x["event"] for x in n.execution_rows() if x.get("schema") == "quantdesk/order_event@1"]
    assert [x for x in events if x in ("fill", "protected", "cancel_confirmed")] == [
        "fill",
        "protected",
        "cancel_confirmed",
        "fill",
    ]
    assert [x["event"] for x in n.bot_rows() if x["event"] in ("entry_sent", "filled", "trade_closed")] == [
        "entry_sent",
        "filled",
        "trade_closed",
    ]
    assert n.bot_rows("verify_flat")[0]["flat"] is True and n.bot_rows("verify_flat")[0]["reconcile_clean"] is True
    assert n.flat() and n.eod == 0


def test_a_night_with_one_entry_and_a_stop_out(stopped: joined.Night) -> None:
    """Entry -> stop rested -> the stop fills at the broker -> both programs learn of it -> flat -> reconcile."""
    n = stopped
    orders = [(x.side, x.type, x.status, x.filled) for x in n.b.orders.values()]
    assert orders == [("buy", "limit", "filled", 1), ("sell", "stop", "filled", 1)]
    assert n.state_at(n.at("10:28")) == (1, 1, 1)
    assert n.state_at(n.at("10:28", 4)) == (0, 0, 0)
    assert n.exits() == [("broker-stop", "10:28:10")]
    assert [x.get("kind") for x in n.execution_rows() if x.get("schema") == "quantdesk/intent@1"] == ["entry"]
    assert n.flat() and n.eod == 0


def test_a_night_with_no_signal_sends_nothing(quiet: joined.Night) -> None:
    assert quiet.seen.placed == [] and quiet.b.orders == {} and quiet.exits() == []
    assert quiet.eod == 0


# ---------------------------------------------------------------- level 3: faulted nights
def _healthy_until_the_fault(n: joined.Night, clean: joined.Night, fault: joined.Fault) -> None:
    """The faulted night's ground: the fault fired, with the position open and its stop resting, on a trade the clean
    night held to its own exit well after the fault ended. `pytest.fail`, so a broken ground is never an xfail."""
    if fault.fired == 0:
        pytest.fail("the fault never fired")
    if n.state_at(fault.start - dt.timedelta(seconds=1)) != (1, 1, 1):
        pytest.fail("no open position with a resting stop when the fault began")
    if clean.state_at(fault.end + dt.timedelta(seconds=30)) != (1, 1, 1):
        pytest.fail("the clean night was not holding the trade through the fault's window")
    if n.trades_at_broker()[0][:3] != clean.trades_at_broker()[0][:3]:
        pytest.fail("the faulted night did not enter the clean night's trade")


def _record(n: joined.Night, record_property: Callable[[str, object], None]) -> None:
    seen = n.observed()
    record_property("observed", json.dumps(seen, default=str))
    print(json.dumps(seen, indent=1, default=str))


def test_market_data_down_for_90s_with_a_position_open_is_recorded(
    md_down: joined.Night, clean: joined.Night, record_property: Callable[[str, object], None]
) -> None:
    """What happens is kept with the test's result (run with `-rA` to read it); only the ground is asserted here."""
    n = md_down
    (fault,) = n.faults.rows
    _healthy_until_the_fault(n, clean, fault)
    down = [(who, path) for at, who, path, status in n.md_log if status == 503]
    assert {who for who, _ in down} == {"runner", "execution"}  # the outage was one outage, for both programs
    assert fault.end - fault.start == dt.timedelta(seconds=MD_DOWN_S)
    _record(n, record_property)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="T3: the stock bars fail in the same outage, and that rule sells (stock-feed-stalled)",
)
def test_market_data_down_for_90s_does_not_sell_a_healthy_trade(md_down: joined.Night, clean: joined.Night) -> None:
    """Ninety seconds without market-data is inside the runner's own blind limit (`feeds.blind_exit_s`, 120 s), and
    the stop rests at the broker throughout: the trade should be held and close as it does on the clean night.

    The broker's mark stands in for the lost quote once execution publishes it. The trade is still sold in the same
    poll, as `stock-feed-stalled`: the outage fails the stock bars too, and that rule is as registered. The quote alone is
    `test_faulted_nights.py::test_a_lost_option_quote_for_90s_does_not_sell_a_healthy_trade`."""
    n = md_down
    (fault,) = n.faults.rows
    _healthy_until_the_fault(n, clean, fault)
    if n.cfg["feeds"]["blind_exit_s"] <= MD_DOWN_S:
        pytest.fail("the outage is no longer inside the blind limit")
    lost = [
        path for at, who, path, status in n.md_log if who == "runner" and status == 503 and "/option/quote/" in path
    ]
    if not lost:
        pytest.fail("the runner lost no quote read")
    assert n.sells_between(fault.start, fault.end) == []
    assert n.state_at(fault.end) == (1, 1, 1)
    assert n.exits() == clean.exits()


def test_a_6s_broker_read_in_one_poll_with_a_position_open_is_recorded(
    slow_broker: joined.Night, clean: joined.Night, record_property: Callable[[str, object], None]
) -> None:
    """What happens is kept with the test's result (run with `-rA` to read it); only the ground is asserted here."""
    n = slow_broker
    (fault,) = n.faults.rows
    _healthy_until_the_fault(n, clean, fault)
    assert fault.fired == 1  # one read, in one poll
    assert n.seen.poll_failures == []  # the slow read was answered: the poll did not fail
    _record(n, record_property)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="B1: the lock is still held in the slow read")
def test_a_slow_broker_read_does_not_hold_the_gateway_lock(slow_broker: joined.Night, clean: joined.Night) -> None:
    """While the broker read waits, the gateway lock should be free, so the engine's own reads are answered. Read
    from execution's real lock by another thread during the read, not from the rig's model of it."""
    n = slow_broker
    (fault,) = n.faults.rows
    _healthy_until_the_fault(n, clean, fault)
    if len(n.seen.lock_held_in_slow_read) != 1:
        pytest.fail("the lock was not tried during the slow read")
    assert n.seen.lock_held_in_slow_read == [False]


def test_a_slow_poll_does_not_sell_a_healthy_trade(slow_broker: joined.Night, clean: joined.Night) -> None:
    """The runner read its clock, then waited 6 s for execution; the quote it read after that was two seconds old, so
    it was stamped ahead of the clock the runner had read, and market-data never failed. The trade should be held and
    close as it does on the clean night."""
    n = slow_broker
    (fault,) = n.faults.rows
    _healthy_until_the_fault(n, clean, fault)
    if n.seen.lock_held_in_slow_read != [True]:
        pytest.fail("execution no longer holds its lock in the slow read: the rig's lock model must follow it")
    waited = sum(w[2] for w in n.wire.waits if fault.start <= w[0] < fault.start + dt.timedelta(seconds=n.poll_s))
    if not [w for w in n.wire.waits if w[0] == fault.start]:
        pytest.fail("the runner's poll did not meet the slow gateway poll: the rig's phase has changed")
    if waited - n.script.quote_age_s <= chain.FUTURE_QUOTE_S:
        pytest.fail("the wait was too short to put the quote's stamp ahead of the runner's clock")
    window = (fault.start, fault.start + dt.timedelta(seconds=n.poll_s))
    quotes = [
        s
        for at, who, path, s in n.md_log
        if who == "runner" and "/option/quote/" in path and window[0] <= at < window[1]
    ]
    if not quotes or set(quotes) != {200} or {s for _, _, _, s in n.md_log} != {200}:
        pytest.fail("the runner was not served a good quote in the slow poll")
    assert n.sells_between(*window) == []
    assert n.state_at(window[1]) == (1, 1, 1)
    assert n.exits() == clean.exits()


# ---------------------------------------------------------------- the fault hook's other modes
@pytest.mark.parametrize(
    ("target", "mode", "seconds"),
    [
        ("market_data", "silent", 0.0),
        ("market_data", "slow", 1.0),
        ("broker", "failing", 0.0),
        ("broker", "silent", 0.0),
    ],
)
def test_the_fault_hook_acts_for_its_interval_only(target: str, mode: str, seconds: float, tmp_path: Path) -> None:
    """A short stretch before the open, with nothing held: the fault meets calls inside its interval, time passes as
    the callers' own timeouts say, and both programs are answered again afterwards."""
    n = joined.Night(tmp_path)
    fault = n.faults.add(target, mode, n.at("09:26"), 20.0, seconds=seconds)
    n.run("09:28")
    assert fault.fired > 0
    inside = {status for at, _, _, status in n.md_log if fault.start < at <= fault.end}
    after = {status for at, _, _, status in n.md_log if at > fault.end + dt.timedelta(seconds=15)}
    assert after == {200}
    if target == "market_data":
        assert inside == ({0} if mode == "silent" else {200})
        answered = [at for at, who, _, _ in n.md_log if who == "execution" and fault.start < at < fault.end]
        each = dt.timedelta(seconds=2.0 if mode == "silent" else seconds)  # execution's own timeout is 2 s
        assert len(answered) > 1 and all(b - a >= each for a, b in itertools.pairwise(answered))
    else:
        assert inside == {200}  # market-data was never the trouble
        assert n.rig.gw.view_fresh()  # the broker is read again
    assert n.seen.loop_errors == [] and n.clock() >= n.at("09:28")
