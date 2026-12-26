"""Bars and calendar answers that cannot be read are an unreadable poll, never an exception out of it; and whatever those
reads do, the forced close goes out in the first poll that is due. Tests named `guard_` pass without the change."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import marketdata as md
from quantdesk_options_clone import regime, session
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_clients import client
from tests.test_garbage_answers import _served
from tests.test_t3_m3_blind_exit import HEALTHY, _healthy, _poll

DUE = sc.at("15:10")
VOUCHED = {"ok": True, "codes": [], "symbols": {"SPY": {"ok": True, "codes": []}}}
YEAR_1 = "0001-01-01T00:00:00Z"
BARS: dict[str, Any] = {
    "null": {"SPY": None},
    "true": {"SPY": True},
    "a-number": {"SPY": 1},
    "text": {"SPY": "x"},
    "an-object": {"SPY": {}},
    "a-list-of-null": [None],
    "a-list-of-numbers": [1, 2],
}
TIMES = [YEAR_1, "9999-12-31T23:59:59-23:59"]


def _bars(bars: Any) -> md.HttpMarketData:
    return _served(json.dumps({"bars": bars, "quality": VOUCHED}).encode())


def _calendar(broker_time: str) -> md.HttpMarketData:
    days = [{"date": d.DAY.isoformat(), "open": "09:30", "close": "16:00"}]
    body = {"days": days, "start": d.DAY.isoformat(), "end": d.DAY.isoformat(), "broker_time": broker_time}
    return _served(json.dumps(body).encode())


def _row(t: str) -> dict[str, Any]:
    return {"t": t, "o": 100.0, "h": 100.1, "l": 99.9, "c": 100.0, "v": 1000}


# ---- the reads --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", list(BARS))
def test_bars_that_are_no_bars_are_a_data_error(bad: str) -> None:
    with pytest.raises(md.DataError):
        _bars(BARS[bad]).minutes_checked(["SPY"], sc.at("09:30"), DUE)


@pytest.mark.parametrize("pages", [[None, []], [[], None], ["list", []], [[], "list"]])
def test_bars_that_change_their_shape_between_two_pages_are_a_data_error(pages: list[Any]) -> None:
    bodies: list[dict[str, Any]] = [{"bars": [1] if p == "list" else {"SPY": p}, "quality": VOUCHED} for p in pages]
    bodies[0]["next_page_token"] = "2"

    def answer(r: httpx.Request) -> httpx.Response:
        body = bodies[1 if "page_token" in r.url.params else 0]
        return httpx.Response(200, json=body, headers={md.FEED_HEADER: sorted(md.ALLOWED_FEEDS)[0]})

    data = md.HttpMarketData("http://md", client=client(answer), sleep=lambda s: None)
    with pytest.raises(md.DataError):
        data.minutes_checked(["SPY"], sc.at("09:30"), DUE)


@pytest.mark.parametrize("bars", [None, {}, [], {"SPY": []}])
def test_guard_an_answer_without_bars_is_read_as_before(bars: Any) -> None:
    rows, quality = _bars(bars).minutes_checked(["SPY"], sc.at("09:30"), DUE)
    assert rows.get("SPY", []) == [] and quality.ok == {"SPY": True}


@pytest.mark.parametrize("at", TIMES)
def test_a_bar_of_a_time_no_calendar_holds_is_left_out(at: str) -> None:
    good = _row(sc.at("09:31").isoformat())
    assert regime.minute_bars([_row(at), good], d.DAY) == regime.minute_bars([good], d.DAY)
    early = _row(sc.at("08:00").isoformat())
    assert session.premarket_range([_row(at), early], d.DAY) == session.premarket_range([early], d.DAY) == (100.1, 99.9)


@pytest.mark.parametrize("at", TIMES)
def test_a_broker_time_no_calendar_holds_is_a_data_error(at: str) -> None:
    with pytest.raises(md.DataError):
        _calendar(at).calendar()


def test_guard_a_broker_time_that_can_be_read_is_read_as_before() -> None:
    assert _calendar(DUE.isoformat()).calendar()[1] == DUE


# ---- the poll ---------------------------------------------------------------------------------------------------------
def _tape(bars: Any) -> Callable[[Rig], None]:
    return lambda g: setattr(g.data, "minutes_checked", _bars(bars).minutes_checked)


def _premarket(bars: Any) -> Callable[[Rig], None]:
    """The day's one read of 04:00 to 09:30, still to be made: the engine has been restarted."""

    def bad(g: Rig) -> None:
        g.r.pm_final, real, served = False, g.data.minutes_checked, _bars(bars)

        def read(symbols: Any, start: dt.datetime, end: dt.datetime) -> Any:
            return (served.minutes_checked if start < sc.at("09:30") else real)(symbols, start, end)

        g.data.minutes_checked = read  # type: ignore[method-assign]

    return bad


def _clock(at: str) -> Callable[[Rig], None]:
    return lambda g: setattr(g.data, "calendar", _calendar(at).calendar)


BAD: dict[str, Callable[[Rig], None]] = {
    **{f"bars-{k}": _tape(v) for k, v in BARS.items()},
    "bars-of-year-1": _tape({"SPY": [_row(YEAR_1)]}),
    **{f"premarket-{k}": _premarket(v) for k, v in BARS.items()},
    "premarket-of-year-1": _premarket({"SPY": [_row(YEAR_1)]}),
    "calendar-of-year-1": _clock(TIMES[0]),
    "calendar-of-year-9999": _clock(TIMES[1]),
}


@pytest.mark.parametrize("bad", list(BAD))
def test_the_forced_close_goes_out_in_the_first_poll_that_is_due(tmp_path: Path, bad: str) -> None:
    g, p = _healthy(tmp_path)
    g.clock.t = DUE - dt.timedelta(seconds=10)
    BAD[bad](g)
    _poll(g)
    assert g.gw.kinds() == ["flatten"] and p.exit_reason == "flatten"


@pytest.mark.parametrize("bad", list(BARS))
def test_before_it_is_due_they_are_the_unreadable_poll_the_rules_know(tmp_path: Path, bad: str) -> None:
    """As a bars read that fails: the open trade is closed for its stalled stock feed."""
    g, p = _healthy(tmp_path)
    _tape(BARS[bad])(g)
    g.quote(HEALTHY)
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "stock-feed-stalled"


def test_bars_of_one_symbol_that_cannot_be_read_close_a_trade_in_another_name(tmp_path: Path) -> None:
    """The bars rule for a failed read, kept. The page is the trade's ordinary exit page; the journal has the reason."""
    g, p = _healthy(tmp_path)
    p.root = "QQQ"
    good = [_row((sc.at("09:30") + dt.timedelta(minutes=n)).isoformat()) for n in range(90)]
    vouched = {"ok": True, "codes": [], "symbols": {s: {"ok": True, "codes": []} for s in ("QQQ", "SPY")}}
    for spy, sent in ((good, []), (None, ["exit"])):
        answer = json.dumps({"bars": {"QQQ": good, "SPY": spy}, "quality": vouched}).encode()
        g.data.minutes_checked = _served(answer).minutes_checked  # type: ignore[method-assign]
        g.quote(HEALTHY)
        _poll(g)
        assert g.gw.kinds() == sent
    assert p.exit_reason == "stock-feed-stalled" and g.pages.keys() == []
    last = p.exit_ids[-1]
    g.gw.statuses[last] = it.IntentStatus(last, "filled", 1, 1.6, g.clock.t.isoformat())
    _poll(g)
    ((key, title, _, prio),) = g.pages.texts
    assert key.startswith("options-clone-exit-") and (title, prio) == ("Options clone exited", 3)


@pytest.mark.parametrize("at", TIMES)
def test_a_calendar_that_cannot_be_read_keeps_entries_off_and_the_trade_on(tmp_path: Path, at: str) -> None:
    g, p = _healthy(tmp_path)
    _clock(at)(g)
    g.clock.advance(30)
    g.quote(HEALTHY)
    _poll(g, 1)
    assert g.gw.sent == [] and p.state == "open" and "clock-skew" in g.r.transient_off


def _raise(*_a: Any) -> Any:
    raise ZeroDivisionError("a fault no one expected")


@pytest.mark.parametrize("read", ["calendar", "halt", "minutes_checked", "premarket"])
def test_a_fault_no_one_expected_in_a_read_does_not_hold_back_the_forced_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The poll still fails after it, so the session job journals it, counts it and pages at the third, as before."""
    g, p = _healthy(tmp_path)
    g.clock.t = DUE - dt.timedelta(seconds=10)
    real = g.data.minutes_checked
    if read == "premarket":
        g.r.pm_final = False
        monkeypatch.setattr(
            g.data, "minutes_checked", lambda s, a, b: (_raise if a < sc.at("09:30") else real)(s, a, b)
        )
    else:
        monkeypatch.setattr(g.data, read, _raise)
    with pytest.raises(ZeroDivisionError):
        _poll(g)
    assert g.gw.kinds() == ["flatten"] and p.exit_reason == "flatten"


def test_a_poll_whose_read_failed_so_looks_for_no_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g, _ = _healthy(tmp_path)
    looked: list[Any] = []
    monkeypatch.setattr(g.r, "look_for_entries", lambda *a: looked.append(a))
    g.quote(HEALTHY)
    _poll(g)
    assert len(looked) == 1
    g.clock.advance(30)
    monkeypatch.setattr(g.data, "calendar", _raise)
    g.quote(HEALTHY)
    with pytest.raises(ZeroDivisionError):
        _poll(g, 1)
    assert len(looked) == 1
    g.quote(HEALTHY)
    _poll(g)  # the calendar is not due again yet: the clocks are still not compared
    assert "clock-skew" in g.r.transient_off
