"""The live-money review's fixes (quantdesk-infra docs/handover/options-clone-review.md): each test is the failing sequence
the review reproduced, red before its fix. The execution answers under tests/fixtures/execution were captured from the real
gateway in a test rig, not invented."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.marketdata import DataError, HttpMarketData
from quantdesk_options_clone.session_job import Heartbeat
from tests import scenario as sc
from tests.rig import Rig

FIXTURES = Path(__file__).parent / "fixtures" / "execution"
NOW = dt.datetime(2026, 12, 2, 15, 30, tzinfo=dt.UTC)


def fixture(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((FIXTURES / f"{name}.json").read_text()))


def _poll(g: Rig, seconds: float = 10, bid: float = 0.9) -> None:
    g.clock.advance(seconds)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"))
    g.quote(bid)
    g.r.step()


def _refused(xid: str, code: str) -> it.IntentStatus:
    return it.IntentStatus(xid, "rejected", code=code, codes=(code,), answer="refused")


# ---- C1: execution's engine state has no mark; a stale quote still prices the exit ---------------------------------------
def test_c1_a_quote_a_few_seconds_past_fresh_never_closes_the_trade_and_blind_exit_s_does(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()  # the account's position carries no mark, as execution's does not
    g.quote(1.6, age_s=6)  # past feeds.quote_max_age_s (5), far under feeds.blind_exit_s (120)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    bid, age = g.r.bid(p, g.clock.t)
    assert bid == 1.6 and age is not None and 5 < age < 10
    g.quote(1.6, age_s=121)
    g.r.step()
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"
    first = g.gw.sent[0]["order"]["limit_price"]
    assert first < 1.6 * 0.95  # the blind collar, not the fresh-bid one


def test_c1_execution_engine_state_carries_no_mark_and_the_parser_says_so() -> None:
    acct = it.parse_state(fixture("engine_state_open_position"))
    assert acct.marks() == {} and len(acct.positions) == 1
    pos = acct.positions[0]
    assert pos.symbol == "ABC261204C00020000" and pos.ours and pos.protected is False and pos.qty == 1
    assert it.parse_state(fixture("engine_state_open_position_protected")).positions[0].protected is True
    assert it.parse_state(fixture("engine_state_flat")).positions == ()


# ---- C2: the parsers against execution's real answers -----------------------------------------------------------------
def test_c2_intent_records_from_execution_parse_as_the_book_expects() -> None:
    entry = fixture("intent_entry_filled")
    s = it.parse_status(entry["intent_id"], entry)
    assert s.state == "filled" and s.filled_qty == 1 and s.avg_fill_price == 1.5 and s.protection.state == "none"
    assert it.parse_status(entry["intent_id"], entry, protected=True).protection.state == "resting"
    prot = fixture("intent_protect_not_raised")
    ps = it.parse_status(prot["intent_id"], prot)
    assert ps.state == "rejected" and "STOP_NOT_RAISED" in ps.codes
    refused = fixture("intent_exit_sell_refused_by_broker")
    rs = it.parse_status(refused["intent_id"], refused)
    assert rs.state == "cancelled" and rs.filled_qty == 0  # accepted, done, the one sell leg refused: it ended unfilled
    # execution follows the sell inside its poll; one that did not fill in time is cancelled and the stop re-rested
    timed_out = fixture("intent_exit_timed_out_reprotected")
    ts = it.parse_status(timed_out["intent_id"], timed_out)
    assert ts.state == "cancelled" and ts.filled_qty == 0  # ended unfilled: the book sends the next one, a collar wider
    reprotected = it.parse_state(fixture("engine_state_open_position_reprotected")).positions[0]
    assert (
        reprotected.qty == 1 and reprotected.protected is False
    )  # the new stop is at the broker, not yet acknowledged
    filled = fixture("intent_exit_filled")
    fs = it.parse_status(filled["intent_id"], filled)
    assert fs.state == "filled" and fs.filled_qty == 1 and fs.avg_fill_price == 1.44


# ---- C3 + C4 + C5: a refused exit is tried again, the flatten still goes out, and every attempt asks for DNE ------------
def test_c3_a_refused_exit_is_replaced_after_exit_resend_s_and_the_flatten_goes_out_at_the_deadline(
    tmp_path: Path,
) -> None:
    g = Rig(tmp_path, "14:43")  # the contract expires today: the book must be flat by 14:45
    g.minute_rows("14:43")
    p = g.open_plan()
    g.gw.refuse = "PRICE_COLLAR"
    g.quote(0.9)  # under the stop: the premium exit
    g.r.step()
    assert g.gw.kinds() == ["exit"] and p.seq == 2  # the exit counts on the trade's sequence
    g.gw.statuses[p.exit_ids[-1]] = _refused(p.exit_ids[-1], "PRICE_COLLAR")
    _poll(g, 10)
    assert len(g.gw.sent) == 1  # refused, and inside exits.exit_resend_s: not yet
    _poll(g, 20)
    assert g.gw.kinds() == ["exit", "exit"] and p.seq == 3
    assert g.gw.sent[1]["reason_code"] == "EXIT_PREMIUM_R1"
    assert g.gw.sent[1]["order"]["limit_price"] < g.gw.sent[0]["order"]["limit_price"]  # one collar wider
    g.gw.statuses[p.exit_ids[-1]] = _refused(p.exit_ids[-1], "PRICE_COLLAR")
    _poll(g, 90)  # 14:45: the flatten deadline, a forced reason: at once, whatever the cadence
    assert g.gw.kinds()[-1] == "flatten" and p.state == "exiting"
    assert g.gw.sent[-1]["reason_code"] == "DNE_EXPIRY"  # attempt 2, and still the exact reason the gateway matches


def test_c4_every_forced_close_of_an_expiring_contract_carries_the_exact_dne_reason() -> None:
    for attempt in (0, 1, 2):
        doc = it.exit_intent(
            account_ref="live-main",
            session=sc.DAY,
            root="SPY",
            occ=sc.OCC,
            qty=1,
            reference=1.0,
            collar_pct=3.0,
            why="flatten",
            attempt=attempt,
            forced=True,
            now=NOW,
            expiry_day=True,
        )
        assert doc["reason_code"] == "DNE_EXPIRY" and doc["kind"] == "flatten"


# ---- C6: core's pager contract -----------------------------------------------------------------------------------------
def test_c6_a_lost_critical_page_turns_entries_off_for_the_day_and_exits_go_on(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.pages.lost = True
    g.quote(0.9)
    g.r.step()
    assert g.r.off["pages-lost"] and "pages-lost" in g.r.all_off()
    assert g.gw.kinds() == ["exit"] and p.state == "exiting"
    g.pages.lost = False
    _poll(g, 10)
    assert "pages-lost" in g.r.off  # for the day, not a transient pause


# ---- C7: the heartbeat attests the loop ------------------------------------------------------------------------------
def test_c7_the_heartbeat_is_withheld_once_the_loop_has_not_completed_a_poll_for_stale_after_s() -> None:
    posts: list[int] = []

    class G:
        def heartbeat(self) -> bool:
            posts.append(1)
            return True

    t = [100.0]
    hb = Heartbeat(cast(Any, G()), stale_after_s=30.0, monotonic=lambda: t[0])
    assert hb.beat() and len(posts) == 1
    t[0] = 129.0
    assert hb.beat() and len(posts) == 2
    t[0] = 131.0
    assert hb.beat() is False and len(posts) == 2  # the loop is silent: so is the heartbeat
    hb.touch()
    assert hb.beat() and len(posts) == 3


# ---- C9: one failed market-data read is tried again ------------------------------------------------------------------
def test_c9_one_failed_bars_read_is_tried_once_more_and_two_are_a_data_error() -> None:
    calls = [0]
    waited: list[float] = []

    def once(r: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            raise httpx.ConnectError("blip")
        return httpx.Response(200, json={"bars": {"SPY": []}}, headers={"x-qd-feed": "sip"})

    md = HttpMarketData("http://md", client=httpx.Client(transport=httpx.MockTransport(once)), sleep=waited.append)
    assert md.minutes(["SPY"], NOW, NOW + dt.timedelta(minutes=5)) == {"SPY": []}
    assert calls[0] == 2 and waited == [1.0]

    calls[0] = 0

    def five_oh_three(r: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(503 if calls[0] == 1 else 200, json={"bars": {"SPY": []}}, headers={"x-qd-feed": "sip"})

    md = HttpMarketData(
        "http://md", client=httpx.Client(transport=httpx.MockTransport(five_oh_three)), sleep=waited.append
    )
    assert md.minutes(["SPY"], NOW, NOW + dt.timedelta(minutes=5)) == {"SPY": []} and calls[0] == 2

    def down(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    md = HttpMarketData("http://md", client=httpx.Client(transport=httpx.MockTransport(down)), sleep=waited.append)
    with pytest.raises(DataError):
        md.minutes(["SPY"], NOW, NOW)


# ---- C10: a forced exit goes out into a halt -------------------------------------------------------------------------
def test_c10_a_discretionary_exit_waits_for_a_halt_to_lift_and_a_forced_one_does_not(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.data.halts["SPY"] = HaltState(True, g.clock.t)
    g.r.read_halts()
    g.r.exit(p, "premium", g.clock.t, 0.9)
    assert g.gw.sent == [] and p.state == "open"
    g.r.exit(p, "protect-failed", g.clock.t, 1.5)
    assert g.gw.kinds() == ["flatten"] and p.state == "exiting"


# ---- C11: the day's latches survive a restart ---------------------------------------------------------------------------
def test_c11_a_restart_keeps_the_fill_over_cap_and_feed_unfit_latches(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(fill=15.5)  # above contract.max_ask
    g.r.store.save(p)
    g.journal.write("feed_unfit", why="median quote age 9.0s")
    g2 = Rig(tmp_path)  # a new process over the same state folder
    g2.gw = g.gw
    g2.r.gateway = g.gw
    g2.r.book.g = g.gw
    g2.r.arm()
    assert g2.r.off["fill-over-cap"] and g2.r.off["quotes"] == "quotes-unfit"


# ---- C12: the fallback names are paged ---------------------------------------------------------------------------------
def test_c12_trading_the_fallback_names_is_paged(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")  # the api double has no focus edition
    g.r.arm()
    assert (g.r.names_source or "").startswith("fallback")
    assert any(k.startswith("options-clone:names-fallback") for k in g.pages.keys())


# ---- C13: a position the account reports unprotected is closed ----------------------------------------------------------
def test_c13_a_position_unprotected_at_the_broker_for_a_minute_is_closed_whatever_the_protect_answers(
    tmp_path: Path,
) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(filled_secs_ago=20)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("none")
    )
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, False, p.entry_id)]  # protected_at_broker false
    g.gw.refuse = "STOP_NOT_RAISED"  # and every protect is answered "the stop stands"
    g.quote(1.6)
    g.r.step()
    assert g.gw.kinds() == ["protect"] and p.protect_sent == 0 and p.unprotected_since
    for _ in range(5):
        _poll(g, 10, bid=1.6)
    assert p.state == "open" and all(k == "protect" for k in g.gw.kinds())
    _poll(g, 10, bid=1.6)  # 60 s unprotected
    assert p.exit_reason == "protect-failed" and p.state == "exiting" and g.gw.kinds()[-1] == "flatten"
    assert any(k.startswith("options-clone:protect-failed") for k in g.pages.keys())


def test_c13_a_stop_that_rests_again_clears_the_unprotected_timer(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(filled_secs_ago=20)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("none")
    )
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, False, p.entry_id)]
    g.quote(1.6)
    g.r.step()
    assert p.unprotected_since
    g.gw.statuses[p.protect_id] = it.IntentStatus(p.protect_id, "working")
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, True, p.entry_id)]
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("resting")
    )
    for _ in range(8):
        _poll(g, 10, bid=1.6)
    assert p.state == "open" and g.gw.kinds() == ["protect"] and p.unprotected_since == ""


def test_c13_a_transient_unprotected_read_does_not_arm_a_timer_for_the_life_of_the_trade(tmp_path: Path) -> None:
    """One false read past the grace, then the stop rests again (execution keeps its `STOP_NOT_RAISED` record for the
    protect), then one false read 70 s later: the trade stays open, because the timer cleared when the stop rested."""
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(filled_secs_ago=20)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("none")
    )
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, False, p.entry_id)]
    g.gw.refuse = "STOP_NOT_RAISED"
    g.quote(1.6)
    g.r.step()
    assert g.gw.kinds() == ["protect"] and p.unprotected_since
    g.gw.statuses[p.protect_id] = _not_raised(p.protect_id)
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, True, p.entry_id)]
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("resting")
    )
    for _ in range(7):
        _poll(g, 10, bid=1.6)
    assert p.unprotected_since == "" and p.state == "open"
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, False, p.entry_id)]  # one false read, 70 s on
    _poll(g, 10, bid=1.6)
    assert p.state == "open" and p.exit_reason == ""
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, True, p.entry_id)]
    _poll(g, 10, bid=1.6)
    assert p.state == "open" and p.unprotected_since == ""


# ---- guards the review broke by hand and found without a red test -------------------------------------------------------
def _limits() -> Any:
    import yaml

    from quantdesk_options_clone.limits import Limits

    return Limits.from_risk(yaml.safe_load((sc.ROOT / "config" / "risk.yaml").read_text()))


def test_guard_1_the_premium_cap_refuses_an_entry_whose_premium_is_over_it_even_under_the_price_cap() -> None:
    from quantdesk_options_clone.limits import Context, EntryRefused, check_entry

    lim = _limits()
    ctx = Context(now=sc.at("10:30"), names_today={"SPY"})
    check_entry(1, 10.0, ctx, lim, sc.OCC, "SPY")  # 1 x 10.00 x 100 = 1000: under both caps
    with pytest.raises(EntryRefused) as e:
        check_entry(2, 10.0, ctx, lim, sc.OCC, "SPY")  # 2 x 10.00 x 100 = 2000: over the premium cap alone
    assert e.value.code in ("limit-over-cap", "quantity")
    lim2 = _limits()
    object.__setattr__(lim2, "max_contracts", 2)
    with pytest.raises(EntryRefused) as e2:
        check_entry(2, 10.0, ctx, lim2, sc.OCC, "SPY")
    assert e2.value.code == "limit-over-cap" and e2.value.detail["max_premium"] == lim2.max_premium


def test_the_shipped_loss_stops_are_the_owners(tmp_path: Path) -> None:
    """The owner's decision of 2026-12-23: the paper desk's three stops, scaled from its 1500 contract to his 200."""
    from quantdesk_options_clone.limits import Latches

    lim = _limits()
    assert (lim.day_loss_latch, lim.week_loss_latch, lim.drawdown_latch) == (100, 300, 500)
    assert [x * 200 / 1500 for x in (750, 2250, 3750)] == [100, 300, 500]
    now = dt.datetime(2026, 12, 23, 16, 0, tzinfo=dt.UTC)
    day, tomorrow, monday = (now.date() + dt.timedelta(days=n) for n in (0, 1, 5))
    latches = Latches(tmp_path / "latches")
    assert latches.check(day, now, lim, day_pnl=-99.99, week_pnl=-99.99, from_peak=-99.99) is None
    assert latches.check(day, now, lim, day_pnl=-100.0, week_pnl=-100.0, from_peak=-100.0) == "day"
    assert latches.check(tomorrow, now, lim, day_pnl=0.0, week_pnl=-299.99, from_peak=-299.99) is None
    assert latches.check(tomorrow, now, lim, day_pnl=0.0, week_pnl=-300.0, from_peak=-300.0) == "week"
    assert latches.active(monday) is None


def test_guard_4_the_day_loss_rule_closes_a_trade_once_the_day_is_at_the_latch() -> None:
    from quantdesk_options_clone import decide

    x = decide.ExitInputs(
        now=sc.at("11:00"),
        side="call",
        fill=1.5,
        filled_at=sc.at("10:50"),
        breakeven=False,
        invalidation=95.0,
        next_level=None,
        bid=1.6,
        quote_age_s=1.0,
        bars=[],
        tape=None,
        stalled=False,
        day_pnl=-750.0,
        day_loss_latch=750.0,
        flatten=sc.at("15:10"),
    )
    assert decide.exit_reason(x, sc.cfg()) == "day-loss"
    assert decide.exit_reason(dataclasses.replace(x, day_pnl=-749.0), sc.cfg()) is None


def test_guard_5_the_entry_guard_runs_before_any_entry_intent_leaves(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:58")
    g.r.account_holds = {sc.OCC}  # the account already holds the contract: the guard refuses
    from tests.test_runner_more import entering

    entering(g)
    p = g.r.plans[0]
    assert p.state == "rejected" and g.gw.sent == []
    assert g.r.book.refused is not None and g.r.book.refused["by"] == "guard"


def test_guard_9_one_failed_bars_read_stalls_every_name_so_no_exit_waits_on_it(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.data.down = True
    bars, tapes, stalled, bars_ok = g.r.read_tape(g.clock.t)
    assert bars == {} and tapes == {} and stalled == {"SPY"} and bars_ok == {"SPY": False}


def test_guard_10_the_protect_re_rest_cap_closes_the_trade(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("missing")
    )
    g.quote(1.6)
    for _ in range(3):  # 16 s apart: past the grace, and the three attempts end inside the 60 s unprotected timer
        g.r.step()
        assert g.gw.kinds()[-1] == "protect"
        g.gw.statuses[p.protect_id] = it.IntentStatus(p.protect_id, "cancelled")  # each re-sent stop ends unfilled
        _poll(g, 16, bid=1.6)
    assert p.protect_sent == 3 and p.exit_reason == "protect-failed" and g.gw.kinds()[-1] == "flatten"
    assert (g.clock.t - dt.datetime.fromisoformat(p.unprotected_since)).total_seconds() < 60  # the cap, not the timer


# ---- the review's second pass: the fixes probed against execution-shaped records ----------------------------------------
def _not_raised(iid: str) -> it.IntentStatus:
    return it.IntentStatus(iid, "rejected", code="STOP_NOT_RAISED", codes=("STOP_NOT_RAISED",), answer="refused")


def test_c13_the_accounts_word_beats_a_protect_record_that_says_the_stop_stands(tmp_path: Path) -> None:
    """execution answers every protect with STOP_NOT_RAISED and keeps that record (fixture intent_protect_not_raised); the
    account still says the position is unprotected: the trade closes after 60 s all the same."""
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(filled_secs_ago=20)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("none")
    )
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, False, p.entry_id)]
    g.gw.refuse = "STOP_NOT_RAISED"
    g.quote(1.6)
    g.r.step()
    assert g.gw.kinds() == ["protect"]
    for _ in range(6):
        g.gw.statuses[p.protect_id] = _not_raised(p.protect_id)  # the protect's own record, as execution keeps it
        _poll(g, 10, bid=1.6)
    assert p.exit_reason == "protect-failed" and p.state == "exiting" and g.gw.kinds()[-1] == "flatten"


def test_c5_a_flatten_refused_again_and_again_is_one_intent_per_exit_resend_s_not_per_poll(tmp_path: Path) -> None:
    g = Rig(tmp_path, "14:46")  # past the expiry-day flatten time
    g.minute_rows("14:46")
    p = g.open_plan()
    g.gw.refuse = "PRICE_COLLAR"
    g.quote(1.5)
    g.r.step()
    assert g.gw.kinds() == ["flatten"]
    for _ in range(2):
        g.gw.statuses[p.exit_ids[-1]] = _refused(p.exit_ids[-1], "PRICE_COLLAR")
        _poll(g, 10, bid=1.5)
    assert len(g.gw.sent) == 1  # refused at once, but not re-sent every poll
    g.gw.statuses[p.exit_ids[-1]] = _refused(p.exit_ids[-1], "PRICE_COLLAR")
    _poll(g, 10, bid=1.5)
    assert g.gw.kinds() == ["flatten", "flatten"] and g.gw.sent[1]["reason_code"] == "DNE_EXPIRY"


def test_c7_the_heartbeat_starts_fresh_when_the_loop_starts_not_when_it_was_built() -> None:
    import threading

    posted = threading.Event()

    class G:
        def heartbeat(self) -> bool:
            posted.set()
            return True

    t = [0.0]
    hb = Heartbeat(cast(Any, G()), every_s=60.0, stale_after_s=120.0, monotonic=lambda: t[0])
    t[0] = 900.0  # the calendar wait and the wait for arm: far past stale_after_s since construction
    hb.start()
    try:
        assert posted.wait(5.0), "the first heartbeat was withheld: the loop had only just started"
    finally:
        hb.stop()


def test_c3_an_exit_the_gateway_refuses_without_recording_is_re_posted_and_paged_not_replaced(tmp_path: Path) -> None:
    """execution refuses an invalid intent, a wrong key or account_ref, or an id not of today before it records anything:
    the record stays absent (unknown) and every re-post is refused the same way. A new intent would carry the same
    fault, so the engine re-posts the one it has and pages after three such refusals."""
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.quote(0.9)
    g.r.step()
    assert g.gw.kinds() == ["exit"]
    g.gw.refuse = "ACCOUNT_REF_MISMATCH"  # from now on; the record stays unknown
    for _ in range(3):
        _poll(g, 10)
    assert len(p.exit_ids) == 1 and len({d["intent_id"] for d in g.gw.sent}) == 1  # the same exit, never a new one
    assert p.exit_pending_codes == ["ACCOUNT_REF_MISMATCH"] * 3
    assert any(k.startswith("options-clone:exit-failed") for k in g.pages.keys())
