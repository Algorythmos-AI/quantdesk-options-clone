"""Restart recovery (#673), a session after the close (#714), a closed day, the journal (H4), unknown positions (C5), the
local entries-off file, entries that end without a fill, and the intent book's lifecycle."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger
from quantdesk_core.clock import CalendarError

from quantdesk_options_clone import decide
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import PlanStore
from quantdesk_options_clone.runner import Runner, calendar_disagreements
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig


def entering(g: Rig, state: str = "unknown") -> str:
    with pytest.MonkeyPatch.context() as m:
        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal("10:58")]))
        out = decide.decide_bar(sc.inputs(sc.at("10:58", 5), bars=[sc.bar("10:58")]))
    assert out.entered is not None
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    return g.r.plans[0].entry_id


def test_673_a_restart_resumes_the_plan_and_sends_the_same_intent(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:58")
    iid = entering(g)
    first = dict(g.gw.sent[0])
    g2 = Rig(tmp_path, "10:58")  # a new process over the same state folder
    g2.gw = g.gw
    g2.r.gateway = g.gw
    g2.r.book.g = g.gw
    g2.r.arm()
    assert [p.entry_id for p in g2.r.plans] == [iid] and g2.r.plans[0].state == "entering"
    g2.clock.advance(5)
    g2.sync()
    g2.r.book.sync_entry(g2.r.plans[0])  # the gateway has not heard of it: the identical intent goes again
    assert g.gw.sent[-1]["intent_id"] == first["intent_id"] and g.gw.sent[-1]["order"] == first["order"]
    assert len({s["intent_id"] for s in g.gw.sent}) == 1


def test_673_a_fill_that_landed_while_the_engine_was_down_is_picked_up(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:59")
    iid = entering(g)
    g.gw.statuses[iid] = it.IntentStatus(
        iid, "filled", 1, 1.52, g.clock.t.isoformat(), "", it.ProtectionView("resting")
    )
    g.minute_rows("10:59")
    g.quote(1.5)
    g.r.step()
    p = g.r.plans[0]
    assert p.state == "open" and p.fill == 1.52 and p.own_qty == 1


def test_714_a_session_that_starts_after_the_close_still_reads_the_account(tmp_path: Path) -> None:
    g = Rig(tmp_path, "16:30")
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", 1.0, False)]
    assert g.r.done() is True  # past the close
    g.r.verify(g.clock.t)
    rec = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"][-1]
    assert rec["flat"] is False and rec["unplanned"] == 1 and rec["account_read"] is True


def test_a_closed_day_has_no_session_and_a_day_outside_the_calendar_is_refused(tmp_path: Path) -> None:
    cal = d.calendar()
    assert cal.session_for(dt.date(2026, 12, 25)) is None  # the holiday: closed
    with pytest.raises(CalendarError):
        cal.session_for(dt.date(2027, 6, 1))
    with pytest.raises(CalendarError):
        Runner(
            dt.date(2027, 6, 1),
            sc.cfg(),
            Rig(tmp_path).r.lim,
            d.FakeData(),
            d.FakeApi(),
            d.FakeGateway(),
            cal,
            lambda: sc.at("10:00"),
            lambda s: None,
            d.Pages(),
            Rig(tmp_path / "x").journal,
            tmp_path / "s",
        )


def test_the_levels_table_and_the_broker_calendar_must_agree(tmp_path: Path) -> None:
    assert calendar_disagreements(d.calendar(), d.DAY) == []
    rows = [
        {"date": x.isoformat(), "open": "09:30", "close": "16:00"}
        for x in [d.DAY - dt.timedelta(days=k) for k in range(0, 20)]
        if x.weekday() < 5
    ]
    from quantdesk_core.clock import Calendar

    # a calendar that calls Thanksgiving a session disagrees with the table
    cal = Calendar(rows, d.DAY - dt.timedelta(days=30), d.DAY + dt.timedelta(days=1))
    assert dt.date(2026, 11, 26) in calendar_disagreements(cal, d.DAY, span=10)
    g = Rig(tmp_path, "09:25")
    g.r.calendar = cal
    g.r.arm()
    assert "calendar" in g.r.off


def test_h4_a_journal_that_cannot_be_written_turns_entries_off_and_exits_go_on(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.journal.path.write_bytes(b'{"torn')  # a torn last line: the ledger refuses to write after it
    assert g.journal.write("probe") is False and g.journal.failed
    g.quote(0.9)
    g.r.step()
    assert "journal" in g.r.off and "journal" in (g.r.context().entries_off or "")
    assert g.gw.kinds() == ["exit"] and p.state == "exiting"


def test_c5_a_position_the_engine_did_not_open_is_never_managed_and_turns_entries_off(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    g.gw.unknown = ["QQQ261202P00500000"]
    g.gw.positions = [it.HeldPosition("QQQ261202P00500000", 1, "option", 1.0, False)]
    g.r.arm()
    assert "position-at-arm" in g.r.off and g.gw.sent == []
    assert "options-clone:flatten-required" in g.pages.keys()


def test_flatten_required_says_not_to_close_by_hand(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    g.r.critical("why")
    ((_, title, words, rank),) = g.pages.texts
    assert (title, rank) == ("Options clone: FLATTEN REQUIRED", 5)
    assert words == "why. Do not close it by hand. Call the lead; see the options clone runbook."


def test_the_local_entries_off_file_blocks_entries(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "entries_off").write_text("")
    assert g.r.entries_off_file() and g.r.context().entries_off_file
    from quantdesk_options_clone.limits import EntryRefused, check_entry

    with pytest.raises(EntryRefused) as e:
        check_entry(1, 1.5, g.r.context(), g.r.lim, sc.OCC, "SPY")
    assert e.value.code == "entries-off-file"
    blocks, _ = g.r.blocks("SPY", g.r.names["SPY"], g.clock.t, set(), False, 0, None)
    assert "entries-off-file" in blocks


def test_a_gateway_that_is_not_armed_blocks_entries_but_not_exits(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.gw.armed = False
    p = g.open_plan()
    g.quote(0.9)
    g.r.step()
    assert "not-armed" in g.r.transient_off and p.state == "exiting"


def test_an_entry_the_gateway_refuses_is_logged_with_its_code_and_opens_nothing(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:58")
    g.gw.refuse = "OUTSIDE_BUDGET"
    entering(g)
    p = g.r.plans[0]
    assert p.state == "rejected" and g.r.book.refused == {"by": "gateway", "code": "OUTSIDE_BUDGET"}


def test_an_entry_that_ends_without_a_fill_is_cancelled_not_adopted(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:59")
    iid = entering(g)
    g.gw.statuses[iid] = it.IntentStatus(iid, "expired", 0)
    g.r.book.sync_entry(g.r.plans[0])
    assert g.r.plans[0].state == "cancelled"
    g2 = Rig(tmp_path / "b", "10:59")
    j = entering(g2)
    g2.gw.statuses[j] = it.IntentStatus(
        j, "cancelled", 1, 1.5, g2.clock.t.isoformat()
    )  # a partial fill, remainder cancelled
    g2.r.book.sync_entry(g2.r.plans[0])
    assert g2.r.plans[0].state == "open" and g2.r.plans[0].own_qty == 1


def _exit_started(tmp_path: Path) -> tuple[Rig, Any]:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.quote(0.9)
    g.r.step()
    assert len(g.gw.sent) == 1
    return g, p


def _poll(g: Rig, seconds: float = 10, bid: float = 0.9) -> None:
    g.clock.advance(seconds)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"))
    g.quote(bid)
    g.r.step()


def test_a_working_exit_is_never_replaced_and_a_stuck_one_is_paged(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "working")
    for _ in range(4):
        _poll(g, 100)
    assert len(g.gw.sent) == 1  # 400 s later and still the one exit: never a wider one every 30 s
    assert any(k.startswith("options-clone:exit-failed") for k in g.pages.keys())


def test_an_exit_accepted_with_flat_false_is_posted_again_unchanged(tmp_path: Path) -> None:
    """T1: the gateway never tries it again by itself. The same exit, never a wider one."""
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "pending", answer="accepted")  # accepted, nothing sent yet
    _poll(g, 60)
    _poll(g, 60)
    assert p.exit_ids == [xid] and len(g.gw.sent) == 3 and all(x == g.gw.sent[0] for x in g.gw.sent)


def test_an_exit_that_ended_unfilled_is_replaced_one_collar_wider(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    first = g.gw.sent[0]["order"]["limit_price"]
    g.gw.statuses[xid] = it.IntentStatus(xid, "cancelled")
    _poll(g, 10, bid=0.9)
    assert len(g.gw.sent) == 1  # no sooner than exits.exit_resend_s after the last one went out
    _poll(g, 20, bid=0.9)
    assert len(g.gw.sent) == 2 and g.gw.sent[1]["reason_code"].endswith("_R1")
    assert g.gw.sent[1]["order"]["limit_price"] < first


def test_a_partial_exit_is_credited_once_and_the_rest_goes_out_again(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    p.own_qty = 3
    g.gw.positions = [it.HeldPosition(sc.OCC, 3, "option", 0.9, True)]
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "working", 1, 0.9)
    _poll(g)
    _poll(g)
    assert p.own_qty == 2  # the one lot is taken off once, not on every poll
    g.gw.statuses[xid] = it.IntentStatus(xid, "filled", 1, 0.9)  # the exit ended with one lot sold
    _poll(g)
    assert p.own_qty == 2 and len(g.gw.sent) == 2 and g.gw.sent[1]["qty"] == 2


def test_a_passing_refusal_of_an_exit_is_run_again_by_posting_the_same_intent(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(
        xid, "rejected", code="BROKER_UNREADABLE", codes=("BROKER_UNREADABLE",), answer="refused"
    )
    _poll(g)
    assert len(g.gw.sent) == 2 and g.gw.sent[1]["intent_id"] == xid and g.gw.sent[1]["order"] == g.gw.sent[0]["order"]
    g.gw.statuses[xid] = it.IntentStatus(
        xid, "rejected", code="LEASE_NOT_HELD", codes=("LEASE_NOT_HELD",), answer="refused"
    )
    _poll(g)
    assert len(g.gw.sent) == 3 and g.gw.sent[2]["intent_id"] == xid


def test_a_refused_exit_with_no_trade_and_an_empty_account_is_unresolved_not_resent(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "rejected", code="NO_TRADE", codes=("NO_TRADE",), answer="refused")
    g.gw.positions = []
    _poll(g)
    assert p.state == "unresolved" and len(g.gw.sent) == 1


def test_an_entry_with_an_unknown_outcome_is_reposted_inside_its_time_to_live_and_never_replaced(
    tmp_path: Path,
) -> None:
    g = Rig(tmp_path, "10:58")
    iid = entering(g)
    first = dict(g.gw.sent[0])
    for _ in range(3):  # 401 REPLAYED or 503 OUTCOME_UNKNOWN: the gateway answers the same intent's outcome later
        g.clock.advance(25)  # the third 43 s before its end: none goes out in the last 30 s
        g.sync()
        g.r.book.sync_entry(g.r.plans[0])
    assert [s["intent_id"] for s in g.gw.sent] == [iid] * 4 and g.gw.sent[-1]["order"] == first["order"]
    assert len(g.r.plans) == 1
    g.gw.refuse = "KILL_1"  # the re-post learns it was refused: the same codes again
    g.r.book.sync_entry(g.r.plans[0])
    assert g.r.plans[0].state == "rejected"


def test_a_protect_at_the_stops_level_is_not_a_new_stop_and_a_deferred_one_is_never_reposted(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("missing")
    )
    g.gw.refuse = "STOP_NOT_RAISED"
    g.quote(1.7)
    g.r.step()
    assert len(g.gw.sent) == 1 and p.protect_sent == 0  # same level: not counted as an attempt
    g.gw.refuse = "STOP_MOVE_DEFERRED"
    _poll(g, 30, bid=1.7)
    assert len(g.gw.sent) == 2 and p.protect_deferred
    for _ in range(3):
        _poll(g, 60, bid=1.7)
    assert len(g.gw.sent) == 2  # never posted again


def test_a_pause_that_ends_by_itself_keeps_entries_off_without_a_disarm(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.gw.entries_off_codes = ("ENTITLEMENT_LOST",)
    g.r.step()
    assert "entries paused" in (g.r.context().entries_off or "")
    g.gw.entries_off_codes = ()
    g.r.step()
    assert "gateway-pause" not in g.r.transient_off


def test_a_filled_exit_closes_and_books_the_trade_once(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.quote(0.9)
    g.r.step()
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "filled", 1, 0.88, g.clock.t.isoformat())
    g.clock.advance(10)
    g.sync()
    g.r.step()
    g.r.step()
    assert p.state == "closed" and p.exit_fill == 0.88
    booked = [x for x in ledger.read(g.journal.path) if x["event"] == "trade_closed"]
    assert len(booked) == 1 and booked[0]["pnl"] < 0
    assert PlanStore(tmp_path / "state" / "plans").load_all()[0].state == "closed"


def test_the_resting_stop_filling_closes_the_trade_as_a_broker_stop(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("filled", 1, 1.1, g.clock.t.isoformat())
    )
    g.quote(1.1)
    g.r.step()
    assert p.state == "closed" and p.exit_reason == "broker-stop" and g.gw.sent == []


def test_a_close_the_gateway_made_itself_closes_and_books_the_trade(tmp_path: Path) -> None:
    """The gateway flattens on its own at the expiry cut-off, at the session's end and on a kill. The entry then reads
    closed with a filled flatten leg and no stop: the trade is over, at that leg's price. Nothing is sent for it: no
    stop for a trade that no longer exists, no exit, and it is not a lot taken by hand."""
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, p.filled_at, gateway_close=(1, 1.2))
    g.clock.advance(600)  # long past the grace in which a missing stop is tolerated
    g.quote(1.2)
    g.r.step()
    assert p.state == "closed" and p.exit_reason == "flatten" and p.exit_fill == 1.2 and p.own_qty == 0
    assert g.gw.sent == []
    assert any("closed-by-gateway" in n for n in p.notes)
    booked = [x for x in ledger.read(g.journal.path) if x["event"] == "trade_closed"]
    assert len(booked) == 1 and booked[0]["pnl"] < 0
    assert not any("lot-taken-by-hand" in k or "protect-failed" in k for k in g.pages.keys())


def test_the_journal_is_created_once_by_an_explicit_init_and_never_by_a_write(tmp_path: Path) -> None:
    from quantdesk_core.errors import FailClosedError

    from quantdesk_options_clone.journal import Journal
    from quantdesk_options_clone.session_job import init_journal, run

    j = Journal(tmp_path / "journal" / "options_clone.jsonl")
    assert j.write("armed") is False and j.failed and not j.exists()  # a write never creates it
    assert init_journal(tmp_path) == 0 and j.exists()
    assert init_journal(tmp_path) == 1  # a second init is refused: a journal is never silently restarted
    assert j.write("armed") is True and ledger.verify_chain(j.path) == []
    empty = Journal(tmp_path / "x" / "options_clone.jsonl")
    empty.path.parent.mkdir()
    empty.path.write_bytes(b"")
    with pytest.raises(FailClosedError):
        empty.init()
    assert (
        run(
            sc.ROOT / "config" / "options_clone.yaml",
            sc.ROOT / "config" / "risk.yaml",
            tmp_path / "none",
            sc.ROOT / "config",
        )
        == 2
    )


def test_an_intent_dated_another_day_is_never_posted() -> None:
    import datetime as dt2

    from tests.test_clients import entry, gw

    g = gw(lambda r: __import__("httpx").Response(202, json={"status": "accepted", "codes": []}))
    assert g.submit(entry()).status == "accepted"
    g._today = lambda: dt2.date(2026, 12, 3)
    with pytest.raises(Exception, match="ID_DATE_MISMATCH"):
        g.submit(entry())
