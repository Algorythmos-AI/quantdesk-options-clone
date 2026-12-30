"""`names.expiry: after_last_day`: a name gets the first listed contract date whose last trading day is after today, no
contract is bought on its last trading day, and a day on which nothing could be bought says so once."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from quantdesk_core import ledger
from quantdesk_core.clock import Calendar, CalendarError, Session
from quantdesk_core.sanitise import is_page_safe, scrub

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import pipeline_check as pc
from quantdesk_options_clone.config import ConfigFileError, validate
from quantdesk_options_clone.plan import OptionPlan
from quantdesk_options_clone.runner import Name, Runner
from quantdesk_options_clone.setups import Mark
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc
from tests.ported import world as w
from tests.rig import Rig
from tests.test_names_nearest import (
    EVERY,
    FOCUS,
    FRIDAY,
    TITLE,
    TODAY,
    TOMORROW,
    Listing,
    desk,
    occ,
    poll_at,
    refusing,
    try_to_buy,
)
from tests.test_pages import wire

WORD = "after_last_day"
NAMES = (*FOCUS, "QQQ")
NO_NAME = "No name can be traded; the reasons are in the journal."
TOO_DEAR = "Every contract tried was over the money allowed for it."
NEW_YEARS_EVE = dt.date(2026, 12, 31)  # a Thursday; the exchange is closed on the Friday


def rows(g: Rig, event: str) -> list[dict[str, Any]]:
    return [x for x in ledger.read(g.journal.path) if x["event"] == event]


def told(g: Rig) -> list[str]:
    """The texts of this process's pages about a day without a purchase."""
    return [msg for _, title, msg, _ in g.pages.texts if title == TITLE]


def year_end() -> Calendar:
    days = [NEW_YEARS_EVE + dt.timedelta(days=x) for x in range(-30, 20)]
    shut = (dt.date(2026, 12, 25), dt.date(2027, 1, 1), dt.date(2027, 1, 18))
    return Calendar(
        [
            {"date": x.isoformat(), "open": "09:30", "close": "13:00" if x == dt.date(2026, 12, 24) else "16:00"}
            for x in days
            if x.weekday() < 5 and x not in shut
        ],
        days[0],
        days[-1],
    )


class Gap:
    """The calendar, unable to answer for some dates."""

    def __init__(self, cal: Calendar, *dates: dt.date) -> None:
        self.cal, self.dates = cal, dates

    def session_for(self, day: dt.date) -> Session | None:
        if day in self.dates:
            raise CalendarError(f"no answer for {day}")
        return self.cal.session_for(day)

    def covers(self, day: dt.date) -> bool:
        return day not in self.dates and self.cal.covers(day)

    def previous_session(self, day: dt.date) -> Session:
        return self.cal.previous_session(day)


# ---- the first lock: the date a name gets ----------------------------------------------------------------------------
def test_with_today_and_tomorrow_listed_tomorrows_is_taken_and_today_is_never_asked_for(tmp_path: Path) -> None:
    listing = Listing(dict.fromkeys(EVERY, (TODAY, TOMORROW, FRIDAY)))
    g = desk(tmp_path, listing, word=WORD)
    assert g.r.arm()
    assert {k: n.expiry for k, n in g.r.names.items()} == dict.fromkeys(NAMES, TOMORROW)
    assert {k: n.oi for k, n in g.r.names.items()} == {k: {occ(k, TOMORROW): 5000.0} for k in NAMES}
    assert listing.asked == [(r, TOMORROW, TODAY + dt.timedelta(days=7)) for r in NAMES]
    (n,) = rows(g, "names")
    assert n["policy"] == WORD and n["expiries"] == dict.fromkeys(NAMES, TOMORROW.isoformat())


def test_a_list_that_holds_todays_contracts_unasked_does_not_bring_them_in(tmp_path: Path) -> None:
    """The dates are read from the contracts themselves, not from the question."""
    g = desk(tmp_path, lambda root, expiry, last=None: {occ(root, x): 1.0 for x in (TODAY, FRIDAY)}, word=WORD)
    assert g.r.arm()
    assert {n.expiry for n in g.r.names.values()} == {FRIDAY}


@pytest.mark.parametrize(
    ("day", "listed", "want"),
    [
        (NEW_YEARS_EVE, ("2026-12-31", "2027-01-01", "2027-01-04"), "2027-01-04"),  # Friday's last trades on Thursday
        (NEW_YEARS_EVE, ("2026-12-31", "2027-01-01"), None),
        (dt.date(2026, 12, 24), ("2026-12-24", "2026-12-25", "2026-12-28"), "2026-12-28"),
        (dt.date(2026, 12, 4), ("2026-12-04", "2026-12-07"), "2026-12-07"),  # over a weekend
        (dt.date(2026, 11, 27), ("2026-11-27", "2026-11-30"), "2026-11-30"),  # a half day
        (TODAY, ("2026-12-09",), "2026-12-09"),  # seven days away
        (TODAY, ("2026-12-10",), None),  # eight
        (TODAY, ("2026-12-02",), None),
    ],
)
def test_the_first_date_that_still_trades_after_today(
    tmp_path: Path, day: dt.date, listed: Sequence[str], want: str | None
) -> None:
    dates = [dt.date.fromisoformat(x) for x in listed]
    g = desk(tmp_path, Listing({"SPY": dates}), word=WORD, day=day)
    if day.month == 12 and day.day > 20:
        g.r.calendar = year_end()
    got, oi = g.r.expiry_for("SPY")
    assert got == (None if want is None else dt.date.fromisoformat(want))
    assert oi == ({} if got is None else {occ("SPY", got): 5000.0})


def test_a_name_with_only_todays_contracts_is_left_out_with_its_reason_and_the_others_trade(tmp_path: Path) -> None:
    listing = Listing({"AMZN": (TODAY,), "META": (TODAY,), "SPY": (TODAY, TOMORROW), "QQQ": (TODAY, FRIDAY)})
    g = desk(tmp_path, listing, word=WORD)
    assert g.r.arm()
    assert {k: n.expiry for k, n in g.r.names.items()} == {"QQQ": FRIDAY, "SPY": TOMORROW}
    (n,) = rows(g, "names")
    assert n["dropped"] == dict.fromkeys(FOCUS, "no expiry that trades after today within 7 days")
    assert n["topped_up"] == ["SPY"]


def test_a_date_the_calendar_cannot_answer_for_is_passed_over_and_the_next_one_taken(tmp_path: Path) -> None:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW, FRIDAY))), word=WORD)
    g.r.calendar = Gap(g.data.cal, TOMORROW)  # type: ignore[assignment]
    assert g.r.arm()
    assert {k: n.expiry for k, n in g.r.names.items()} == dict.fromkeys(NAMES, FRIDAY)


def test_a_calendar_that_answers_for_no_date_leaves_the_names_out_and_the_session_starts(tmp_path: Path) -> None:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW, FRIDAY))), word=WORD)
    g.r.calendar = Gap(g.data.cal, TOMORROW, FRIDAY)  # type: ignore[assignment]
    assert not g.r.arm()
    assert g.r.names == {} and g.r.off["names"] == "no name to trade" and len(rows(g, "armed")) == 1


def test_a_restart_at_noon_gives_the_same_dates(tmp_path: Path) -> None:
    listing = Listing(dict.fromkeys(EVERY, (TODAY, TOMORROW, FRIDAY)))
    g = desk(tmp_path, listing, word=WORD)
    g.r.arm()
    g2 = desk(tmp_path, listing, "12:00", word=WORD, before=g)
    g2.r.arm()
    assert {k: n.expiry for k, n in g2.r.names.items()} == {k: n.expiry for k, n in g.r.names.items()}
    assert (TODAY, None) not in [q[1:] for q in listing.asked]


# ---- the second lock: what is bought ---------------------------------------------------------------------------------
def test_a_contract_on_its_last_day_is_not_bought_whoever_put_it_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    assert try_to_buy(g, monkeypatch, TODAY) == ["guard-last-trading-day"]
    assert g.gw.sent == [] and [(p.state, p.notes[-1][1:]) for p in g.r.plans] == [
        ("rejected", ["entry-refused", "last-trading-day"])
    ]


def test_a_contract_that_trades_tomorrow_is_bought(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    assert try_to_buy(g, monkeypatch, TOMORROW) == [None]
    assert [x["occ"] for x in g.gw.sent] == [occ("SPY", TOMORROW)]


def test_an_entry_in_a_contract_on_its_last_day_is_not_sent_again_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first process ran under the older word, and the order service has not heard of its entry."""
    g = Rig(tmp_path, "10:58")
    assert try_to_buy(g, monkeypatch, TODAY) == [None]
    g2 = Rig(tmp_path, "10:58", expiry=WORD)
    g2.gw = g2.r.gateway = g2.r.book.g = g.gw
    g2.clock.advance(5)
    g2.sync()
    g2.r.plans = g2.r.store.load_all()
    g2.r.book.sync_entry(g2.r.plans[0])
    assert len(g.gw.sent) == 1 and g2.r.plans[0].state == "entering"
    assert g2.r.entry_refused_now(g2.r.plans[0]) == "last-trading-day"


def test_an_entry_in_tomorrows_contract_is_sent_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    assert try_to_buy(g, monkeypatch, TOMORROW) == [None]
    g.clock.t = sc.at("10:58", 10)
    g.sync()
    g.r.book.sync_entry(g.r.plans[0])
    assert [x["occ"] for x in g.gw.sent] == [occ("SPY", TOMORROW)] * 2


def _entry(g: Rig, symbol: str) -> OptionPlan:
    p = g.open_plan(symbol)
    p.state, p.fill, p.filled_at, p.own_qty, p.entry_id = "new", None, "", 0, ""
    g.gw.positions = []
    g.gw.statuses.clear()
    g.r.plans.clear()
    return p


@pytest.mark.parametrize("fault", ["name", "calendar"])
def test_a_contract_whose_last_day_cannot_be_told_is_not_bought(tmp_path: Path, fault: str) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    p = _entry(g, "SPY-TOMORROW" if fault == "name" else occ("SPY", TOMORROW))
    if fault == "calendar":
        g.r.calendar = Gap(g.data.cal, TOMORROW)  # type: ignore[assignment]
    assert g.r.book.refused_by_check(p) == "last-trading-day"
    g.r.book.enter(p, sc.at("11:02"), g.clock.t)
    assert g.gw.sent == [] and p.state == "rejected"


@pytest.mark.parametrize("word", ["nearest", "same_day"])
def test_under_the_older_words_the_second_lock_says_nothing(tmp_path: Path, word: str) -> None:
    g = Rig(tmp_path, "10:58", expiry=word)
    g.r.calendar = Gap(g.data.cal, TODAY)  # type: ignore[assignment]  # not even asked
    p = _entry(g, sc.OCC)
    assert g.r.book.refused_by_check(p) is None
    g.r.book.enter(p, sc.at("11:02"), g.clock.t)
    assert [x["occ"] for x in g.gw.sent] == [sc.OCC]


def test_a_name_without_a_date_is_not_traded(tmp_path: Path) -> None:
    """It does not fall back to today's contracts: the chain is not even read."""
    x = w.World(tmp_path)
    r = x.make({**w.CFG, "names": {**w.CFG["names"], "expiry": WORD}})
    x.m.now = w.at("09:25")
    assert r.arm() and r.names["SPY"].expiry is None
    w.run_until(r, x.m, x.b, w.at("10:27"))
    assert x.m.chain_calls == [] and x.b.sent == [] and r.today() == []
    assert w.events(x.rows, "name_without_expiry")


# ---- the sale is as it was -------------------------------------------------------------------------------------------
def test_tomorrows_contract_is_bought_and_sold_at_the_ordinary_time(tmp_path: Path) -> None:
    x = w.World(tmp_path)
    x.m.exp = f"{TOMORROW:%y%m%d}"
    r = x.make({**w.CFG, "names": {**w.CFG["names"], "expiry": WORD}}, scripted_names=False)
    bought = f"SPY{TOMORROW:%y%m%d}C00581000"
    marks = [Mark("PDL", 576.0), Mark("PDH", w.L), Mark("PWH", w.NEXT)]
    r.prepare = lambda: r.names.update(SPY=Name("SPY", marks, {bought: 5000.0}, TOMORROW))  # type: ignore[method-assign]
    x.m.now = w.at("09:25")
    assert r.arm()
    w.run_until(r, x.m, x.b, w.at("10:26", 10))
    (p,) = r.today()
    assert p.state == "open" and p.symbol == bought and set(x.m.chain_calls) == {TOMORROW}
    x.m.bid_fn = lambda t: 1.45
    w.run_until(r, x.m, x.b, w.at("15:09", 10), step_s=60)
    assert p.state == "open"
    w.run_until(r, x.m, x.b, w.at("15:10", 10))
    assert p.state == "closed" and p.exit_reason == "flatten"
    assert [s["reason_code"] for s in x.b.sent if s["kind"] == "flatten"] == ["FLATTEN"]
    assert TITLE not in [title for _, title in x.pager.fired]


def _held_since_yesterday(tmp_path: Path) -> Rig:
    """A trade of the session before, open, in a contract whose last day is today; the session starts at 09:25."""
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TODAY, TOMORROW))), word=WORD)
    p = g.open_plan(sc.OCC, filled_secs_ago=20 * 3600)
    p.date = (TODAY - dt.timedelta(days=1)).isoformat()
    p.trade_id = f"{p.date}-O-1"
    p.entry_id = p.entry_id.replace(f"{TODAY:%Y%m%d}", p.date.replace("-", ""))
    g.gw.statuses = {
        p.entry_id: it.IntentStatus(p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("resting"))
    }
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, True, p.entry_id)]
    g.r.store.save(p)
    g.r.plans.clear()
    g.r.arm()
    return g


def test_a_trade_of_yesterday_is_judged_by_every_exit_rule_from_the_first_poll(tmp_path: Path) -> None:
    g = _held_since_yesterday(tmp_path)
    (p,) = g.r.plans
    assert p.state == "open"
    g.quote(0.9)  # under the loss at which any trade is closed
    poll_at(g, "09:25", 12)
    assert g.gw.kinds() == ["exit"] and g.gw.sent[0]["occ"] == sc.OCC and p.exit_reason == "premium"


def test_an_unfilled_exit_of_yesterdays_trade_becomes_the_close_at_14_45(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no other rule in its way the trade goes at the time of a contract on its last day, marked as one."""
    from quantdesk_options_clone import decide

    g = _held_since_yesterday(tmp_path)
    real = decide.exit_reason
    monkeypatch.setattr(decide, "exit_reason", lambda x, cfg: r if (r := real(x, cfg)) == "flatten" else None)
    for hhmm in ("09:25", "12:00", "14:44"):
        g.clock.t = sc.at(hhmm, 30)
        g.quote(1.5)
        poll_at(g, hhmm, 30)
    assert g.gw.sent == []
    g.clock.t = sc.at("14:45")
    g.quote(1.5)
    poll_at(g, "14:45")
    assert [(x["kind"], x["reason_code"]) for x in g.gw.sent] == [("flatten", "DNE_EXPIRY")]


# ---- the page: no name can be traded ---------------------------------------------------------------------------------
def _no_name(tmp_path: Path, hhmm: str = "09:25", **kw: Any) -> Rig:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (kw.get("day", TODAY),))), hhmm, word=WORD, **kw)
    g.r.arm()
    assert g.r.off["names"] == "no name to trade"
    return g


def test_no_name_is_told_once_from_the_first_entry_time_on(tmp_path: Path) -> None:
    g = _no_name(tmp_path)
    poll_at(g, "09:59", 59)
    assert g.pages.texts == []
    poll_at(g, "10:00")
    assert g.pages.texts == [(f"options-clone-no-name-{TODAY.isoformat()}", TITLE, NO_NAME, 3)]
    for hhmm in ("10:01", "12:00", "14:31"):
        poll_at(g, hhmm)
    assert told(g) == [NO_NAME]
    assert [x["key"] for x in rows(g, "page")] == [f"no-name-{TODAY.isoformat()}"]


def test_a_restart_at_noon_tells_it_only_when_it_was_not_told(tmp_path: Path) -> None:
    g = _no_name(tmp_path / "a")
    poll_at(g, "10:00")
    after = _no_name(tmp_path / "a", "12:00", before=g)
    poll_at(after, "12:00", 10)
    assert told(after) == []
    g = _no_name(tmp_path / "b")  # it stopped before 10:00
    after = _no_name(tmp_path / "b", "12:00", before=g)
    poll_at(after, "12:00", 10)
    poll_at(after, "12:00", 20)
    assert told(after) == [NO_NAME]


def test_the_next_day_tells_it_again_in_the_same_journal(tmp_path: Path) -> None:
    g = _no_name(tmp_path)
    poll_at(g, "10:00")
    g2 = _no_name(tmp_path, day=TOMORROW)
    poll_at(g2, "10:00")
    assert told(g) == told(g2) == [NO_NAME]
    assert len({wire(g.pages.texts[0][0]), wire(g2.pages.texts[0][0])}) == 2


def test_names_that_came_back_before_ten_bring_no_page(tmp_path: Path) -> None:
    g = _no_name(tmp_path)
    again = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), "09:40", word=WORD, before=g)
    assert again.r.arm() and sorted(again.r.names) == sorted(NAMES)
    poll_at(again, "10:00")
    assert told(again) == []


def test_names_that_went_after_the_open_are_told(tmp_path: Path) -> None:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), word=WORD)
    g.r.pm_final = False
    assert g.r.arm()
    g.data.pre_codes = {x: ["GAP"] for x in EVERY}  # market-data does not vouch for the final pre-market read
    poll_at(g, "09:30", 10)
    assert g.r.names == {} and told(g) == []
    poll_at(g, "10:00")
    assert told(g) == [NO_NAME]


def test_a_second_try_at_arm_brings_one_page(tmp_path: Path) -> None:
    """`prepare` runs twice: market-data was down the first time."""
    g = desk(tmp_path, Listing({}), word=WORD)
    g.data.down = True
    g.r.arm()
    assert "levels" in g.r.off and g.r.arm_tries == 1
    g.data.down = False
    poll_at(g, "09:27")
    assert g.r.arm_tries == 2 and g.r.off == {"names": "no name to trade"} and told(g) == []
    poll_at(g, "10:00")
    poll_at(g, "10:01")
    assert told(g) == [NO_NAME]


def test_saved_names_that_cannot_be_used_bring_their_own_page_only(tmp_path: Path) -> None:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), word=WORD)
    g.r.arm()
    g.r.names_path().write_text("{torn")
    after = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), "11:00", word=WORD, before=g)
    after.r.arm()
    poll_at(after, "11:00", 10)
    assert after.r.off["names"] == "saved names unusable" and told(after) == []
    assert after.pages.keys() == ["options-clone:names-unusable"]


@pytest.mark.parametrize("state", ["open", "closed", "entering", "damaged"])
def test_no_page_says_no_purchase_on_a_day_that_had_one_or_may_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """The names are lost at a restart at noon, after a morning with a trade."""
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), word=WORD)
    g.r.arm()
    if state == "entering":  # sent, and the order service has no answer about it
        g.clock.t = sc.at("10:58", 2)
        g.r.names["SPY"] = Name("SPY", [], {}, TOMORROW)
        assert try_to_buy(g, monkeypatch, TOMORROW) == [None]
        (p,) = g.r.plans
    else:
        p = g.open_plan(occ("SPY", TOMORROW))
    if state == "closed":
        p.state, p.exit_fill, p.exit_at, p.own_qty, p.recorded = "closed", 1.6, g.clock.t.isoformat(), 0, True
        g.gw.positions = []
    g.r.store.save(p)
    if state == "damaged":
        (file,) = (tmp_path / "state" / "plans").rglob("plan_*.json")
        file.write_text("{torn")
    after = desk(tmp_path, Listing({}), "12:00", word=WORD, before=g)
    after.quote(1.5, symbol=p.symbol)
    after.r.arm()
    assert after.r.off["names"] == "no name to trade"
    poll_at(after, "12:00", 10)
    assert told(after) == []


def test_a_page_the_full_queue_dropped_goes_at_a_later_poll(tmp_path: Path) -> None:
    g = _no_name(tmp_path)
    g.pages.full = True
    poll_at(g, "10:00")
    assert told(g) == [] and rows(g, "page") == []
    g.pages.full = False
    poll_at(g, "10:00", 10)
    assert told(g) == [NO_NAME] and len(rows(g, "page")) == 1


# ---- the page: every contract too dear -------------------------------------------------------------------------------
def test_every_contract_too_dear_is_told_once_after_the_last_entry_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    refusing(g, [("OUTSIDE_BUDGET", "SIZE_ZERO"), ("CONCENTRATION",)])  # the price may be the second reason
    assert try_to_buy(g, monkeypatch, TOMORROW, 2) == ["OUTSIDE_BUDGET", "CONCENTRATION"]
    assert [p.notes[-1][1:] for p in g.r.plans] == [
        ["entry-refused", "OUTSIDE_BUDGET", "SIZE_ZERO"],
        ["entry-refused", "CONCENTRATION"],
    ]
    poll_at(g, "14:30")  # still a time to enter
    assert g.pages.texts == []
    poll_at(g, "14:30", 10)
    poll_at(g, "14:40")
    assert g.pages.texts == [(f"options-clone-too-dear-{TODAY.isoformat()}", TITLE, TOO_DEAR, 3)]
    assert [x["key"] for x in rows(g, "page")] == [f"too-dear-{TODAY.isoformat()}"]


def test_on_a_half_day_it_is_told_after_half_past_eleven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path, "10:58", half=True, expiry=WORD)
    refusing(g, [("SIZE_ZERO",)])
    try_to_buy(g, monkeypatch, TOMORROW)
    poll_at(g, "11:30")
    assert told(g) == []
    poll_at(g, "11:30", 10)
    assert told(g) == [TOO_DEAR]


def test_the_engines_own_price_limit_counts_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    g.r.lim = g.r.book.lim = dataclasses.replace(g.r.lim, max_limit_price=1.0)
    assert try_to_buy(g, monkeypatch, TOMORROW) == ["guard-limit-over-cap"] and g.gw.sent == []
    poll_at(g, "14:31")
    assert told(g) == [TOO_DEAR]


@pytest.mark.parametrize("answers", [[("SIZE_ZERO",), ("OUTSIDE_BUDGET",)], [("OUTSIDE_BUDGET",)]])
def test_one_refusal_for_another_reason_and_it_is_not_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, ...]]
) -> None:
    g = Rig(tmp_path, "10:58", expiry=WORD)
    refusing(g, answers)
    try_to_buy(g, monkeypatch, TOMORROW, len(answers))
    poll_at(g, "14:31")
    assert told(g) == []


def test_a_day_without_a_try_or_with_a_purchase_is_not_told(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path / "a", "10:58", expiry=WORD)
    poll_at(g, "14:31")
    assert told(g) == []
    g = Rig(tmp_path / "b", "10:58", expiry=WORD)
    refusing(g, [("SIZE_ZERO",)])
    try_to_buy(g, monkeypatch, TOMORROW)
    g.r.plans.append(e.closed(g, 2, "SPY", g.clock.t))
    poll_at(g, "14:31")
    assert told(g) == []


def test_a_restart_keeps_the_reasons_and_does_not_tell_it_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), "10:58", word=WORD)
    g.r.names["SPY"] = Name("SPY", [], {}, TOMORROW)
    refusing(g, [("OUTSIDE_BUDGET", "SIZE_ZERO")])
    try_to_buy(g, monkeypatch, TOMORROW)
    g2 = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), "13:00", word=WORD, before=g)
    g2.r.arm()
    poll_at(g2, "13:00", 10)
    assert told(g2) == []
    poll_at(g2, "14:31")
    assert told(g2) == [TOO_DEAR]
    g3 = desk(tmp_path, Listing(dict.fromkeys(EVERY, (TOMORROW,))), "14:35", word=WORD, before=g2)
    g3.r.arm()
    poll_at(g3, "14:35", 10)
    assert told(g3) == []


def test_every_code_of_a_later_answer_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The order service took the entry first, and its own record says afterwards why it sent nothing; or it refuses the
    entry when it is sent a second time."""
    for how in ("record", "again"):
        g = Rig(tmp_path / how, "10:58", expiry=WORD)
        assert try_to_buy(g, monkeypatch, TOMORROW) == [None]
        (p,) = g.r.plans
        g.clock.t = sc.at("10:58", 10)
        g.sync()
        codes = ("OUTSIDE_BUDGET", "SIZE_ZERO")
        if how == "record":
            g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "rejected", code=codes[0], codes=codes)
        else:
            refusing(g, [codes])
        g.r.book.sync_entry(p)
        assert p.state == "rejected" and p.notes[-1][-2:] == list(codes)
        poll_at(g, "14:31")
        assert told(g) == [TOO_DEAR]


def test_every_code_of_the_order_services_own_answer_reaches_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real client over the documented answer (docs/gateway-contract.md)."""

    def answer(request: httpx.Request) -> httpx.Response:
        doc = json.loads(request.content)
        return httpx.Response(403, json={"intent_id": doc["intent_id"], "codes": ["OUTSIDE_BUDGET", "SIZE_ZERO"]})

    g = Rig(tmp_path, "10:58", expiry=WORD)
    c = sc.cfg()["gateway"]
    real = it.HttpGateway(
        "http://gateway",
        c["intents_path"],
        c["heartbeat_path"],
        c["state_path"],
        c["reconcile_path"],
        key_id="options-clone",
        key=SecretStr("k"),
        client=httpx.Client(transport=httpx.MockTransport(answer)),
        clock=lambda: 1_700_000_000,
        today=lambda: TODAY,
    )
    monkeypatch.setattr(g.r.book, "g", real)
    assert try_to_buy(g, monkeypatch, TOMORROW) == ["OUTSIDE_BUDGET"]
    assert g.r.plans[0].notes[-1][1:] == ["entry-refused", "OUTSIDE_BUDGET", "SIZE_ZERO"]


@pytest.mark.parametrize("msg", [NO_NAME, TOO_DEAR])
def test_the_pages_pass_cores_filter_unchanged(msg: str) -> None:
    for text in (TITLE, msg):
        assert scrub(text) == text and is_page_safe(text)
    for key in ("no-name", "too-dear"):
        assert wire(f"options-clone-{key}-2026-12-02") == f"engine:options-clone-{key}-2026-12-02"


# ---- the configuration -----------------------------------------------------------------------------------------------
def test_a_configuration_without_the_word_is_refused_at_the_start(tmp_path: Path) -> None:
    raw = sc.raw()
    del raw["names"]["expiry"]
    with pytest.raises(ConfigFileError) as err:
        validate(raw)
    assert err.value.codes == ("CONFIG_MISSING",)
    g = Rig(tmp_path)
    cfg = sc.cfg()
    del cfg["names"]["expiry"]
    with pytest.raises(KeyError, match="expiry"):
        Runner(
            TODAY,
            cfg,
            g.r.lim,
            g.data,
            g.api,
            g.gw,
            g.data.cal,
            g.clock,
            lambda s: None,
            d.Pages(),
            g.journal,
            tmp_path / "s",
        )


# ---- the morning check -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("target", "listed", "good"),
    [
        ("2026-12-02", ("2026-12-02",), False),
        ("2026-12-02", ("2026-12-02", "2026-12-03"), True),
        ("2026-12-31", ("2026-12-31", "2027-01-01"), False),  # the exchange is closed on the Friday
        ("2026-12-31", ("2027-01-01", "2027-01-04"), True),
        ("2026-12-02", ("soon", "2031-01-02", ""), False),  # dates it cannot judge
        ("2026-12-02", ("soon", "2026-12-04"), True),
        ("2026-12-02", (), False),
    ],
)
def test_the_morning_check_knows_the_word(target: str, listed: Sequence[str], good: bool) -> None:
    assert pc.tradeable("SPY", target, {"SPY": listed}, WORD) is good


@pytest.mark.parametrize("day", [TODAY, dt.date(2026, 12, 4), dt.date(2026, 12, 24), NEW_YEARS_EVE])
def test_the_morning_check_and_the_engine_agree_on_every_list_of_dates(tmp_path: Path, day: dt.date) -> None:
    g = desk(tmp_path, Listing({}), word=WORD, day=day)
    if day.day > 20:
        g.r.calendar = year_end()
    for bits in range(2**8):
        dates = [day + dt.timedelta(days=n) for n in range(8) if bits >> n & 1]
        g.data.contracts = Listing({"SPY": dates})  # type: ignore[method-assign]
        mine = g.r.expiry_for("SPY")[0] is not None
        assert pc.tradeable("SPY", day.isoformat(), {"SPY": [x.isoformat() for x in dates]}, WORD) is mine, dates


def _morning(policy: str | None, expiries: dict[str, list[str]], unlisted: dict[str, str]) -> dict[str, pc.Check]:
    from tests.ported import test_pipeline_check as t

    o = t.options()
    o["tickers"][1]["levels"][0]["price"] += 0.30  # AMZN's level is wrong
    kw = {} if policy is None else {"policy": policy}
    got = pc.assess("pre-open", t.NOW_PRE, t.radar(), o, t.DAILY, expiries, {"SPY": 580.1}, [], unlisted=unlisted, **kw)
    return {c.id: c for c in got}


def test_a_name_whose_list_failed_counts_as_one_the_engine_may_trade() -> None:
    day = "2026-10-20"
    listed = {"SPY": ["2026-10-21"], "QQQ": ["2026-10-21"]}
    for word in (WORD, "nearest", None):
        got = _morning(word, listed, {"AMZN": "timeout"})
        assert got["options.levels.AMZN"].severity == "fail", word
        assert not got["options.listing.AMZN"].ok and "1 not verified" in got["focus.tradeable"].detail
    only_today = {**listed, "AMZN": [day]}
    assert _morning(WORD, only_today, {})["options.levels.AMZN"].severity == "warn"
    assert _morning("nearest", only_today, {})["options.levels.AMZN"].severity == "fail"


def test_the_morning_check_says_what_it_looked_for() -> None:
    listed = {"SPY": ["2026-10-20", "2026-10-21"], "AMZN": ["2026-10-20"], "QQQ": ["2026-10-21"]}
    text = _morning(WORD, listed, {})["focus.tradeable"].detail
    assert text.startswith("1 of 2 focus names have a contract that trades after 2026-10-20, within 7 days of it: SPY")
    old = _morning(None, listed, {})["focus.tradeable"].detail
    assert old == _morning("nearest", listed, {})["focus.tradeable"].detail
    assert old.startswith("2 of 2 focus names have a contract expiring within 7 days of 2026-10-20: AMZN, SPY")
    same = _morning("same_day", listed, {})["focus.tradeable"].detail
    assert same.startswith("2 of 2 focus names have a contract expiring 2026-10-20: AMZN, SPY")
