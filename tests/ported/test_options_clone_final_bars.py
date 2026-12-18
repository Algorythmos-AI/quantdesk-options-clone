# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_final_bars.py; changes: the scripted world of tests/ported/world.py, decisions read from the state folder, record ids removed
"""The options clone judges only finished 2-minute bars: a bucket whose second minute market-data has not delivered yet
waits for it, up to `runner.LAST_MINUTE_GRACE`, and a bar whose close changes after it was judged is journaled as
`bar_revised`. Same scripted market and paper gateway as the session tests."""

from __future__ import annotations

import datetime as dt

from quantdesk_options_clone import regime, runner
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.runner import Name
from tests.ported.world import OPEN, World, at, events, run_until


def minute(t: dt.datetime, c: float) -> regime.Bar:
    return regime.Bar(t, t + dt.timedelta(minutes=1), c, c + 0.1, c - 0.1, c, 100.0, 100.0 * c)


def decision_bars(w: World) -> list[str]:
    return [x["bar"] for x in w.decisions()]


def delayed(w: World, lag_s: float = 0.0, never: tuple[str, ...] = ()) -> None:
    """The 1-minute bars reach the clone `lag_s` after each minute ends; the minutes in `never` never come."""
    full = w.m.minutes

    def minutes(symbols, start, end):
        out = full(symbols, start, end)
        keep = {}
        for s, rows in out.items():
            kept = []
            for r in rows:
                t = dt.datetime.fromisoformat(r["t"].replace("Z", "+00:00")).astimezone(NEW_YORK)
                if t.strftime("%H:%M") in never or t + dt.timedelta(minutes=1, seconds=lag_s) > end:
                    continue
                kept.append(r)
            keep[s] = kept
        return keep

    w.m.minutes = minutes


# ---------------------------------------------------------------- the pure rule
def test_without_grace_a_bucket_with_only_its_first_minute_counts_at_its_end():
    ms = [minute(OPEN, 10.0)]
    (b,) = regime.resample(ms, 2, OPEN + dt.timedelta(minutes=2))
    assert b.c == 10.0


def test_with_grace_a_bucket_waits_for_its_second_minute():
    grace = dt.timedelta(seconds=15)
    end = OPEN + dt.timedelta(minutes=2)
    ms = [minute(OPEN, 10.0)]
    assert regime.resample(ms, 2, end, grace) == []
    assert regime.resample(ms, 2, end + dt.timedelta(seconds=14), grace) == []
    ms.append(minute(OPEN + dt.timedelta(minutes=1), 10.5))
    (b,) = regime.resample(ms, 2, end, grace)  # both minutes in: judged at once, no wait
    assert b.c == 10.5 and b.o == 10.0


def test_with_grace_a_minute_that_never_comes_still_ends_its_bucket():
    grace = dt.timedelta(seconds=15)
    end = OPEN + dt.timedelta(minutes=2)
    ms = [minute(OPEN, 10.0)]
    (b,) = regime.resample(ms, 2, end + grace, grace)
    assert b.c == 10.0


def test_with_grace_a_bucket_with_only_its_second_minute_is_finished():
    grace = dt.timedelta(seconds=15)
    ms = [minute(OPEN + dt.timedelta(minutes=1), 10.5)]
    (b,) = regime.resample(ms, 2, OPEN + dt.timedelta(minutes=2), grace)
    assert b.c == 10.5


# ---------------------------------------------------------------- the runner
def test_the_signal_bar_is_judged_once_its_late_second_minute_arrives(world):
    delayed(world, lag_s=5)
    r = world.make()
    world.m.now = at("09:25")
    assert r.arm()
    run_until(r, world.m, world.b, at("10:26"))
    assert "10:26" not in decision_bars(world)  # 10:25's minute is not in yet: the bar waits
    assert not r.today()
    run_until(r, world.m, world.b, at("10:26", 10))
    assert decision_bars(world).count("10:26") == 1
    (p,) = r.today()
    # the entry intent went at 10:26:10; its fill is read by its id at the next poll (intent_book.sync_entry)
    assert p.signal_bar == "10:26" and p.setup == "retest" and p.state == "entering"
    run_until(r, world.m, world.b, at("10:26", 20))
    assert p.state == "open"
    assert not events(world.rows, "bar_revised")


def test_on_time_minutes_are_judged_at_the_first_poll_after_the_bar(world):
    r = world.make()
    world.m.now = at("09:25")
    assert r.arm()
    run_until(r, world.m, world.b, at("10:26"))
    assert decision_bars(world).count("10:26") == 1  # no added wait when the feed is on time
    (p,) = r.today()
    assert p.signal_bar == "10:26"


def test_a_minute_the_feed_never_sends_ends_its_bar_after_the_grace(world):
    delayed(world, never=("10:25",))
    r = world.make()
    world.m.now = at("09:25")
    assert r.arm()
    run_until(r, world.m, world.b, at("10:26", 10))
    assert "10:26" not in decision_bars(world)
    run_until(r, world.m, world.b, at("10:26") + runner.LAST_MINUTE_GRACE + dt.timedelta(seconds=10))
    assert decision_bars(world).count("10:26") == 1


def test_a_bar_whose_close_changes_after_it_was_judged_is_journaled_once(world):
    r = world.make()
    nm = Name("SPY", [], {})
    first = [regime.Bar(OPEN, OPEN + dt.timedelta(minutes=2), 10.0, 10.2, 9.9, 10.1, 200.0, 2020.0)]
    nm.last_bar, nm.last_close = "09:32", 10.1
    r.note_revised(nm, first)
    assert not events(world.rows, "bar_revised")
    changed = [regime.Bar(OPEN, OPEN + dt.timedelta(minutes=2), 10.0, 10.3, 9.9, 10.25, 300.0, 3060.0)]
    r.note_revised(nm, changed)
    r.note_revised(nm, changed)
    (row,) = events(world.rows, "bar_revised")
    assert (row["root"], row["bar"], row["judged"], row["now"]) == ("SPY", "09:32", 10.1, 10.25)
