"""The loss rules at their edges: the pause after two losses in a row and its length, done after three, and the three
loss stops at the figures the shipped config/risk.yaml holds.

The counts and the minutes are written here as the registered rule has them (config/options_clone.yaml `day`), so a
changed value fails a test. The three loss stops are the owner's figures: every test reads them from the shipped file
and names none. The runner under test is the rig's, put on the shipped limits where a test is about them."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone.limits import EntryRefused, check_entry
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc
from tests.rig import Rig

NOW = "11:00:00"


def _rig(tmp_path: Path, shipped: bool = False) -> Rig:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms(NOW)
    if shipped:
        e.on_shipped_limits(g)
    e.ready(g)
    return g


def _ago(minutes: int, seconds: int = 0) -> dt.datetime:
    return e.hms(NOW) - dt.timedelta(minutes=minutes, seconds=seconds)


# ---- day.loss_pause_after (2) and day.loss_pause_min (30) ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("since_last_loss", "paused"),
    [
        (dt.timedelta(seconds=1), True),
        (dt.timedelta(minutes=29), True),
        (dt.timedelta(minutes=29, seconds=59), True),
        (dt.timedelta(minutes=30), False),  # the pause is over once 30 minutes have passed
        (dt.timedelta(minutes=30, seconds=1), False),
        (dt.timedelta(minutes=31), False),
    ],
)
def test_two_losses_in_a_row_pause_entries_for_30_minutes_from_the_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, since_last_loss: dt.timedelta, paused: bool
) -> None:
    g = _rig(tmp_path)
    e.losses(g, [True, True], e.hms(NOW) - since_last_loss)
    rec = e.look(g, monkeypatch)
    if paused:
        assert e.line_reason(rec) == "loss-pause" and e.entries_sent(g) == []
        assert rec is not None and rec["signals"][0]["why"]["losses"] == 2
    else:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
    assert "losses" not in g.r.off  # a pause, not the end of the day


def test_the_pause_runs_from_the_last_loss_not_the_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = _rig(tmp_path)
    e.closed(g, 1, "QQQ", _ago(45))  # the first loss is more than 30 minutes old
    e.closed(g, 2, "IWM", _ago(10))  # the second is not
    assert e.line_reason(e.look(g, monkeypatch)) == "loss-pause"


@pytest.mark.parametrize("minutes_ago", [1, 29])
def test_one_loss_does_not_pause_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minutes_ago: int) -> None:
    g = _rig(tmp_path)
    e.losses(g, [True], _ago(minutes_ago))
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


@pytest.mark.parametrize(
    ("results", "paused"),
    [
        ([False, True, True], True),  # a win, then two losses: two in a row
        ([True, True, False], False),  # a win after them ends the run
        ([True, False, True], False),  # two losses with a win between: one in a row
        ([True, True, False, True], False),
    ],
)
def test_the_pause_counts_losses_in_a_row_and_a_win_starts_the_count_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[bool], paused: bool
) -> None:
    g = _rig(tmp_path)
    e.losses(g, results, _ago(1))
    rec = e.look(g, monkeypatch)
    assert (e.line_reason(rec) == "loss-pause") is paused
    assert len(e.entries_sent(g)) == (0 if paused else 1)


# ---- day.done_after_losses (3) -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("in_a_row", "done"), [(2, False), (3, True), (4, True)])
def test_three_losses_in_a_row_end_entries_for_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_a_row: int, done: bool
) -> None:
    """Looked at 31 minutes after the last loss, so the 30-minute pause is over and only the day's end can refuse."""
    g = _rig(tmp_path)
    e.losses(g, [True] * in_a_row, _ago(31))
    rec = e.look(g, monkeypatch)
    if done:
        assert e.line_reason(rec) == "entries-off" and e.entries_sent(g) == []
        assert rec is not None and rec["signals"][0]["why"] == {"codes": ["losses"]}
        assert "losses" in g.r.off
    else:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1 and "losses" not in g.r.off


def test_done_after_three_losses_holds_for_the_rest_of_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _rig(tmp_path)
    e.losses(g, [True, True, True], _ago(31))
    assert e.line_reason(e.look(g, monkeypatch)) == "entries-off"
    g.clock.t = e.hms("14:00:00")  # three hours later, a new bar
    e.ready(g)
    assert e.line_reason(e.look(g, monkeypatch)) == "entries-off" and e.entries_sent(g) == []
    with pytest.raises(EntryRefused) as refused:  # and the engine's own guard refuses an entry on the same ground
        check_entry(1, 1.5, g.r.context(), g.r.lim, e.OCC_LATER, "SPY")
    assert refused.value.code == "entries-off"


@pytest.mark.parametrize(
    ("results", "done"),
    [
        ([True, True, False, True], False),  # three losses today, never three in a row
        ([True, False, True, True], False),
        ([False, True, True, True], True),
    ],
)
def test_done_counts_losses_in_a_row_not_the_days_losses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[bool], done: bool
) -> None:
    """The code's reading of `done_after_losses`: a run of losses (`Runner.losing_streak`). The key says no more than
    "losses", so this holds the behaviour as it is; the report lists it as a wording the owner may want settled."""
    g = _rig(tmp_path)
    e.losses(g, results, _ago(31))
    e.look(g, monkeypatch)
    assert ("losses" in g.r.off) is done


def test_a_trade_sold_at_its_own_fill_is_a_loss_after_fees_and_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loss is a result under zero after `costs.fee_per_contract_each_way`: a breakeven exit at the fill price is one."""
    g = _rig(tmp_path)
    for n, root in enumerate(("QQQ", "IWM", "DIA"), 1):
        p = e.closed(g, n, root, _ago(34 - n), fill=2.00, exit_fill=2.00)
        assert (p.pnl(g.r.fee) or 0.0) < 0
    assert g.r.losing_streak()[0] == 3
    assert e.line_reason(e.look(g, monkeypatch)) == "entries-off" and "losses" in g.r.off


def test_a_loss_on_another_day_is_not_in_todays_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = _rig(tmp_path)
    yesterday = d.DAY - dt.timedelta(days=1)
    for n, root in enumerate(("QQQ", "IWM", "DIA"), 1):
        e.closed(g, n, root, e.at("15:00", day=yesterday), date=yesterday)
    assert g.r.losing_streak() == (0, None)
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


# ---- the three loss stops, at the shipped figures (read from config/risk.yaml; never written here) ------------------------
EDGE = [
    pytest.param(0.01, False, id="a-cent-inside"),
    pytest.param(0.0, True, id="at-the-figure"),
    pytest.param(-0.01, True, id="a-cent-past"),
]


def test_the_rig_does_not_run_at_the_shipped_loss_stops_so_these_tests_load_them(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    shipped = e.shipped_limits()
    assert g.r.lim.day_loss_latch > shipped.day_loss_latch > 0
    assert shipped.day_loss_latch < shipped.week_loss_latch < shipped.drawdown_latch
    assert e.on_shipped_limits(g) == shipped and g.r.lim is g.r.book.lim


@pytest.mark.parametrize(("inside_by", "stops"), EDGE)
def test_the_shipped_day_stop_turns_entries_off_at_the_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside_by: float, stops: bool
) -> None:
    g = _rig(tmp_path, shipped=True)
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10"), -g.r.lim.day_loss_latch + inside_by)
    rec = e.poll(g, monkeypatch)
    if stops:
        assert e.line_reason(rec) == "latch" and e.entries_sent(g) == []
        assert g.r.latches.active(g.day) == "day" and g.r.off["latch"] == "day latch"
        assert g.pages.keys() == ["options-clone:latched-day"]
        assert g.r.latches.active(g.day + dt.timedelta(days=1)) is None  # the day stop ends with the session
    else:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
        assert g.r.latches.active(g.day) is None and g.pages.keys() == []


@pytest.mark.parametrize(("inside_by", "stops"), EDGE)
def test_the_shipped_day_stop_closes_the_open_trade_at_the_figure(inside_by: float, stops: bool) -> None:
    """`decide.exit_reason` on the shipped figure: the day's result, the open trade's mark included, at or under it."""
    lim = e.shipped_limits()
    x = decide.ExitInputs(
        now=sc.at("11:00"),
        side="call",
        fill=2.00,
        filled_at=sc.at("10:58"),
        breakeven=False,
        invalidation=95.0,
        next_level=None,
        bid=1.90,
        quote_age_s=1.0,
        bars=[],
        tape=None,
        stalled=False,
        day_pnl=-lim.day_loss_latch + inside_by,
        day_loss_latch=lim.day_loss_latch,
        flatten=sc.at("15:10"),
    )
    assert decide.exit_reason(x, sc.cfg()) == ("day-loss" if stops else None)


@pytest.mark.parametrize(
    ("past_by", "closes"), [pytest.param(-0.01, False, id="a-cent-inside"), pytest.param(0.01, True, id="a-cent-past")]
)
def test_the_runner_sells_the_open_trade_when_its_mark_takes_the_day_past_the_shipped_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, past_by: float, closes: bool
) -> None:
    """Half the figure lost in a closed trade, the other half on the open one's bid, a cent either side. (The open
    trade's share is a float sum, so the exact figure is tested on the pure function above.)"""
    g = _rig(tmp_path, shipped=True)
    half = g.r.lim.day_loss_latch / 2
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10"), -half)
    p = g.open_plan(symbol=e.OCC_LATER, fill=10.0, n=2)
    g.quote(10.0 - (half + past_by - g.r.fee) / 100, symbol=e.OCC_LATER)  # the open trade is down half the figure
    e.poll(g, monkeypatch)
    if closes:
        assert p.exit_reason == "day-loss" and g.gw.kinds() == ["flatten"]
        assert g.r.latches.active(g.day) == "day"
    else:
        assert p.state == "open" and g.gw.sent == [] and g.r.latches.active(g.day) is None


@pytest.mark.parametrize(("inside_by", "stops"), EDGE)
def test_the_shipped_week_stop_turns_entries_off_at_the_figure_until_the_next_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside_by: float, stops: bool
) -> None:
    g = _rig(tmp_path, shipped=True)
    monday = d.DAY - dt.timedelta(days=d.DAY.weekday())
    assert monday < d.DAY
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10", day=monday), -g.r.lim.week_loss_latch + inside_by, date=monday)
    rec = e.poll(g, monkeypatch)
    if stops:
        assert e.line_reason(rec) == "latch" and e.entries_sent(g) == []
        assert g.r.latches.active(g.day) == "week" and g.pages.keys() == ["options-clone:latched-week"]
        assert g.r.latches.active(monday + dt.timedelta(days=4)) == "week"  # the Friday of that week
        assert g.r.latches.active(monday + dt.timedelta(days=7)) is None  # the next Monday
    else:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1 and g.r.latches.active(g.day) is None


def test_a_loss_of_the_week_figure_in_the_week_before_does_not_stop_this_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _rig(tmp_path, shipped=True)
    last_friday = d.DAY - dt.timedelta(days=d.DAY.weekday() + 3)
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10", day=last_friday), -g.r.lim.week_loss_latch, date=last_friday)
    assert e.line_reason(e.poll(g, monkeypatch)) is None and g.r.latches.active(g.day) is None


@pytest.mark.parametrize(("inside_by", "stops"), EDGE)
def test_the_shipped_peak_stop_turns_entries_off_at_the_figure_until_it_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside_by: float, stops: bool
) -> None:
    """The distance from the engine's own high-water mark: a gain, then losses in earlier weeks that give all of it back
    and the figure more."""
    g = _rig(tmp_path, shipped=True)
    earlier = [d.DAY - dt.timedelta(weeks=4), d.DAY - dt.timedelta(weeks=3)]
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10", day=earlier[0]), 10.0, date=earlier[0])
    e.closed_with_pnl(g, 2, "IWM", e.at("10:10", day=earlier[1]), -g.r.lim.drawdown_latch + inside_by, date=earlier[1])
    rec = e.poll(g, monkeypatch)
    if stops:
        assert e.line_reason(rec) == "latch" and e.entries_sent(g) == []
        assert g.pages.keys() == ["options-clone:latched-drawdown"]
        for later in (1, 7, 60):  # no day or week ends it
            assert g.r.latches.active(g.day + dt.timedelta(days=later)) == "drawdown"
    else:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1 and g.r.latches.active(g.day) is None


def test_no_loss_stop_blocks_an_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the peak stop on at the shipped figure, an open trade is still sold at its target."""
    g = _rig(tmp_path, shipped=True)
    before = d.DAY - dt.timedelta(weeks=3)
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10", day=before), -g.r.lim.drawdown_latch, date=before)
    e.poll(g, monkeypatch)
    assert g.r.latches.active(g.day) == "drawdown" and g.gw.sent == []
    p = g.open_plan(symbol=e.OCC_LATER, fill=2.00, n=2)
    g.quote(3.00, symbol=e.OCC_LATER)
    g.clock.advance(10)
    e.poll(g, monkeypatch)
    assert g.r.latches.active(g.day) == "drawdown" and p.exit_reason == "target" and g.gw.kinds() == ["exit"]


def test_the_loss_stops_are_read_from_the_limits_not_from_a_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Halving the day figure in a copy of the shipped limits moves the stop with it."""
    g = _rig(tmp_path, shipped=True)
    half = dataclasses.replace(g.r.lim, day_loss_latch=g.r.lim.day_loss_latch / 2)
    g.r.lim = g.r.book.lim = half
    e.closed_with_pnl(g, 1, "QQQ", e.at("10:10"), -half.day_loss_latch)
    assert e.line_reason(e.poll(g, monkeypatch)) == "latch" and g.r.latches.active(g.day) == "day"
