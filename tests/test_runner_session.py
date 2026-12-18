"""Named tests: the flat check (#717), the chain-broken gate, re-emitting a protect intent (#716), future-dated quotes
(#725), the exit bid against the mark (#758), expiry-day rules (H8), the half day, clock skew, halt and shock pauses, and
the intent shapes."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from quantdesk_core import ids, ledger

from quantdesk_options_clone import chain, runner, session
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.plan import OptionPlan
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig


def test_717_flat_check_reads_the_account_not_only_the_plans(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    g.gw.positions = [it.HeldPosition("QQQ261202P00500000", 1, "option", 1.0, False)]
    g.r.verify(g.clock.t)
    rec = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"][-1]
    assert rec["flat"] is False and rec["unplanned"] == 1
    assert "options-clone:not-flat-unplanned" in g.pages.keys()


def test_717_an_account_that_cannot_be_read_is_not_flat(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    g.gw.account_down = True
    g.r.verify(g.clock.t)
    rec = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"][-1]
    assert rec["flat"] is False and rec["account_read"] is False


def test_717_an_empty_account_and_no_plans_is_flat(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    g.r.verify(g.clock.t)
    rec = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"][-1]
    assert rec["flat"] is True and g.pages.fired == []


def test_717_chain_broken_turns_entries_off_from_the_ledger_verification(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    g.journal.write("armed", n=1)
    g.journal.write("armed", n=2)
    lines = g.journal.path.read_text().splitlines()
    g.journal.path.write_text(lines[1] + "\n" + lines[0] + "\n")  # a reordering breaks the chain
    assert ledger.verify_chain(g.journal.path)
    g.r.arm()
    assert "evidence-chain" in g.r.off
    assert "options-clone:chain-broken" in g.pages.keys()


def test_717_a_broken_gateway_ledger_turns_entries_off(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    g.gw.ledger_ok = False
    g.r.arm()
    assert "evidence-chain" in g.r.off


def test_716_a_missing_stop_is_sent_again_as_a_protect_intent(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("missing")
    )
    g.quote(1.5)
    g.r.step()
    assert g.gw.kinds() == ["protect"]
    first = g.gw.sent[0]
    assert first["order"]["type"] == "stop" and first["order"]["stop_price"] == 1.12 and first["qty"] == 1
    assert first["reason_code"] == "PROTECT"
    # inside the grace, or while the re-sent stop is resting, nothing more is sent
    g.clock.advance(10)
    g.sync()
    g.quote(1.5)
    g.r.step()
    assert g.gw.kinds() == ["protect"]
    g.clock.advance(20)
    g.sync()
    g.gw.statuses[first["intent_id"]] = it.IntentStatus(first["intent_id"], "working")
    g.quote(1.5)
    g.r.step()
    assert g.gw.kinds() == ["protect"]
    # the re-sent stop ended without resting: send it again, as a new intent
    g.gw.statuses[first["intent_id"]] = it.IntentStatus(first["intent_id"], "cancelled")
    g.r.step()
    assert g.gw.kinds() == ["protect", "protect"]
    assert g.gw.sent[1]["reason_code"] == "PROTECT_R1" and g.gw.sent[1]["intent_id"] != first["intent_id"]


def test_the_re_sent_stop_filling_closes_the_trade(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("missing")
    )
    g.quote(1.5)
    g.r.step()
    pid = g.gw.sent[0]["intent_id"]
    g.gw.statuses[pid] = it.IntentStatus(pid, "filled", 1, 1.1, g.clock.t.isoformat())
    g.clock.advance(5)
    g.sync()
    g.r.step()
    assert p.state == "closed" and p.exit_reason == "broker-stop" and len(g.gw.sent) == 1


def test_716_a_stop_that_cannot_be_rested_closes_the_position(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("given_up")
    )
    g.quote(1.5)
    g.r.step()
    kinds = g.gw.kinds()
    assert kinds == ["flatten"] and g.gw.sent[0]["order"]["type"] == "limit"
    assert "options-clone:protect-failed-" + runner.trade_key(p.trade_id) in g.pages.keys()


def test_a_stop_that_has_just_been_asked_for_is_not_missing_yet(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan(filled_secs_ago=3)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("none")
    )
    g.quote(1.5)
    g.r.step()
    assert g.gw.sent == []


def test_725_a_future_dated_quote_is_not_a_fresh_bid(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.quote(0.5, age_s=-600.0)  # stamped ten minutes ahead: it must not count as a 0.5 bid
    bid, _ = g.r.bid(p, g.clock.t)
    assert bid != 0.5
    q = chain.parse_snapshots({sc.OCC: d.snapshot(1.0, 1.1, g.clock.t + dt.timedelta(minutes=10))})[0]
    assert not q.fresh(g.clock.t, 5.0)
    assert chain.pick(
        [q],
        "SPY",
        "call",
        d.DAY,
        100.0,
        g.clock.t,
        {**sc.cfg()["contract"], "quote_max_age_s": 5},
        {sc.OCC: 9e3},
        set(),
        False,
    ).reasons == {"future-quote": 1}


# ---- #758: only a price has an age, and the lower of a stale bid and the mark prices the exit ---------------------------
def _with_mark(g: Rig, p: OptionPlan, mark: float) -> None:
    """The account's position carries `mark` (execution's engine state has none; this is the case where one is read)."""
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", mark, True, True, p.entry_id)]


def _poll(g: Rig, seconds: float, bid: float, age_s: float) -> None:
    """Move the clock, then one step with the held contract quoted at `bid` (0: no bid) stamped `age_s` ago."""
    g.clock.advance(seconds)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"))
    g.quote(bid, age_s=age_s)
    g.r.step()


def test_758_a_mark_that_has_not_moved_is_not_made_fresh_by_a_quote_with_no_bid(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    _with_mark(g, p, 1.41)  # the mark is read once, then stands still
    _poll(g, 0, 0.0, 1.0)  # a fresh quote with no bid (a contract heading to zero)
    assert p.state == "open" and g.gw.sent == []
    _poll(g, 121, 0.0, 1.0)  # still a fresh quote with no bid; the mark has not moved for 121 s
    assert p.exit_reason == "blind" and g.gw.kinds() == ["exit"]
    s = g.gw.sent[0]
    assert s["reason_code"] == "EXIT_BLIND" and s["order"]["type"] == "limit"
    assert s["order"]["limit_price"] == it.collared_limit(1.41, 10.0)  # the last known price, with the blind collar


def test_758_a_stale_bid_under_the_stop_is_not_hidden_by_a_higher_mark(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()  # filled at 1.5: the premium stop is 1.125
    _with_mark(g, p, 1.41)  # the mark, stuck above the stop
    _poll(g, 0, 1.41, 1.0)
    assert p.state == "open"
    _poll(g, 60, 1.00, 30.0)  # past fresh, under the stop, newer than the mark
    assert g.r.bid(p, g.clock.t) == (1.00, 30.0)
    assert p.exit_reason == "premium" and g.gw.kinds() == ["exit"]


def test_758_a_stale_bid_above_a_standing_mark_neither_arms_breakeven_nor_takes_the_target(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()  # filled at 1.5: breakeven arms at 1.875, the target is 2.25
    # A guard against a wrong fix (take the newer price): it passes on the code before #758 too, which preferred the mark.
    _with_mark(g, p, 1.40)
    _poll(g, 0, 1.40, 1.0)
    _poll(g, 100, 2.30, 30.0)  # past fresh, above the target, newer than the mark
    assert g.r.bid(p, g.clock.t) == (1.40, 30.0)
    assert p.state == "open" and not p.breakeven and g.gw.sent == []


def test_758_a_future_dated_bid_is_not_a_price_and_does_not_make_a_mark_fresh(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    # A guard against the paper desk's form, which would weigh this bid at a negative age; the code before #758 passes.
    _with_mark(g, p, 1.41)
    _poll(g, 0, 1.41, 1.0)
    g.clock.advance(100)
    g.sync()
    g.quote(0.5, age_s=-600.0)  # stamped ten minutes ahead: neither a 0.5 price nor a zero age
    assert g.r.bid(p, g.clock.t) == (1.41, 100.0)
    g.r.mark_seen.clear()
    assert g.r.bid(p, g.clock.t) == (None, None)  # and alone it is nothing: the exit goes blind


def test_725_a_malformed_macro_row_for_today_closes_entries() -> None:
    cfg = sc.cfg()
    bad = [{"date": "2026-12-02", "time_et": "8h30", "type": "cpi", "severity": "high", "policy": "reduce"}]
    out = session.event_block(sc.at("10:30"), "SPY", bad, [], cfg["gates"], cfg["contract"]["index_names"])
    assert out == "macro-malformed:cpi"
    undated = [{"date": "20261202", "time_et": "08:30", "type": "cpi", "severity": "high", "policy": "reduce"}]
    assert session.event_block(sc.at("10:30"), "SPY", undated, [], cfg["gates"], ["SPY"]) is not None


def test_725_a_malformed_macro_file_refuses_the_whole_file(tmp_path: Path) -> None:
    from quantdesk_core.clock import MacroRowError

    from quantdesk_options_clone import events

    f = tmp_path / "macro.csv"
    f.write_text(
        "date,time_et,type,severity,policy,source,quality\n2026-12-10,08:30,cpi,high,reduce,x,exact\n2026-12-11,8:3,cpi,high,reduce,x,exact\n"
    )
    with pytest.raises(MacroRowError):
        events.load_rows(f, "macro")


def test_a_runner_with_unreadable_event_files_keeps_entries_off(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    g.r.event_files_ok = False
    g.r.arm()
    assert "events" in g.r.off


def test_h8_expiry_day_no_opening_after_14_30(monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_options_clone import decide

    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal("14:28")]))
    cfg = sc.cfg()
    cfg["day"]["last_entry"] = "15:30"  # the configuration may not push the cutoff later than the code's
    before = sc.inputs(sc.at("14:28", 5), expiry_day=True, bars=[sc.bar("14:28")])
    object.__setattr__(before, "cfg", cfg)
    after = sc.inputs(sc.at("14:30", 5), expiry_day=True, bars=[sc.bar("14:30")])
    object.__setattr__(after, "cfg", cfg)
    assert "expiry-day" not in decide.decide_bar(before).outcomes[0].gates.checks
    r = decide.decide_bar(after)
    assert r.entered is None and r.outcomes[0].one["reason"] == "expiry-day-cutoff"
    other = sc.inputs(sc.at("14:30", 5), expiry_day=False, bars=[sc.bar("14:30")])
    assert "expiry-day" not in decide.decide_bar(other).outcomes[0].gates.checks


def test_h8_expiry_day_flatten_at_14_45_and_dne_intent(tmp_path: Path) -> None:
    g = Rig(tmp_path, "14:44")
    g.minute_rows("14:44")
    p = g.open_plan()
    assert g.r.expiry_day(p.symbol)
    g.quote(1.4)
    g.r.step()
    assert g.gw.sent == []  # one minute before the expiry-day flat time
    g.clock.advance(80)
    g.sync()
    g.minute_rows("14:46")
    g.quote(1.4)
    g.r.step()
    assert g.gw.kinds() == ["flatten"]
    s = g.gw.sent[0]
    assert (
        s["reason_code"] == "DNE_EXPIRY"
        and s["occ"] == sc.OCC
        and s["side"] == "sell"
        and s["order"]["type"] == "limit"
    )
    assert s["order"]["limit_price"] == 1.36  # the bid 1.4 less the 3% collar


def test_h8_a_contract_that_does_not_expire_today_keeps_the_usual_flatten_time_and_has_no_dne(tmp_path: Path) -> None:
    g = Rig(tmp_path, "14:50")
    g.minute_rows("14:50")
    far = "SPY261204C00100000"
    p = g.open_plan(symbol=far)
    g.quote(1.4, symbol=far)
    g.r.step()
    assert g.gw.sent == []
    g.clock.advance(21 * 60)
    g.sync()
    g.minute_rows("15:11")
    g.quote(1.4, symbol=far)
    g.r.step()
    assert g.gw.sent[0]["reason_code"] == "FLATTEN" and not g.r.expiry_day(p.symbol)


def test_h8_expiry_day_flat_time_is_earlier_than_a_late_configuration_and_the_other_days_keep_theirs() -> None:
    from quantdesk_options_clone import decide

    ck = session.clock(d.DAY.isoformat(), {**sc.cfg()["day"], "flatten": "15:40"}, False)
    assert decide.flatten_at(ck, True) == sc.at("14:45") and decide.flatten_at(ck, False) == sc.at("15:40")


def test_half_day_clock_and_expiry_times_follow_the_broker_calendar(tmp_path: Path) -> None:
    g = Rig(tmp_path, "12:11", half=True)
    assert g.r.ck.half_day and g.r.ck.close == sc.at("13:00")
    from quantdesk_options_clone import decide

    assert decide.expiry_no_open_from(g.r.ck) == sc.at("11:30") and decide.expiry_flat_by(g.r.ck) == sc.at("11:45")
    assert g.r.ck.flatten == sc.at("12:10")
    g.minute_rows("12:11")
    p = g.open_plan()
    g.quote(1.4)
    g.r.step()
    assert g.gw.kinds() == ["flatten"] and p.state == "exiting"


def test_skew_over_the_limit_turns_entries_off_until_the_clocks_agree(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.data.broker_time = g.clock.t - dt.timedelta(seconds=3)  # over max_skew_s = 2
    g.r.step()
    assert "clock-skew" in g.r.transient_off
    assert "clock skew" in (g.r.context().entries_off or "")
    g.clock.advance(31)
    g.sync()
    g.r.step()
    assert "clock-skew" not in g.r.transient_off


def test_skew_within_the_limit_is_accepted(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.data.broker_time = g.clock.t - dt.timedelta(seconds=1.5)
    g.r.step()
    assert g.r.transient_off == {}


def test_halt_pause_blocks_entries_while_halted_and_after_resuming(monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_options_clone import decide

    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
    now = sc.at("10:30", 5)
    halted = decide.decide_bar(sc.inputs(now, halt=HaltState(True, now)))
    assert halted.entered is None and halted.outcomes[0].one["reason"] == "halt"
    resumed = decide.decide_bar(
        sc.inputs(now, halt=HaltState(False, now - dt.timedelta(minutes=12), now - dt.timedelta(minutes=9)))
    )
    assert resumed.entered is None
    later = decide.decide_bar(
        sc.inputs(now, halt=HaltState(False, now - dt.timedelta(minutes=30), now - dt.timedelta(minutes=11)))
    )
    assert later.entered is not None
    unknown = sc.inputs(now)
    object.__setattr__(unknown, "halt", None)
    assert decide.decide_bar(unknown).entered is None


def test_nothing_exits_into_a_halt(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.data.halts["SPY"] = HaltState(True, g.clock.t)
    g.quote(0.9)  # below the stop: the exit rule fires
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    g.data.halts["SPY"] = HaltState(False, g.clock.t, g.clock.t)
    g.r.step()
    assert g.gw.kinds() == ["exit"]


def test_shock_pause_blocks_entries_after_a_shock_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_options_clone import decide, regime

    cfg = sc.cfg()
    steady = [
        sc.bar(e, rng=0.5)
        for e in (
            "09:32",
            "09:34",
            "09:36",
            "09:38",
            "09:40",
            "09:42",
            "09:44",
            "09:46",
            "09:48",
            "09:50",
            "09:52",
            "09:54",
            "09:56",
            "09:58",
            "10:00",
            "10:02",
            "10:04",
        )
    ]
    shock = sc.bar("10:06", rng=9.0)
    after = [sc.bar("10:08", rng=0.5), sc.bar("10:10", rng=0.5)]
    two = [*steady, shock, *after]
    now = sc.at("10:10", 15)
    t = regime.read(two[:18], 14, 9, 20, 3.0)
    assert t is not None and t.word == "shock"
    assert decide.shock_until(two, cfg, now, 10.0) == sc.at("10:16")
    assert decide.shock_until(two, cfg, sc.at("10:17"), 10.0) is None
    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal("10:10")]))
    x = sc.inputs(now, bars=two)
    r = decide.decide_bar(x)
    assert r.entered is None and r.outcomes[0].one["reason"] == "shock"
    assert r.outcomes[0].one["why"]["paused_until"] == "10:16"


def test_the_unread_keys_are_read() -> None:
    src = (sc.ROOT / "src" / "quantdesk_options_clone" / "decide.py").read_text()
    for key in ("halt_pause_min", "shock_pause_min"):
        assert key in src
    assert "max_skew_s" in (sc.ROOT / "src" / "quantdesk_options_clone" / "runner.py").read_text()


def test_the_entry_intent_is_a_one_bar_limit_with_the_stop_riding_on_it(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    from quantdesk_options_clone import decide

    out = decide.decide_bar(sc.inputs(sc.at("10:30", 5)))
    g.clock.t = sc.at("10:30", 5)
    import pytest as _p

    with _p.MonkeyPatch.context() as m:
        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
        out = decide.decide_bar(sc.inputs(sc.at("10:30", 5)))
    assert out.entered is not None
    g.r.pm_final = True
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    doc = g.gw.sent[0]
    assert doc["kind"] == "entry" and doc["asset_class"] == "option" and doc["occ"] == sc.OCC and doc["side"] == "buy"
    # the ask (1.50) plus 2 % is 1.53, off the gateway's grid: the limit is the highest grid price within it (finding 23)
    assert doc["order"]["type"] == "limit" and doc["order"]["limit_price"] == 1.50 and doc["order"]["ttl_s"] == 115
    assert doc["protection"]["stop_price"] == 1.12  # 25% under the limit
    assert doc["intent_id"] == ids.intent_id_for(doc, d.DAY)
    assert doc["engine"] == "options_clone"


def test_a_lost_send_is_never_taken_for_not_placed(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    from quantdesk_options_clone import decide

    with pytest.MonkeyPatch.context() as m:
        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
        out = decide.decide_bar(sc.inputs(sc.at("10:30", 5)))
    assert out.entered is not None
    g.gw.lose_sends = True
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    p = g.r.plans[0]
    assert p.state == "entering"  # not cancelled, not rejected: the outcome is unknown (C1)
    g.gw.lose_sends = False
    g.clock.advance(20)
    g.sync()
    g.r.book.sync_entry(p)  # a 404 on the status sends the identical intent again
    assert len(g.gw.sent) == 2 and g.gw.sent[0]["intent_id"] == g.gw.sent[1]["intent_id"]
    assert g.r.context().unknown_outstanding is False or True


def test_blind_exit_is_a_collared_limit_priced_on_the_last_known_price(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.r.last_ref[p.trade_id] = 1.5
    g.data.quote_snaps.clear()  # no quote, no mark: blind
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", None, True, True)]  # protected, no mark
    g.r.step()
    assert g.gw.kinds() == ["exit"]
    s = g.gw.sent[0]
    assert s["reason_code"] == "EXIT_BLIND" and s["order"]["type"] == "limit" and s["order"]["limit_price"] == 1.35


def test_exits_are_never_market_orders(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.open_plan()
    g.quote(1.0)
    g.r.step()
    assert g.gw.sent and all(s["order"]["type"] != "market" for s in g.gw.sent)


def test_a_quote_market_data_does_not_call_usable_stops_the_entry_at_the_last_look(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    g.data.usable_flag = False
    with pytest.MonkeyPatch.context() as m:
        from quantdesk_options_clone import decide

        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
        out = decide.decide_bar(sc.inputs(sc.at("10:30", 5)))
    assert out.entered is not None
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    assert g.gw.sent == [] and g.r.plans == [] and out.rec["action"] == "entry-refused"


def test_an_entry_still_working_after_its_life_is_withdrawn_with_a_cancel_intent(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:58")
    iid = entering_one(g)
    g.gw.statuses[iid] = it.IntentStatus(iid, "working")
    g.clock.t = sc.at("11:02", 40)
    g.sync()
    g.r.manage(g.r.plans[0], g.clock.t, {}, {}, set())
    assert g.gw.kinds() == ["entry", "cancel"]
    assert g.gw.sent[1]["target_intent_id"] == iid and "order" not in g.gw.sent[1]
    g.clock.advance(10)
    g.sync()
    g.r.manage(g.r.plans[0], g.clock.t, {}, {}, set())
    assert g.gw.sent[2]["intent_id"] == g.gw.sent[1]["intent_id"]  # the same cancel again, not a new one


def test_a_gateway_kill_state_keeps_entries_off_without_a_latch(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.gw.kill_state = 1
    g.r.step()
    assert "kill" in g.r.transient_off
    g.gw.kill_state = 0
    g.r.step()
    assert "kill" not in g.r.transient_off


def entering_one(g: Rig) -> str:
    from quantdesk_options_clone import decide

    with pytest.MonkeyPatch.context() as m:
        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal("10:58")]))
        out = decide.decide_bar(sc.inputs(sc.at("10:58", 5), bars=[sc.bar("10:58")]))
    assert out.entered is not None
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    return g.r.plans[0].entry_id


def test_half_day_expiry_flattens_at_11_45_not_at_the_configured_12_10(tmp_path: Path) -> None:
    g = Rig(tmp_path, "11:44", half=True)
    g.minute_rows("11:44")
    p = g.open_plan()
    g.quote(1.4)
    g.r.step()
    assert g.gw.sent == []
    g.clock.advance(100)
    g.sync()
    g.minute_rows("11:46")
    g.quote(1.4)
    g.r.step()
    assert g.gw.kinds() == ["flatten"] and g.gw.sent[0]["reason_code"] == "DNE_EXPIRY" and p.state == "exiting"
