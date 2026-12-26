"""The setup rules and the gates at their edges: how late a retest may come and how near, the rejection's wick, how near
a level a setup may form, extension, room, the shock bar and its pause, the pause after a halt, and the event windows
(macro releases and the FOMC decision). The numbers are written here as config/options_clone.yaml has them, so a
changed value fails a test. Every bar is made up for the case."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

from quantdesk_options_clone import decide, regime, session, setups
from quantdesk_options_clone.halt import HaltState
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc

NOW = sc.at("11:00", 5)
PDH = setups.Mark("PDH", 100.0)
PWH = setups.Mark("PWH", 102.0, True)
ATR = 1.0


def _bar(i: int, close: float, low: float | None = None, high: float | None = None) -> regime.Bar:
    """The i-th 2-minute bar from 10:00, closing at `close`."""
    end = sc.at("10:00") + dt.timedelta(minutes=2 * i)
    lo = close - 0.1 if low is None else low
    hi = close + 0.1 if high is None else high
    return regime.Bar(end - dt.timedelta(minutes=2), end, close, hi, lo, close, 1000.0, 100000.0)


def _tape(close: float) -> regime.Tape:
    return dataclasses.replace(sc.tape(), close=close, atr=ATR)


# ---- setups.retest.max_bars_to_retest (6) and retest_within_atr (1.0) -----------------------------------------------------
def _break_and_retest(touch_after: int, touch_low: float = 100.9, drift: int = 0) -> list[regime.Bar]:
    """A break above 100.0 on bar A, bars that stay more than one ATR above it, then a bar `touch_after` bars after A
    whose low is `touch_low`, `drift` bars that close under that bar's close, and a last bar that closes above it."""
    bars = [_bar(0, 99.8), _bar(1, 101.5)]
    bars += [_bar(len(bars) + k, 101.6, low=101.4) for k in range(touch_after - 1)]
    bars.append(_bar(len(bars), 101.3, low=touch_low))
    bars += [_bar(len(bars) + k, 101.25, low=101.2) for k in range(drift)]
    bars.append(_bar(len(bars), 101.5, low=101.4))
    return bars


def _retest(bars: list[regime.Bar]) -> list[setups.Signal]:
    return setups.retest(bars, [PDH], ATR, sc.cfg()["setups"]["retest"])


@pytest.mark.parametrize(
    ("touch_after", "signal"),
    [(1, True), (4, True), (5, True), (6, True), (7, False), (8, False), (9, False)],
)
def test_the_retest_must_come_within_6_bars_of_the_break(touch_after: int, signal: bool) -> None:
    sigs = _retest(_break_and_retest(touch_after))
    if signal:
        (s,) = sigs
        assert (s.setup, s.side, s.level, s.entry) == ("retest", "call", PDH, 101.5)
        assert s.invalidation == 99.0  # one ATR back through the level
    else:
        assert sigs == []


@pytest.mark.parametrize(
    ("touch_low", "signal"),
    [(100.5, True), (100.9, True), (101.0, True), (101.1, False), (101.4, False), (101.5, False)],
)
def test_the_retest_must_come_within_1_atr_of_the_level(touch_low: float, signal: bool) -> None:
    """The level is 100.0 and the ATR 1.0: a low of 101.0 is one ATR away and counts, 101.1 does not."""
    assert bool(_retest(_break_and_retest(2, touch_low))) is signal


def test_the_put_side_is_held_to_the_same_two_numbers() -> None:
    def mirror(bars: list[regime.Bar]) -> list[regime.Bar]:
        return [dataclasses.replace(b, o=200 - b.o, h=200 - b.l, l=200 - b.h, c=200 - b.c) for b in bars]

    for touch_after, touch_low, signal in ((6, 100.9, True), (7, 100.9, False), (2, 101.0, True), (2, 101.1, False)):
        sigs = _retest(mirror(_break_and_retest(touch_after, touch_low)))
        assert [s.side for s in sigs] == (["put"] if signal else [])


@pytest.mark.parametrize(("drift", "signal"), [(0, True), (3, True)])
def test_a_retest_touched_in_time_completes_on_the_first_higher_close(drift: int, signal: bool) -> None:
    """Touched 3 bars after the break and completed 1 or 4 bars after the touch."""
    assert bool(_retest(_break_and_retest(3, drift=drift))) is signal


@pytest.mark.xfail(
    strict=True,
    reason="src/quantdesk_options_clone/setups.py:64 drops a break more than max_bars_to_retest + 1 bars old "
    "(`last - ia > n_max + 1`), so a retest touched in time but completed 8 bars after the break gives no signal; the "
    "rule in the docstring (setups.py:44-49) limits only how late the touch may come, not the completing bar",
)
def test_a_retest_touched_in_time_is_a_signal_however_late_the_completing_bar() -> None:
    bars = _break_and_retest(3, drift=4)  # touched 3 bars after the break, completed 8 bars after it
    assert len(bars) - 1 - 1 == 8
    assert len(_retest(bars)) == 1


def test_a_break_and_retest_reaches_the_decision_through_the_signal_finder() -> None:
    """The whole path: bars, tape and marks into `decide.find_signals` on the shipped rules."""
    bars = [_bar(0, 99.8), _bar(1, 100.6), _bar(2, 100.5, low=100.3), _bar(3, 100.8)]
    near, sigs = decide.find_signals(bars, _tape(100.8), [PDH, PWH], sc.cfg())
    assert near == [PDH] and [(s.setup, s.side, s.level.name, s.bar_end) for s in sigs] == [
        ("retest", "call", "PDH", "10:06")
    ]


# ---- setups.rejection.wick_share_min (0.5) -------------------------------------------------------------------------------
def _rejected_at_102(a_low: float, last_close: float = 101.8) -> list[regime.Bar]:
    """A bar that trades to 103.0 through the 102.0 level and closes above it, then a bar that closes back under.
    The share of the first bar's range above the level is 1.0 / (103.0 - `a_low`)."""
    return [_bar(0, 101.5), _bar(1, 102.2, low=a_low, high=103.0), _bar(2, last_close)]


@pytest.mark.parametrize(
    ("a_low", "signal"),
    [
        (100.0, False),  # a third of the range above the level
        (100.9, False),  # 0.476
        (101.0, True),  # 0.5 exactly
        (101.1, True),  # 0.526
        (101.6, True),  # 0.714
    ],
)
def test_a_rejection_needs_half_the_bars_range_beyond_the_level(a_low: float, signal: bool) -> None:
    bars = _rejected_at_102(a_low)
    near, sigs = decide.find_signals(bars, _tape(101.8), [PDH, PWH], sc.cfg())
    assert near == [PWH]
    if signal:
        (s,) = sigs
        assert (s.setup, s.side, s.level, s.entry, s.invalidation) == ("rejection", "put", PWH, 101.8, 103.0)
    else:
        assert sigs == []


@pytest.mark.parametrize(
    ("a_high", "signal"),
    [(100.0, False), (99.1, False), (99.0, True), (98.9, True), (98.4, True)],
)
def test_a_call_at_support_is_the_mirror(a_high: float, signal: bool) -> None:
    """Support at 98.0 (a strong level): the bar trades down to 97.0 and closes under the level, so the wick decides.
    The share of its range under the level is 1.0 / (`a_high` - 97.0): 0.333, 0.476, 0.5, 0.526, 0.714."""
    pwl = setups.Mark("PWL", 98.0, True)
    bars = [_bar(0, 98.5), _bar(1, 97.8, low=97.0, high=a_high), _bar(2, 98.2)]
    sigs = decide.find_signals(bars, _tape(98.2), [pwl], sc.cfg())[1]
    assert [(s.setup, s.side, s.invalidation) for s in sigs] == ([("rejection", "call", 97.0)] if signal else [])


def test_a_bar_that_closes_back_on_its_own_side_of_the_level_is_a_rejection_whatever_its_wick() -> None:
    bars = [_bar(0, 101.5), _bar(1, 101.9, low=100.0, high=102.1), _bar(2, 101.8)]  # 0.048 of the range above 102.0
    assert len(decide.find_signals(bars, _tape(101.8), [PWH], sc.cfg())[1]) == 1


def test_a_rejection_is_taken_only_at_a_strong_level() -> None:
    bars = _rejected_at_102(101.6)
    weak = setups.Mark("PDH", 102.0)
    assert decide.find_signals(bars, _tape(101.8), [weak], sc.cfg())[1] == []
    assert len(decide.find_signals(bars, _tape(101.8), [PWH], sc.cfg())[1]) == 1


@pytest.mark.xfail(
    strict=True,
    reason="config/options_clone.yaml:66 sets setups.rejection.confirm_bars, and no line of "
    "src/quantdesk_options_clone reads it (setups.py:84-106 always confirms on the one bar after the wick)",
)
def test_the_rejections_confirm_bars_setting_is_read() -> None:
    """With two confirming bars asked for, the first close back under the level is not yet the signal."""
    cfg = sc.cfg()["setups"]["rejection"]
    assert cfg["confirm_bars"] == 1
    bars = _rejected_at_102(101.6)
    assert len(setups.rejection(bars, [PWH], cfg)) == 1
    assert setups.rejection(bars, [PWH], {**cfg, "confirm_bars": 2}) == []


# ---- levels.tolerance_atr (1.0) ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("last_close", "near"),
    [(101.5, True), (101.1, True), (101.0, True), (100.9, False), (100.6, False), (100.4, False)],
)
def test_a_setup_forms_only_within_1_atr_of_a_level(last_close: float, near: bool) -> None:
    """A rejection at 102.0 whose last bar closes 0.9, 1.0 or 1.1 ATRs under the level."""
    bars = _rejected_at_102(101.6, last_close)
    found, sigs = decide.find_signals(bars, _tape(last_close), [PWH], sc.cfg())
    assert (found == [PWH]) is near and (len(sigs) == 1) is near


# ---- gates.max_extension_atr (1.5) ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("ema_fast", "passes"),
    [(99.1, True), (98.6, True), (98.5, True), (98.4, False), (98.1, False), (97.9, False)],
)
def test_an_entry_more_than_1_5_atrs_from_the_fast_average_is_refused(
    monkeypatch: pytest.MonkeyPatch, ema_fast: float, passes: bool
) -> None:
    """The entry is 100.0 and the ATR 1.0."""
    x = e.inputs(NOW)
    x = dataclasses.replace(x, tape=dataclasses.replace(sc.tape(), ema_fast=ema_fast))
    dec = e.decided(monkeypatch, x)
    assert e.reason(dec) == (None if passes else "extension")
    assert dec.rec["signals"][0]["gates"]["extension"] == {"ok": passes, "value": round(100.0 - ema_fast, 3)}


def test_extension_is_measured_on_both_sides_of_the_average(monkeypatch: pytest.MonkeyPatch) -> None:
    for ema_fast, passes in ((101.5, True), (101.6, False)):
        x = e.inputs(NOW)
        x = dataclasses.replace(x, tape=dataclasses.replace(sc.tape(), ema_fast=ema_fast))
        assert (e.reason(e.decided(monkeypatch, x)) is None) is passes


# ---- gates.min_room_multiple (2.0) ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("next_level", "passes"),
    [(101.4, False), (101.9, False), (102.0, True), (102.1, True), (102.4, True), (102.6, True)],
)
def test_the_next_level_must_be_2_risks_away_and_exactly_2_is_enough(
    monkeypatch: pytest.MonkeyPatch, next_level: float, passes: bool
) -> None:
    """The entry is 100.0 and the invalidation 99.0: a risk of 1.0."""
    x = dataclasses.replace(e.inputs(NOW), marks=[setups.Mark("PDH", 99.5), setups.Mark("PWH", next_level, True)])
    dec = e.decided(monkeypatch, x, e.signal(e.bar_end(NOW), invalidation=99.0))
    assert e.reason(dec) == (None if passes else "room")
    assert dec.rec["signals"][0]["gates"]["room"]["value"]["multiple"] == round(next_level - 100.0, 3)


# ---- gates.shock_bar_atr (3.0) and gates.shock_pause_min (10) -------------------------------------------------------------
def _quiet_bars_then(last_range: float, n: int = 16) -> list[regime.Bar]:
    """Bars ending 11:00 whose range is 1.0 each (an ATR of 1.0), the last with `last_range`."""
    start = sc.at("11:00") - dt.timedelta(minutes=2 * (n - 1))
    ends = [start + dt.timedelta(minutes=2 * i) for i in range(n)]
    return [sc.bar(t.strftime("%H:%M"), 100.0, last_range if t == ends[-1] else 1.0) for t in ends]


def _read(bars: list[regime.Bar]) -> regime.Tape:
    cfg = sc.cfg()
    b = cfg["bars"]
    tape = regime.read(
        bars, int(b["atr_period"]), int(b["ema_fast"]), int(b["ema_slow"]), float(cfg["gates"]["shock_bar_atr"])
    )
    assert tape is not None
    return tape


@pytest.mark.parametrize(
    ("last_range", "shock"),
    [(1.9, False), (2.1, False), (2.9, False), (3.0, False), (3.1, True), (3.9, True), (4.1, True)],
)
def test_a_bar_more_than_3_atrs_wide_is_a_shock_and_takes_no_entry(
    monkeypatch: pytest.MonkeyPatch, last_range: float, shock: bool
) -> None:
    bars = _quiet_bars_then(last_range)
    assert regime.atr(bars[:-1], 14) == 1.0
    tape = _read(bars)
    assert (tape.word == "shock") is shock
    x = dataclasses.replace(e.inputs(NOW), two=bars, tape=dataclasses.replace(sc.tape(), word=tape.word))
    dec = e.decided(monkeypatch, x, e.signal("11:00"))
    assert e.reason(dec) == ("shock" if shock else None)
    assert decide.shock_until(bars, sc.cfg(), NOW, 10.0) == (sc.at("11:10") if shock else None)


@pytest.mark.parametrize(
    ("when", "paused"),
    [("11:05:00", True), ("11:09:59", True), ("11:10:00", False), ("11:10:01", False), ("11:20:00", False)],
)
def test_after_a_shock_bar_the_name_takes_no_entry_for_10_minutes(
    monkeypatch: pytest.MonkeyPatch, when: str, paused: bool
) -> None:
    """The shock bar ended at 11:00; the bars after it are quiet."""
    cfg = sc.cfg()
    shock_bars = _quiet_bars_then(3.1)
    now = e.hms(when)
    assert decide.shock_until(shock_bars, cfg, now, float(cfg["gates"]["shock_pause_min"])) == (
        sc.at("11:10") if paused else None
    )
    later = [*shock_bars, sc.bar(e.bar_end(now), 100.0, 1.0)]
    x = dataclasses.replace(e.inputs(now), two=later)
    dec = e.decided(monkeypatch, x)
    assert e.reason(dec) == ("shock" if paused else None)
    if paused:
        assert dec.rec["signals"][0]["gates"]["shock"]["value"] == {"word": "trend-up", "paused_until": "11:10"}


# ---- gates.halt_pause_min (10) -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("since_resumed", "blocked"),
    [
        (dt.timedelta(minutes=9, seconds=59), True),
        (dt.timedelta(minutes=10), False),
        (dt.timedelta(minutes=10, seconds=1), False),
    ],
)
def test_a_name_takes_no_entry_for_10_minutes_after_a_halt_ends(
    monkeypatch: pytest.MonkeyPatch, since_resumed: dt.timedelta, blocked: bool
) -> None:
    halt = HaltState(False, NOW - dt.timedelta(minutes=30), NOW - since_resumed)
    dec = e.decided(monkeypatch, e.inputs(NOW, halt=halt))
    assert ("halt" in dec.outcomes[0].gates.failed) is blocked
    assert (e.reason(dec) is None) is not blocked


# ---- gates.macro_before_min (15) and gates.macro_after_min (30) -----------------------------------------------------------
def _row(kind: str, time_et: str, policy: str) -> dict[str, Any]:
    return {"date": d.DAY.isoformat(), "time_et": time_et, "type": kind, "policy": policy}


def _event(monkeypatch: pytest.MonkeyPatch, when: str, row: dict[str, Any]) -> str | None:
    """The event that closes entries in SPY at `when`, as the decision records it."""
    dec = e.decided(monkeypatch, e.inputs(e.hms(when), macro=[row]))
    got = dec.outcomes[0].gates.checks.get("event")
    assert (e.reason(dec) is None) is (got is None)
    return None if got is None else str(got[1])


@pytest.mark.parametrize(
    ("when", "blocked"),
    [
        ("10:30:00", False),
        ("10:44:59", False),
        ("10:45:00", True),  # 15 minutes before
        ("10:55:00", True),
        ("11:00:00", True),
        ("11:15:00", True),
        ("11:15:01", True),
        ("11:30:00", True),  # 30 minutes after
        ("11:30:01", False),
        ("11:45:00", False),
        ("11:45:01", False),
    ],
)
def test_a_release_at_11_00_closes_entries_from_10_45_00_to_11_30_00(
    monkeypatch: pytest.MonkeyPatch, when: str, blocked: bool
) -> None:
    got = _event(monkeypatch, when, _row("cpi", "11:00", "blackout_window"))
    assert got == ("macro-blackout:cpi" if blocked else None)


def test_a_release_marked_reduce_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _event(monkeypatch, "11:00:00", _row("cpi", "11:00", "reduce")) is None


# ---- gates.fomc_blackout (13:45 to 14:45) and gates.fomc_single_names_until (13:30) ---------------------------------------
@pytest.mark.parametrize(
    ("when", "blocked"),
    [
        ("13:44:59", False),
        ("13:45:00", True),
        ("13:55:00", True),
        ("14:00:00", True),
        ("14:35:00", True),
        ("14:35:01", True),
        ("14:45:00", True),
        ("14:45:01", False),
        ("15:00:00", False),
    ],
)
def test_an_fomc_decision_closes_entries_from_13_45_00_to_14_45_00(
    monkeypatch: pytest.MonkeyPatch, when: str, blocked: bool
) -> None:
    """The FOMC window on its own: the row's policy is `reduce`, so the release window around 14:00 is not in play (in
    the shipped calendar a decision is a 14:00 `blackout_window`, whose own window starts at the same 13:45)."""
    got = _event(monkeypatch, when, _row("fomc_decision", "14:00", "reduce"))
    assert got == ("fomc-blackout" if blocked else None)


@pytest.mark.parametrize(
    ("when", "event"),
    [
        ("13:44:59", None),
        ("13:45:00", "macro-blackout:fomc_decision"),
        ("14:30:00", "macro-blackout:fomc_decision"),
        ("14:30:01", "fomc-blackout"),  # the release window is over; the FOMC window runs on
        ("14:45:00", "fomc-blackout"),
        ("14:45:01", None),
    ],
)
def test_an_fomc_day_as_the_shipped_calendar_writes_it(
    monkeypatch: pytest.MonkeyPatch, when: str, event: str | None
) -> None:
    assert _event(monkeypatch, when, _row("fomc_decision", "14:00", "blackout_window")) == event


def _single_name(when: str, root: str = "AAPL") -> str | None:
    cfg = sc.cfg()
    row = _row("fomc_decision", "14:00", "reduce")
    return session.event_block(e.hms(when), root, [row], [], cfg["gates"], cfg["contract"]["index_names"])


@pytest.mark.parametrize(
    ("when", "blocked"),
    [("13:00:00", False), ("13:29:00", False), ("13:29:59", False), ("13:30:01", True), ("13:40:00", True)],
)
def test_on_an_fomc_day_a_single_name_takes_no_entry_after_13_30(when: str, blocked: bool) -> None:
    assert _single_name(when) == ("fomc-single-name" if blocked else None)
    assert _single_name(when, "SPY") is None and _single_name(when, "QQQ") is None  # the index names trade on


def test_a_single_name_stays_closed_after_the_fomc_window_and_an_index_name_reopens() -> None:
    assert _single_name("14:45:01") == "fomc-single-name" and _single_name("15:30:00") == "fomc-single-name"
    assert _single_name("14:45:01", "SPY") is None


@pytest.mark.xfail(
    strict=True,
    reason="src/quantdesk_options_clone/session.py:191 closes a single name from 13:30:00 itself (`now >=`); the rule "
    "as written (session.py:159-160, and the key `fomc_single_names_until`) is single names until 13:30, closed after",
)
def test_on_an_fomc_day_a_single_name_may_still_be_entered_at_13_30_00_itself() -> None:
    assert _single_name("13:30:00") is None
