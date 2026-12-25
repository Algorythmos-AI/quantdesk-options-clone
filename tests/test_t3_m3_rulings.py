"""T3 and M3 after the two reviews of the first fix: what a price is worth when a poll is slow or the quote is lost.

A quote is a fresh bid only up to `feeds.quote_max_age_s`; otherwise the price is the lower of the stale bid and the
broker's mark, aged by the newer; the trade is sold blind once that age passes `feeds.blind_exit_s`. None of that moves
here. What these tests hold:

1. A quote stamped ahead of the poll's clock is as old as it was when its own read was asked, never newer.

The tests named `guard_` pass without the change they stand beside; those named `pin_` hold a limit left as it is.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.runner import Name
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import HEALTHY, _entry_poll, _healthy, _poll, _slow_account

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
