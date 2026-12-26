"""A trade that is over at the order service while its record cannot be read whole: the account, read in the same poll, holds none
of the contract. The engine waits: it sends nothing and books nothing, pages the record once, and the first record that can be
read books the trade with its loss. Until then the trade stays open in the books and is named at 15:20 and at the session's end."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger, sanitise

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_session_end_flat import Job, one_check
from tests.test_t3_m3_blind_exit import _healthy, _poll
from tests.test_unreadable_record import _pages

DUE = sc.at("15:10")
SOLD: dict[str, Any] = {"state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.05}
STOP, CLOSE = {**SOLD, "kind": "protect"}, {**SOLD, "kind": "flatten"}
OVER: dict[str, Any] = {
    "kind": "entry",
    "state": "closed",
    "status": "accepted",
    "codes": [],
    "legs": [STOP],
    "filled_qty": 1,
    "avg_entry": 1.5,
}
LOST = (1.05 - 1.5) * 100  # before the fees


def _bad(name: str, leg: dict[str, Any]) -> dict[str, Any]:
    bad: dict[str, dict[str, Any]] = {
        "legs-object": {"legs": {}},
        "legs-null": {"legs": None},
        "both": {"codes": {}, "legs": {}},
        "a-leg-without-a-count": {"legs": [{**leg, "filled_qty": "x"}]},
        "no-count": {"filled_qty": float("nan")},
    }
    return bad[name]


BAD = ["legs-object", "legs-null", "both", "a-leg-without-a-count", "no-count"]


class Record:
    """One intent's record at the order service, as it is and as it is sent."""

    def __init__(self, gw: Any, intent_id: str, whole: dict[str, Any], **over: Any) -> None:
        self.whole, self.sent, self.asked = whole, {**whole, **over}, 0
        real = gw.status

        def status(intent: str) -> it.IntentStatus:
            if intent != intent_id:
                return real(intent)  # type: ignore[no-any-return]
            self.asked += 1
            return it.parse_status(intent, self.sent)

        gw.status = status

    def mended(self) -> None:
        self.sent = self.whole


def _go(g: Rig, polls: int, bid: float = 1.0) -> None:
    for _ in range(polls):
        g.quote(bid, age_s=-9)
        _poll(g)


def _waits(g: Rig, p: OptionPlan, kinds: list[str] | None = None) -> None:
    assert p.state in ("open", "exiting") and g.gw.kinds() == (kinds or []) and len(_pages(g)) == 1
    names = [r["event"] for r in ledger.read(g.journal.path)]
    assert "trade_closed" not in names and "protect_failed" not in names
    assert not [k for k in g.pages.keys() if "by-hand" in k or "flatten-required" in k]


def _booked(g: Rig, p: OptionPlan) -> None:
    assert (p.state, p.exit_fill) == ("closed", 1.05)
    assert g.r.pnl_view()[0] == pytest.approx(LOST - 2 * g.r.fee) and g.r.losing_streak()[0] == 1
    (row,) = [r for r in ledger.read(g.journal.path) if r["event"] == "trade_closed"]
    assert row["pnl"] < 0 and row["counts"] is True


@pytest.mark.parametrize("polls", [1, 12])
@pytest.mark.parametrize("at", ["11:00", "15:10"])
@pytest.mark.parametrize("bid", [1.0, 1.6])  # under the stop, or healthy
@pytest.mark.parametrize("leg", ["stop", "gateway-close"])
@pytest.mark.parametrize("bad", BAD)
def test_it_waits_for_a_record_that_can_be_read_and_books_that(
    tmp_path: Path, bad: str, leg: str, bid: float, at: str, polls: int
) -> None:
    g, p = _healthy(tmp_path)
    if at == "15:10":
        g.clock.t = DUE - dt.timedelta(seconds=10)
    sold = STOP if leg == "stop" else CLOSE
    record = Record(g.gw, p.entry_id, {**OVER, "legs": [sold]}, **_bad(bad, sold))
    g.gw.positions = []
    _go(g, polls, bid)
    _waits(g, p)
    record.mended()
    _go(g, 1, bid)
    assert g.gw.sent == [] and p.exit_reason == ("broker-stop" if leg == "stop" else "flatten")
    _booked(g, p)


@pytest.mark.parametrize("polls", [1, 12])
@pytest.mark.parametrize("bad", BAD)
def test_so_it_does_for_the_record_of_a_stop_that_was_sent_again(tmp_path: Path, bad: str, polls: int) -> None:
    g, p = _healthy(tmp_path)
    p.protect_id, p.protect_sent = p.entry_id[:-1] + "f", 1
    p.protect_sent_at = (g.clock.t - dt.timedelta(minutes=10)).isoformat()
    Record(g.gw, p.entry_id, {**OVER, "state": "exiting", "legs": []})
    whole = {**OVER, "kind": "protect", "state": "done"}
    record = Record(g.gw, p.protect_id, whole, **_bad(bad, STOP))
    g.gw.positions = []
    _go(g, polls)
    _waits(g, p)
    record.mended()
    _go(g, 1)
    assert g.gw.sent == []
    _booked(g, p)


def test_an_exit_refused_because_the_trade_is_gone_waits_too(tmp_path: Path) -> None:
    """The account showed the lot a moment longer than it was there: the exit went out and found no trade."""
    g, p = _healthy(tmp_path)
    record = Record(g.gw, p.entry_id, OVER, legs=None)
    _go(g, 1)
    before = g.gw.kinds()
    assert before[-1] == "exit"  # the account shows the lot: the exit goes, as ever
    Record(g.gw, p.exit_ids[0], {**OVER, "kind": "exit", "status": "refused", "codes": ["NO_TRADE"], "legs": []})
    g.gw.positions = []
    _go(g, 12)
    _waits(g, p, before)
    record.mended()
    _go(g, 1)
    _booked(g, p)


def test_an_exit_of_its_own_that_sold_books_it_at_once(tmp_path: Path) -> None:
    """The exit's own record can be read, whatever the entry's says."""
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    _go(g, 1)
    Record(g.gw, p.exit_ids[0], {**OVER, "kind": "exit", "state": "done", "legs": [{**SOLD, "kind": "exit"}]})
    g.gw.positions = []
    _go(g, 1)
    _booked(g, p)


def test_a_restart_sends_no_stop_for_it(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.gw.positions = []
    g.r.connect_at_arm()
    assert g.gw.sent == [] and p.state == "open"


@pytest.mark.parametrize("held", [None, 1])
def test_guard_the_account_unread_or_holding_the_lot_lets_the_exit_go(tmp_path: Path, held: int | None) -> None:
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.r.book.sync_open(p)
    assert g.r.book.exit_now(p, "premium", 1.0, held, True) is False
    assert g.gw.kinds()[-1] == "exit"


@pytest.mark.parametrize("which", ["entry", "exit"])
def test_unread_to_the_end_it_stays_open_and_is_named_at_1520_and_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    job = Job(tmp_path, monkeypatch, "15:18")
    p = Rig(tmp_path / "rig", "15:18").open_plan()
    if which == "exit":
        p.state, p.exit_reason, p.exit_ids = "exiting", "premium", [p.entry_id[:-1] + "e"]
        p.exit_sent_at = sc.at("15:17").isoformat()
        Record(job.gw, p.entry_id, {**OVER, "state": "exiting", "legs": []})
        Record(job.gw, p.exit_ids[0], {**OVER, "kind": "exit", "state": "done"}, legs=None)
        job.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled")
    else:
        Record(job.gw, p.entry_id, OVER, legs=None)
    PlanStore(tmp_path / "state" / "plans").save(p)
    at: dict[str, str] = {}

    def tick() -> None:
        for k in job.pages.keys():
            at.setdefault(k, job.clock.t.strftime("%H:%M"))

    monkeypatch.setattr(job, "tick", tick)
    check, end = one_check(job.run())
    assert check["flat"] is False and check["own_open"] == [p.symbol]
    assert end["open"] == [p.trade_id] and end["day"] <= -0.25 * 150  # at its stop, 25% under the fill: never "no loss"
    name = f"trade 1 of {p.date}"
    said = {k: m for k, _, m, _ in job.pages.texts}
    (first,) = [k for k in said if "not-flat" in k]
    (last,) = [k for k in said if "not-booked" in k]
    seen = {k.replace(":", "-"): t for k, t in at.items()}
    assert [t for k, t in seen.items() if k.startswith("options-clone-not-flat")] == ["15:20"]
    assert not [k for k in seen if "not-booked" in k]  # raised after the last poll
    for k in (first, last):
        assert name in said[k] and sanitise.scrub(said[k]) == said[k]
    assert not [k for k in said if "flatten-required" in k]  # nothing is there to be sold by hand
    assert job.gw.sent == []


def test_a_pager_that_fails_on_that_last_page_does_not_stop_the_session_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(tmp_path, monkeypatch, "15:58")
    p = Rig(tmp_path / "rig", "15:58").open_plan()
    Record(job.gw, p.entry_id, OVER, legs=None)
    PlanStore(tmp_path / "state" / "plans").save(p)
    fire = job.pages.fire

    def no_pager(key: str, title: str, msg: str, prio: int = 4) -> None:
        if "not-booked" in key:
            raise RuntimeError("the pager is gone")
        fire(key, title, msg, prio)

    monkeypatch.setattr(job.pages, "fire", no_pager)
    rows = job.run()
    (lost,) = [r for r in rows if r["event"] == "page_error"]
    assert lost["key"] == "not-booked" and rows[-1]["event"] == "session_end"


def test_guard_a_lot_taken_by_hand_after_the_record_was_good_again_is_booked_as_that(tmp_path: Path) -> None:
    """A record that could not be read once does not keep the trade waiting for ever."""
    g, p = _healthy(tmp_path)
    record = Record(g.gw, p.entry_id, {**OVER, "state": "open", "legs": []}, legs=None)
    _go(g, 1, 1.6)
    assert len(_pages(g)) == 1 and p.state == "open"
    record.mended()
    g.gw.statuses[p.protect_id] = it.IntentStatus(p.protect_id, "working")  # the stop sent for the lot is on record too
    g.gw.positions = []
    _go(g, 2)  # one short list alone is no proof
    assert p.state == "unresolved"


def test_an_exit_that_sold_nothing_and_an_account_without_the_lot_wait_too(tmp_path: Path) -> None:
    """Only the codes of the exit's record are damaged, and its legs say that it sold nothing: what did is not known yet."""
    g, p = _healthy(tmp_path)
    _go(g, 1)
    ended = {"kind": "exit", "state": "canceled", "broker_status": "canceled", "filled_qty": 0}
    Record(g.gw, p.entry_id, {**OVER, "state": "exiting", "legs": []})
    Record(g.gw, p.exit_ids[0], {**OVER, "kind": "exit", "state": "done", "legs": [ended], "codes": "x"})
    g.gw.positions = []
    _go(g, 12)
    _waits(g, p, ["exit"])


@pytest.mark.parametrize(("bid", "at"), [(1.6, 1.0), (1.2, 1.0), (0.9, 0.9)])
def test_guard_the_days_figure_takes_the_last_bid_out_before_it_puts_the_stop_in(
    tmp_path: Path, bid: float, at: float
) -> None:
    """At its stop (1.0), or at the last bid when that was lower: once, not both."""
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.r.last_bid[p.trade_id], p.stop_price = bid, 1.0
    g.gw.positions = []
    _go(g, 1, bid)
    assert g.r.book.waits(p, 0) and g.r.day_at_end() == pytest.approx((at - 1.5) * 100 - g.r.fee)


@pytest.mark.parametrize("sure", [True, False])
def test_the_page_to_close_by_hand_is_held_back_only_by_a_clean_reconcile(tmp_path: Path, sure: bool) -> None:
    """An order service that is not sure of its account may have lost the row: the trade may still be there."""
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.gw.positions = []
    if not sure:
        g.gw.ok, g.gw.unknown = False, ["POSITION_UNEXPLAINED"]
    g.clock.t = sc.at("15:19")
    _go(g, 45)
    g.r.not_booked_page()
    said = {k: m for k, _, m, _ in g.pages.texts}
    assert bool([k for k in said if "flatten-required" in k]) is not sure
    (flat,) = [m for k, m in said.items() if "not-flat" in k]
    (last,) = [m for k, m in said.items() if "not-booked" in k]
    for m in (flat, last):
        assert f"trade 1 of {p.date}" in m and ("no longer holds" in m) is sure and sanitise.scrub(m) == m
    assert g.gw.sent == []


def test_an_account_that_is_no_longer_clean_after_the_check_lets_that_page_go(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.gw.positions = []
    g.clock.t = sc.at("15:19")
    _go(g, 12)
    g.gw.ok = False
    _go(g, 30)
    assert [k for k in g.pages.keys() if "flatten-required" in k]


def test_a_reconcile_that_was_not_clean_at_the_check_lets_it_go_too(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.gw.positions = []
    real = g.gw.reconcile
    setattr(g.gw, "reconcile", lambda: dataclasses.replace(real(), clean=False))
    g.clock.t = sc.at("15:19")
    _go(g, 45)
    assert g.r.acct is not None and g.r.acct.ok
    assert [k for k in g.pages.keys() if "flatten-required" in k]


@pytest.mark.parametrize("undated", [False, True])
@pytest.mark.parametrize("old", ["list", "verdict", "both"])
def test_a_list_or_a_verdict_that_stood_still_holds_that_page_back_no_more(
    tmp_path: Path, old: str, undated: bool
) -> None:
    """Clean, but of 15:05: what the account holds now is not known, and the lot may be there."""
    g, p = _healthy(tmp_path)
    Record(g.gw, p.entry_id, OVER, legs=None)
    g.gw.positions = []
    account, reconcile, at = g.gw.account, g.gw.reconcile, None if undated else sc.at("15:05")
    if old != "verdict":
        setattr(g.gw, "account", lambda: dataclasses.replace(account(), positions_read_at=at))
    if old != "list":
        setattr(g.gw, "reconcile", lambda: dataclasses.replace(reconcile(), as_of=at))
    g.clock.t = sc.at("15:19")
    _go(g, 45)
    assert [k for k in g.pages.keys() if "flatten-required" in k]
    (flat,) = [m for k, _, m, _ in g.pages.texts if "not-flat" in k]
    assert "no longer holds" not in flat
