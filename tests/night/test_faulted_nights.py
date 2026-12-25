"""Whole nights with a fault in the order service or the broker, in the night's real order: the bot is up at 09:25 and
the owner's arming comes at 09:48 (the rig's additions are in `tests/night/faulted.py`).

Every night ends in the same checks (`_clean_end`): flat everywhere, every order at the broker in execution's journal,
both programs' books equal to the broker's fills, the end-of-day reconcile clean, and no refusal but those a night
names. Before them each night proves that its fault happened (`pytest.fail`, so a broken ground is never an xfail).

Seconds are read at the broker at least once a second and at every wait inside a program. A night prints what it
measured: run with `-rA`. The broker is a double, so its own delays (how fast it confirms a cancel) are chosen here.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:  # this repository's own environment does not install execution
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

from tests.night.faulted import ARMED_AT, FaultedNight
from tests.night.test_offline_night import OCC, _network_blocked

Prop = Callable[[str, object], None]
DOWN_S = 20.0  # from the end of a process to the start of the next
LEASE_S = 120.0  # execution's lease: the next process may not write until the dead one's has run out
EXIT_DUE = ("10:31", 10)  # the poll in which the time rule closes the script's trade
QUOTES_LOST_S = 90.0


def _night(tmp: Path, prepare: Callable[[FaultedNight], object] = lambda n: None) -> FaultedNight:
    n = FaultedNight(tmp)
    prepare(n)
    with _network_blocked():
        n.run(arm_at=ARMED_AT)
        n.end_of_day()
    return n


def _is_sell(req: Any) -> bool:
    return bool(req.side == "sell" and req.type == "limit")


def _is_stop(req: Any) -> bool:
    return bool(req.side == "sell" and req.type in ("stop", "stop_limit"))


def _hhmmss(t: dt.datetime) -> str:
    return t.strftime("%H:%M:%S")


def _record(n: FaultedNight, record_property: Prop) -> None:
    seen = {
        **n.observed(),
        "died": [_hhmmss(x) for x in n.died_at],
        "next_process_up": [_hhmmss(x) for x in n.up_at],
        "next_process_holds_the_lease": [_hhmmss(x) for x in n.lease_at],
        "seconds_without_a_working_stop": [(_hhmmss(a), s) for a, s in n.without_a_stop()],
        "longest_with_neither_a_stop_nor_a_working_sell_s": n.seen.unprotected_s,
        "gateway_armed": [(_hhmmss(a), armed, codes) for a, armed, codes in n.arming],
        "refusals": n.refusals(),
    }
    record_property("observed", json.dumps(seen, default=str))
    print(json.dumps(seen, indent=1, default=str))


def _clean_end(n: FaultedNight, refused: frozenset[tuple[str, ...]] = frozenset()) -> None:
    assert n.seen.violations == [] and n.seen.max_positions == 1 and n.seen.max_contracts == 1
    assert n.flat() and n.r is not None and n.r.flat is True
    assert n.eod == 0 and n.bot_rows("verify_flat")[-1]["reconcile_clean"] is True
    # every order at the broker is one execution journalled, and none is left working
    ours = {x.get("broker_order_id") for x in n.execution_rows()}
    assert set(n.b.orders) <= ours
    assert n.execution_fills() == n.broker_fills()
    assert n.trades_in_bot() == n.trades_at_broker()
    assert n.trades_in_bot_journal() == [(s, buy, sell) for s, _, buy, sell in n.trades_at_broker()]
    # one lot bought and one sold, whatever happened between
    assert sorted((f.side, int(f.qty)) for f in n.b.fill_log) == [("buy", 1), ("sell", 1)]
    assert {codes for _, codes in n.refusals()} <= refused
    assert n.seen.loop_errors == [] and n.seen.poll_failures == [] and n.seen.serve_log == []


def _restarted(n: FaultedNight) -> None:
    if len(n.died_at) != 1 or len(n.up_at) != 1 or len(n.lease_at) != 1:
        pytest.fail("the order service did not end once, start once and take the lease once")
    if not 0 < (n.lease_at[0] - n.died_at[0]).total_seconds() <= LEASE_S + 2 * joined.GATEWAY_POLL_S:
        pytest.fail("the next process did not wait for the old lease as expected")


# ---------------------------------------------------------------- the real order of the night
def test_the_bot_is_up_first_and_the_arming_comes_at_0948(tmp_path: Path, record_property: Prop) -> None:
    """The runner starts against a gateway that is not armed, and trades once it is, on its own heartbeats alone."""
    n = _night(tmp_path)
    _record(n, record_property)
    (armed,) = n.armed_at()
    assert n.at(ARMED_AT) <= armed <= n.at(ARMED_AT, 4)
    row = n.bot_rows("armed")[0]
    assert row["ts"][11:16] == "09:25" and row["armed"] is False
    assert n.exits() == [("time", "10:31:20")]
    _clean_end(n)


# ---------------------------------------------------------------- a held exit
@pytest.mark.parametrize("bid", ["steady", "falling"])
@pytest.mark.parametrize("late_s", [0.5, 1.0, 5.0, 15.0])
def test_an_exit_whose_stops_cancel_is_confirmed_late_goes_out_once(
    tmp_path: Path, record_property: Prop, late_s: float, bid: str
) -> None:
    """The bid holds, or loses a cent every five seconds from the first post on. While the cancel is out the stop may
    still work or not (the broker says which only at the end), so that time is measured on its own."""

    def prepare(n: FaultedNight) -> None:
        n.cancels_confirmed_after(late_s)
        if bid == "falling":
            n.script.bid_paths[OCC] = lambda t: (
                1.38 if n.cancel_asked is None else round(1.38 - 0.01 * ((t - n.cancel_asked).total_seconds() // 5), 2)
            )

    n = _night(tmp_path, prepare)
    _record(n, record_property)
    if n.cancel_asked is None or n.cancel_done is None:
        pytest.fail("no cancel was asked and confirmed late")
    # the bot posted the same exit until it went: one intent
    assert len([x for x in n.execution_rows() if x.get("kind") in ("exit", "flatten")]) == 1
    sells = [x for x in n.seen.placed if x["side"] == "sell" and x["type"] == "limit"]
    sent = dt.datetime.fromisoformat(sells[0]["at"])
    waited = (sent - n.cancel_asked).total_seconds()
    measured = {
        "bid": bid,
        "cancel_confirmed_after_s": (n.cancel_done - n.cancel_asked).total_seconds(),
        "first_post_to_sell_s": waited,
        "cancel_confirmed_to_sell_s_with_no_stop_and_no_sell": (sent - n.cancel_done).total_seconds(),
        "bid_at_first_post": 1.38,
        "sells": [(x["at"][11:19], x.get("limit")) for x in sells],
        "sold_at": [(str(f.price)) for f in n.b.fill_log if f.side == "sell"],
        "without_a_stop": [(_hhmmss(a), s) for a, s in n.without_a_stop()],
        "neither_s": n.seen.unprotected_s,
    }
    print("MEASURED", json.dumps(measured, default=str))
    record_property("measured", json.dumps(measured, default=str))
    held = [h["codes"] for t in n.rig.oms.trades.values() for h in t.held_exits.values()]
    assert held in ([], [["EXIT_DEFERRED_STOP_UNCONFIRMED"]])
    assert waited >= late_s and len(sells) == 1
    assert waited <= late_s + (n.poll_s + joined.GATEWAY_POLL_S if held else 1.0)
    _clean_end(n)


# ---------------------------------------------------------------- the order service restarts
def test_a_restart_with_a_trade_open_leaves_its_stop_resting(tmp_path: Path, record_property: Prop) -> None:
    n = _night(tmp_path, lambda n: n.dies_at(n.at("10:28", 30), DOWN_S))
    _record(n, record_property)
    _restarted(n)
    if n.state_at(n.died_at[0]) != (1, 1, 1):
        pytest.fail("no open position with a resting stop when the process ended")
    assert [s for at, s in n.without_a_stop() if at >= n.died_at[0]] == []
    assert n.exits() == [("time", "10:31:20")]
    _clean_end(n)


def test_an_exit_due_while_the_next_process_waits_for_the_lease_goes_out_after_it(
    tmp_path: Path, record_property: Prop
) -> None:
    """The exit is refused with the lease's code, posted again, and sold once. The stop rests until then."""
    n = _night(tmp_path, lambda n: n.dies_at(n.at("10:30", 40), DOWN_S))
    _record(n, record_property)
    _restarted(n)
    if not n.up_at[0] < n.at(*EXIT_DUE) < n.lease_at[0]:
        pytest.fail("the exit did not fall due while the next process waited for the lease")
    assert n.refusals()  # these are the night's named refusals
    (sell,) = [x for x in n.seen.placed if x["side"] == "sell" and x["type"] == "limit"]
    late = (dt.datetime.fromisoformat(sell["at"]) - n.lease_at[0]).total_seconds()
    record_property("exit_after_the_lease_s", late)
    assert 0 <= late <= n.poll_s + joined.GATEWAY_POLL_S
    _clean_end(n, refused=frozenset({("LEASE_NOT_HELD",)}))


def test_a_restart_just_after_the_broker_took_the_stop_keeps_that_stop(tmp_path: Path, record_property: Prop) -> None:
    n = _night(tmp_path, lambda n: n.dies_after_accept(_is_stop, DOWN_S))
    _record(n, record_property)
    _restarted(n)
    assert len([x for x in n.seen.placed if x["type"] in ("stop", "stop_limit")]) == 1  # not a second one beside it
    assert [s for at, s in n.without_a_stop() if at >= n.died_at[0]] == []
    _clean_end(n)


def test_a_restart_just_after_the_broker_took_a_sell_that_fills_books_it(tmp_path: Path, record_property: Prop) -> None:
    n = _night(tmp_path, lambda n: n.dies_after_accept(_is_sell, DOWN_S))
    _record(n, record_property)
    _restarted(n)
    assert len([x for x in n.seen.placed if x["type"] == "limit" and x["side"] == "sell"]) == 1
    _clean_end(n)


def test_a_restart_just_after_the_broker_took_a_sell_that_does_not_fill(tmp_path: Path, record_property: Prop) -> None:
    """The bid falls away under the sell's limit as the process ends. Its stop was cancelled for the sell, so until the
    next process holds the lease only that sell works, at a price nobody pays."""

    def prepare(n: FaultedNight) -> None:
        n.script.bid_paths[OCC] = lambda _t: 1.20 if n.died_at else 1.38
        n.dies_after_accept(_is_sell, DOWN_S)

    n = _night(tmp_path, prepare)
    _record(n, record_property)
    _restarted(n)
    bare = [(at, s) for at, s in n.without_a_stop() if at >= n.died_at[0]]
    if not bare:
        pytest.fail("the stop was never away")
    at, seconds = bare[0]
    record_property("without_a_working_stop_s", seconds)
    print(f"without a working stop: {seconds} s, of which {(n.lease_at[0] - at).total_seconds()} s before the lease")
    assert seconds != float("inf"), "no stop rested again"
    # judged from the lease: before it the next process may write nothing
    assert (at + dt.timedelta(seconds=seconds) - n.lease_at[0]).total_seconds() <= n.rig.oms.cfg.h1_timer_s
    _clean_end(n)


def test_a_sell_lost_in_a_crash_leaves_no_position_without_a_stop_while_lookups_go_unanswered(
    tmp_path: Path, record_property: Prop
) -> None:
    """The stop was cancelled for a sell the broker never got, and nobody can ask the broker about that sell for ten
    minutes. The next process rests the stop again long before that, and the exit goes out once lookups are back."""
    n = _night(tmp_path, lambda n: n.dies_sending(_is_sell, DOWN_S, lookups_lost_s=600))
    _record(n, record_property)
    _restarted(n)
    if n.lookups_back is None or n.b.fail_gets != 0:
        pytest.fail("the lookups did not fail and come back")
    at, seconds = next((at, s) for at, s in n.without_a_stop() if at >= n.died_at[0] - dt.timedelta(seconds=30))
    rested = at + dt.timedelta(seconds=seconds) if seconds != float("inf") else None
    print("MEASURED without a stop", seconds, "s; from the lease", rested and (rested - n.lease_at[0]).total_seconds())
    record_property("without_a_stop_s", seconds)
    assert rested is not None and rested < n.lookups_back
    assert (rested - n.lease_at[0]).total_seconds() <= n.rig.oms.cfg.h1_timer_s
    _clean_end(n, refused=frozenset({("LEASE_NOT_HELD",)}))


# ---------------------------------------------------------------- the closes, with a position still open
def _held_until(n: FaultedNight, occ: str) -> None:
    """From 10:27 the bid stands above the entry: no exit rule of the day closes the trade before its deadline."""
    n.script.bid_paths[occ] = lambda t: 1.46 if t >= n.at("10:27") else 1.38


@pytest.mark.parametrize("close", ["14:45", "15:10"])
def test_a_position_still_open_at_the_close_is_flattened(tmp_path: Path, record_property: Prop, close: str) -> None:
    """14:45 for a contract that expires today, 15:10 for one that does not."""

    def prepare(n: FaultedNight) -> None:
        _held_until(n, OCC if close == "14:45" else n.contract_expires(dt.date(2026, 12, 4)))

    n = _night(tmp_path, prepare)
    _record(n, record_property)
    if n.state_at(n.at(close) - dt.timedelta(seconds=1)) != (1, 1, 1):
        pytest.fail("no open position with a resting stop just before the close")
    ((reason, _),) = n.exits()
    assert reason == "flatten"
    (sell,) = [x for x in n.seen.placed if x["side"] == "sell" and x["type"] == "limit"]
    late = (dt.datetime.fromisoformat(sell["at"]) - n.at(close)).total_seconds()
    assert 0 <= late <= n.poll_s
    _clean_end(n)


# ---------------------------------------------------------------- the option quote alone is lost
def _quote_lost(tmp: Path, record_property: Prop, moves: bool) -> tuple[FaultedNight, joined.Fault]:
    faults: list[joined.Fault] = []

    def prepare(n: FaultedNight) -> None:
        faults.append(n.option_quotes_lost(n.at("10:27"), QUOTES_LOST_S))
        n.broker_marks(OCC, lambda t: "1.39" if moves and t.second >= 30 else "1.38")

    n = _night(tmp, prepare)
    _record(n, record_property)
    (fault,) = faults
    if fault.fired == 0 or n.state_at(fault.start - dt.timedelta(seconds=1)) != (1, 1, 1):
        pytest.fail("the quote was not lost with a position open and its stop resting")
    if n.cfg["feeds"]["blind_exit_s"] <= QUOTES_LOST_S:
        pytest.fail("the outage is no longer inside the blind limit")
    return n, fault


def test_a_lost_option_quote_for_90s_does_not_sell_a_healthy_trade(tmp_path: Path, record_property: Prop) -> None:
    """The broker's own mark for the position moves a cent every half minute: it is the second price."""
    n, fault = _quote_lost(tmp_path, record_property, moves=True)
    assert n.sells_between(fault.start, fault.end) == []
    assert n.exits() == [("time", "10:31:20")]
    _clean_end(n)


def test_a_lost_option_quote_beside_a_mark_that_stands_still_sells_inside_the_outage(
    tmp_path: Path, record_property: Prop
) -> None:
    """The rule as it is, recorded: a mark's age counts from its last change, not from its last read. One that stood
    still since the fill is older than the blind limit before 90 s of lost quotes are over."""
    n, fault = _quote_lost(tmp_path, record_property, moves=False)
    ((reason, _),) = n.exits()
    assert reason == "blind" and len(n.sells_between(fault.start, fault.end)) == 1
    _clean_end(n)
