# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_oms.py; changes: the intent book against a recording gateway double instead of the order manager against a simulated broker, registered differences cited where a test adapts, record ids removed, broker-side tests not carried
"""The options clone's intent book, entry check and latches under fault injection. The book posts intents; the gateway
double records them and answers each intent's status as a test sets it."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.intent_book import PROTECT_GRACE_S, IntentBook
from quantdesk_options_clone.limits import Context, Latches
from quantdesk_options_clone.plan import OptionPlan, PlanStore, book
from tests import doubles as d
from tests.ported.world import CFG, DAY, LIM, YYMMDD
from tests.rig import Clock

SYM = f"SPY{YYMMDD}C00580000"
NOW = dt.datetime.combine(DAY, dt.time(11, 0), dt.UTC)


def plan(n: int = 1, limit: float = 1.00) -> OptionPlan:
    return OptionPlan(
        f"{DAY.isoformat()}-O-{n}",
        DAY.isoformat(),
        "SPY",
        SYM,
        "call",
        "retest",
        "PDH",
        580.0,
        579.6,
        581.5,
        limit,
        1.00,
        2.0,
        "10:40",
    )


# Every status carries no fill time, as intents.parse_status reads the gateway's record: the book dates a fill when it
# reads it.
class Gateway(d.FakeGateway):
    """The recording gateway, plus what the plan file held at the moment each intent left."""

    store: PlanStore | None = None
    saved_at_send: list[str] = []

    def submit(self, intent):
        if self.store is not None:
            self.saved_at_send.append(
                next((p.state for p in self.store.load_all() if intent["intent_id"] in p.sent_docs), "unsaved")
            )
        return super().submit(intent)


def make(tmp_path: Path, **ctx_kw):
    clock = Clock(NOW)
    g = Gateway(now=NOW)
    g.saved_at_send = []
    store = PlanStore(tmp_path / "plans")
    g.store = store
    state: dict = {"names_today": {"SPY"}, "account_holds": set()} | ctx_kw

    def ctx() -> Context:
        return Context(now=clock(), **state)

    b = IntentBook(g, store, LIM, ctx, clock, CFG, DAY)
    return g, b, state, clock


def filled(g, iid: str, px: float, qty: int = 1, protection: str = "resting") -> None:
    g.statuses[iid] = it.IntentStatus(iid, "filled", qty, px, None, "", it.ProtectionView(protection))


def opened(tmp_path: Path, **kw):
    g, b, state, clock = make(tmp_path, **kw)
    p = plan()
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    filled(g, p.entry_id, 1.00)
    b.sync_entry(p)
    return g, b, state, clock, p


# ---------------------------------------------------------------- entries
def test_an_entry_is_one_limit_buy_saved_before_it_is_sent(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    assert p.state == "open" and p.fill == 1.00 and p.own_qty == 1 and len(g.sent) == 1
    o = g.sent[0]
    assert (o["kind"], o["side"], o["qty"], o["order"]["type"], o["order"]["limit_price"]) == (
        "entry",
        "buy",
        1,
        "limit",
        1.00,
    )
    assert g.saved_at_send == ["entering"]  # the plan, with the intent's id, was on disk before the intent left
    assert PlanStore(tmp_path / "plans").load_all()[0].state == "open"


def test_a_lost_response_is_resolved_by_id_never_taken_for_not_placed(tmp_path):
    g, b, _, _ = make(tmp_path)
    p = plan()
    g.lose_sends = True
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    assert p.state == "entering" and any(n[1] == "submit-unknown" for n in p.notes)
    g.lose_sends = False
    filled(g, p.entry_id, 0.98)
    b.sync_entry(p)
    assert p.state == "open" and p.fill == 0.98 and len(g.sent) == 1


def test_an_entry_the_gateway_has_not_heard_of_is_posted_again_unchanged_never_cancelled(tmp_path):
    """C1: a 404 on the status is not "never placed". The paper desk cancelled such an entry; the book posts the same
    intent again, same id and terms, and the gateway answers its outcome (intent_book.sync_entry)."""
    g, b, _, _ = make(tmp_path)
    p = plan()
    g.lose_sends = True
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    g.lose_sends = False
    b.sync_entry(p)
    assert p.state == "entering" and len(g.sent) == 2 and g.sent[0] == g.sent[1]


def test_an_unfilled_entry_is_withdrawn_and_a_late_fill_is_honoured(tmp_path):
    """collared_exit: an entry still working past its life is withdrawn with a cancel intent; the gateway owns the
    order, so its end is read, not assumed."""
    g, b, _, _ = make(tmp_path)
    p = plan()
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    g.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "working")
    assert b.entry_overrun(p) is True
    assert g.kinds() == ["entry", "cancel"] and g.sent[1]["target_intent_id"] == p.entry_id
    g.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "cancelled")
    b.sync_entry(p)
    assert p.state == "cancelled"
    q = plan(2)
    b.enter(q, NOW + dt.timedelta(minutes=2), NOW)
    filled(g, q.entry_id, 1.01)  # fills while the withdrawal would be on its way
    assert b.entry_overrun(q) is False
    assert q.state == "open" and q.fill == 1.01


@pytest.mark.parametrize(
    "kw, limit, code",
    [
        ({}, 15.05, "limit-over-cap"),
        ({"names_today": {"QQQ"}}, 1.00, "not-todays-name"),
        ({"entries_off_file": True}, 1.00, "entries-off-file"),  # item 7: the engine's own switch
        ({"latched": "day"}, 1.00, "latch"),
        ({"account_holds": {SYM}}, 1.00, "already-held"),
        ({"unknown_outstanding": True}, 1.00, "outcome-unknown"),
        ({"entries_today": 5}, 1.00, "max-entries"),
        ({"attempts": {"SPY": 2}}, 1.00, "max-attempts"),
        ({"open_positions": 1}, 1.00, "open-position"),
        ({"market_open": False}, 1.00, "market-closed"),
    ],
)
def test_the_guard_refuses_an_entry_and_nothing_is_sent(tmp_path, kw, limit, code):
    g, b, _, _ = make(tmp_path, **kw)
    p = plan(limit=limit)
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    assert p.state == "rejected" and g.sent == [] and b.refused is not None and b.refused["code"] == code


# ---------------------------------------------------------------- the resting stop
def test_a_stop_the_gateway_keeps_losing_is_sent_again_a_bounded_number_of_times(tmp_path):
    """option_resting_stop: a missing stop is sent again as a protect intent at most `exits.protect_max_rerest` times;
    then the book answers protect-failed and the runner closes the position (the paper desk kept it open)."""
    g, b, _, clock, p = opened(tmp_path)
    filled(g, p.entry_id, 1.00, protection="missing")
    sent: list[str] = []
    for _ in range(CFG["exits"]["protect_max_rerest"] + 3):
        out = b.sync_open(p)
        if out:
            break
        if p.protect_id and p.protect_id not in sent:
            sent.append(p.protect_id)
            g.statuses[p.protect_id] = it.IntentStatus(p.protect_id, "cancelled")  # ended, nothing sold
        clock.advance(PROTECT_GRACE_S + 1)
    assert out == "protect-failed" and len(sent) == CFG["exits"]["protect_max_rerest"]
    assert any(n[1] == "protect-given-up" for n in p.notes) and p.state == "open"
    assert g.kinds() == ["entry", "protect", "protect", "protect"]


def test_a_stop_whose_send_never_arrived_is_rested_again(tmp_path):
    g, b, _, clock, p = opened(tmp_path)
    filled(g, p.entry_id, 1.00, protection="missing")
    g.lose_sends = True
    b.sync_open(p)
    first = p.protect_id
    assert first and any(n[1] == "submit-unknown" for n in p.notes)  # outcome unknown: the id is kept for now
    g.lose_sends = False
    clock.advance(PROTECT_GRACE_S + 1)
    b.sync_open(p)  # the gateway has never heard of it, and the stop is still missing
    assert p.protect_id != first and g.kinds() == ["entry", "protect", "protect"]
    g.statuses[p.protect_id] = it.IntentStatus(p.protect_id, "working")
    clock.advance(PROTECT_GRACE_S + 1)
    b.sync_open(p)
    assert len(g.sent) == 3  # resting now: nothing more is sent


def test_a_resting_stop_that_fills_on_its_own_closes_the_trade(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    g.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.00, None, "", it.ProtectionView("filled", 1, 0.75, None)
    )
    b.sync_open(p)
    assert p.state == "closed" and p.exit_reason == "broker-stop" and p.pnl(0.03) == pytest.approx(-25.06)


# ---------------------------------------------------------------- exits
def test_the_daily_order_cap_stops_entries_but_never_an_exit(tmp_path):
    """Limits never block an exit: at the order cap the clone still sells what it holds."""
    g, b, state, _, p = opened(tmp_path)
    state["orders_today"] = LIM.max_orders_per_day
    assert b.exit_now(p, "chart", 0.80, 1, False) is False
    assert g.kinds() == ["entry", "exit"]
    xid = p.exit_ids[-1]
    g.statuses[xid] = it.IntentStatus(xid, "filled", 1, 0.80, None)
    assert b.exit_now(p, "chart", 0.80, 1, False) is True and p.state == "closed"
    q = plan(n=2)
    b.enter(q, NOW + dt.timedelta(minutes=2), NOW)
    assert q.state == "rejected" and b.refused is not None and b.refused["code"] == "max-orders"


def test_an_exit_with_a_lost_response_is_resolved_before_another_is_sent(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    g.lose_sends = True
    assert b.exit_now(p, "chart", 0.85, 1, False) is False
    first = p.exit_ids[-1]
    g.lose_sends = False
    # C1: the gateway has not heard of it: the same exit is posted again, unchanged, never a new one
    assert b.exit_now(p, "chart", 0.85, 1, False) is False
    assert [s["intent_id"] for s in g.sent[1:]] == [first, first]
    g.statuses[first] = it.IntentStatus(first, "filled", 1, 0.85, None)
    assert b.exit_now(p, "chart", 0.85, 1, False) is True and p.exit_ids == [first] and p.exit_fill == 0.85


def test_an_exit_still_working_is_read_never_replaced(tmp_path):
    """collared_exit: the paper desk cancelled a working exit and sent another; the book never replaces one that works."""
    g, b, _, clock, p = opened(tmp_path)
    assert b.exit_now(p, "chart", 0.90, 1, False) is False
    first = p.exit_ids[-1]
    g.statuses[first] = it.IntentStatus(first, "working")
    for _ in range(3):
        clock.advance(60)
        assert b.exit_now(p, "chart", 0.70, 1, False) is False
    assert p.exit_ids == [first] and g.kinds() == ["entry", "exit"]
    g.statuses[first] = it.IntentStatus(first, "filled", 1, 0.88, None)
    assert b.exit_now(p, "chart", 0.70, 1, False) is True and p.exit_fill == 0.88


def test_a_lot_taken_by_a_hand_trade_is_unresolved_and_nothing_is_sold(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    sent = len(g.sent)
    assert b.exit_now(p, "chart", 0.90, 0, False) is True  # the account holds none of it
    assert p.state == "unresolved" and len(g.sent) == sent
    assert book(p, set(), lambda *a, **k: True, 0.03)


def test_the_clone_never_sells_more_than_its_own_lots(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    assert b.exit_now(p, "time", 1.10, 3, False) is False  # the account holds three; the engine bought one
    assert g.sent[-1]["kind"] == "exit" and g.sent[-1]["qty"] == 1


# ---------------------------------------------------------------- restart
def test_a_restart_mid_entry_resumes_from_disk(tmp_path):
    g, b, _, _ = make(tmp_path)
    p = plan()
    g.lose_sends = True
    b.enter(p, NOW + dt.timedelta(minutes=2), NOW)
    g.lose_sends = False
    filled(g, p.entry_id, 1.00)
    (again,) = PlanStore(tmp_path / "plans").load_all()  # a new process reads the plan back
    b.sync_entry(again)
    assert again.state == "open" and len(g.sent) == 1


def test_a_trade_is_booked_exactly_once_and_an_unfilled_entry_never(tmp_path):
    g, b, _, _, p = opened(tmp_path)
    # a stop filling at 1.50 over a 1.00 fill cannot happen; it only keeps the paper desk's numbers (a resting target)
    g.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.00, None, "", it.ProtectionView("filled", 1, 1.50, None)
    )
    b.sync_open(p)
    rows: list[dict] = []

    def write(event: str, **kw) -> bool:
        rows.append({"event": event, **kw})
        return True

    seen: set[str] = set()
    assert book(p, seen, write, 0.03) and book(copy.deepcopy(p), seen, write, 0.03)
    assert len(rows) == 1 and rows[0]["rop"] == pytest.approx(0.4993, abs=1e-4) and rows[0]["counts"]
    q = plan(2)
    q.state = "cancelled"
    assert book(q, seen, write, 0.03) and len(rows) == 1


# ---------------------------------------------------------------- latches
def test_latches_are_durable_and_keyed(tmp_path):
    lat = Latches(tmp_path / "latches")
    mon, tue = dt.date(2026, 10, 19), dt.date(2026, 10, 20)
    assert lat.check(mon, NOW, LIM, day_pnl=-750.0, week_pnl=-750.0, from_peak=-750.0) == "day"
    assert lat.active(tue) is None  # a new session
    assert lat.check(tue, NOW, LIM, day_pnl=-50, week_pnl=-2250.0, from_peak=-2250) == "week"
    assert lat.active(dt.date(2026, 10, 26)) is None  # a new week
    assert lat.check(tue, NOW, LIM, day_pnl=0, week_pnl=0, from_peak=-3750.0) == "drawdown"
    assert lat.active(dt.date(2027, 1, 4)) == "drawdown"  # until the owner removes it
    (tmp_path / "latches" / "drawdown").unlink()
    (tmp_path / "latches" / "day").write_text("not json")
    assert lat.active(dt.date(2027, 1, 4)) == "day (unreadable latch file)"
    assert json.loads((tmp_path / "latches" / "week").read_text())["key"] == "2026-W43"
