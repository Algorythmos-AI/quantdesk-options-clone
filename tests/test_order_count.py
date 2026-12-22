# Ported from trading-lab-research@f1fb813e tests/unit/test_options_clone_oms.py; changes: the order-count tests and the restart test of tests/unit/test_options_clone_session.py rewritten for intents posted to the gateway (its refusal codes decide what was sent), plus the session-long bounds on posting
"""The day's order count (`max_orders_per_day`): an intent refused before any order of it leaves is not counted, one the
broker refused or that may have gone out still is, and refusing every intent for a whole session cannot make the engine
post without bound. A restart keeps the fill-over-cap latch."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone import intent_book as ib
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.limits import EntryRefused, check_entry
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig

NEW_YORK = sc.at("10:00").tzinfo


@dataclasses.dataclass
class RefusingGateway(d.FakeGateway):
    """Refuses every intent with `codes` and records each as refused, as the real gateway's record reads."""

    codes: tuple[str, ...] = ("QUOTE_STALE",)
    by_kind: dict[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)  # other codes for some kinds

    def submit(self, intent: Mapping[str, Any]) -> it.Ack:
        self.sent.append(dict(intent))
        iid = str(intent["intent_id"])
        codes = self.by_kind.get(str(intent["kind"]), self.codes)
        first = codes[0] if codes else ""
        self.statuses[iid] = it.IntentStatus(iid, "rejected", code=first, codes=codes, answer="refused")
        return it.Ack("refused", iid, first, codes)


def _use(g: Rig, gw: d.FakeGateway) -> None:
    g.gw = gw
    g.r.gateway = gw
    g.r.book.g = gw


def _send_entry(g: Rig, bar_end: str, ask: float = 1.50) -> OptionPlan:
    """One decided entry on the bar ending `bar_end`, sent through the runner as `entries` sends it."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal(bar_end)]))
        out = decide.decide_bar(sc.inputs(sc.at(bar_end, 5), bars=[sc.bar(bar_end)], ask=ask))
    assert out.entered is not None, out.rec
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    return g.r.plans[-1]


# ---- what the gateway's codes say about whether anything left ------------------------------------------------------------
@pytest.mark.parametrize(
    ("kind", "codes", "before"),
    [
        ("entry", ("QUOTE_STALE",), True),
        ("entry", ("KILL_2", "LATCH_DAY", "SIZE_ZERO"), True),
        ("entry", ("LATCH_UNPROTECTED",), True),  # a standing latch: on until the owner removes it
        ("entry", ("LATCH_STOP_SLIPPAGE",), True),
        ("entry", ("ENTITLEMENT_LOST", "BROKER_CLOCK_STALE"), True),  # the gateway's own pauses
        ("entry", ("INTENT_INVALID",), True),
        ("entry", ("LEASE_NOT_HELD",), True),
        ("entry", ("JOURNAL_FAILURE",), False),  # also the code of a journal error after the send
        ("entry", ("LEASE_FENCED",), False),
        ("entry", ("BROKER_REJECTED_403", "BROKER_REJECTED_ENTRY", "BROKER_REJECTED_ENTRY_FUNDS"), False),
        ("entry", ("NOT_PLACED",), False),  # sent, then found absent
        ("entry", ("SEND_FAILED",), False),  # an error around the send: it may have gone out
        ("entry", ("DUPLICATE_TERMS_DIFFER",), False),  # also a leg reason after the broker answered
        ("entry", ("OUTCOME_UNKNOWN",), False),  # in doubt: counted
        ("entry", ("ENTRY_STOP_AT_BID",), True),  # execution G-D5, refused by the guard before any send
        ("entry", ("QUOTE_STALE", "SOMETHING_NEW"), False),  # one code not known: counted
        ("entry", (), False),  # a refusal without a code: counted
        ("entry", ("NO_TRADE",), False),  # not an entry's refusal
        ("exit", ("NO_TRADE",), True),
        ("exit", ("BROKER_UNREADABLE",), False),  # passing: the same id is run again on its re-post
        ("exit", ("LEASE_FENCED",), False),  # checked after a do-not-exercise instruction may have gone out
        ("exit", ("EXIT_FAILED",), False),
        ("exit", ("PRICE_COLLAR",), False),  # never an exit's refusal: counted
        ("flatten", ("NO_TRADE",), True),
        ("protect", ("STOP_NOT_RAISED",), True),
        ("protect", ("NOT_OPEN",), True),
        ("protect", ("STOP_MOVE_DEFERRED",), False),  # remembered and sent later
        ("protect", ("STOP_MOVE_REFUSED",), False),  # the broker refused the new stop
        ("cancel", ("NO_WORKING_ENTRY",), False),
    ],
)
def test_only_a_refusal_the_gateway_gives_before_sending_is_taken_as_nothing_sent(
    kind: str, codes: tuple[str, ...], before: bool
) -> None:
    assert it.refused_before_send(kind, codes) is before


# ---- entries ------------------------------------------------------------------------------------------------------------
def test_an_entry_the_gateway_refuses_before_sending_is_not_an_order_and_a_restart_counts_it_the_same(
    tmp_path: Path,
) -> None:
    g = Rig(tmp_path, "10:30")
    _use(g, RefusingGateway(codes=("QUOTE_STALE",)))
    p = _send_entry(g, "10:30")
    assert g.r.context().orders_today == 0
    assert p.state == "rejected" and len(g.gw.sent) == 1 and (p.seq, p.held_back) == (1, 1)
    (back,) = PlanStore(g.r.store.root).load_all()
    assert back.seq - back.held_back == 0  # saved: a restart counts it the same way


@pytest.mark.parametrize("latch", ["LATCH_UNPROTECTED", "LATCH_STOP_SLIPPAGE"])
def test_entries_refused_under_a_standing_latch_leave_the_cap_whole_for_when_the_owner_clears_it(
    tmp_path: Path, latch: str
) -> None:
    """A standing latch stays on until the owner removes its file, so every entry it refuses must stay uncounted:
    otherwise the day's cap is used up while it is on and entries stay off after the owner clears it."""
    g = Rig(tmp_path, "10:30")
    _use(g, RefusingGateway(codes=(latch,)))
    cap = g.r.lim.max_orders_per_day
    minutes = int(g.r.cfg["bars"]["minutes"])
    for _ in range(cap + 1):  # one entry per bar, each refused by the latch
        _send_entry(g, _bar_end(g.clock.t, minutes))
        g.clock.advance(minutes * 60)
    assert len(g.gw.sent) == cap + 1 and all(p.state == "rejected" for p in g.r.plans)
    assert g.r.context().orders_today == 0
    try:  # the latch cleared: the cap is not what stops the next entry
        check_entry(1, 1.5, g.r.context(), g.r.lim, sc.OCC, "SPY")
    except EntryRefused as e:
        assert e.code != "max-orders", e


def test_an_entry_the_broker_refused_still_counts(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    _use(g, RefusingGateway(codes=("BROKER_REJECTED_422", "BROKER_REJECTED_ENTRY", "BROKER_REJECTED_ENTRY_422")))
    p = _send_entry(g, "10:30")
    assert p.state == "rejected" and (p.seq, p.held_back) == (1, 0)
    assert g.r.context().orders_today == 1


def test_an_entry_whose_outcome_was_unknown_stays_counted_when_its_re_post_is_refused(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    g.gw.lose_sends = True
    p = _send_entry(g, "10:30")
    assert p.state == "entering" and (p.seq, p.held_back) == (1, 0)
    _use(g, RefusingGateway(codes=("QUOTE_STALE",)))  # whatever the re-post says, the first send may have gone out
    g.gw.statuses.clear()
    g.r.book.sync_entry(p)
    assert p.state == "rejected" and (p.seq, p.held_back) == (1, 0) and g.r.context().orders_today == 1


def _plan(g: Rig, n: int, limit: float, ask: float) -> OptionPlan:
    d0 = g.day.isoformat()
    return OptionPlan(
        f"{d0}-O-{n}", d0, "SPY", sc.OCC, "call", "retest", "PDH", 99.5, 95.0, None, limit, ask, 1.0, "10:30"
    )


def test_an_entry_the_engine_refuses_itself_is_never_posted_and_never_counted(tmp_path: Path) -> None:
    g = Rig(tmp_path, "10:30")
    until = g.clock.t + dt.timedelta(minutes=1)
    refused: list[str] = []
    for n, (limit, ask) in enumerate([(0.15, 0.15), (14.90, 14.93), (1.50, 1.50)], 1):
        if n == 3:
            g.r.off["test"] = "entries off"  # check_entry refuses it
        p = _plan(g, n, limit, ask)
        g.r.plans.append(p)
        g.r.book.enter(p, until, g.clock.t)
        assert p.state == "rejected" and p.seq == 0
        refused.append(str((g.r.book.refused or {}).get("code")))
    assert refused == ["stop-not-below-limit", "limit-below-ask", "entries-off"]
    assert g.gw.sent == [] and g.r.context().orders_today == 0


def test_a_plan_saved_before_the_count_existed_loads_with_nothing_held_back(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.seq = 2
    g.r.store.save(p)
    path = g.r.store.path(p.trade_id)
    raw = json.loads(path.read_text())
    raw.pop("held_back")
    path.write_text(json.dumps(raw))
    (back,) = g.r.store.load_all()
    assert (back.seq, back.held_back) == (2, 0)


# ---- exits -------------------------------------------------------------------------------------------------------------
def test_an_exit_the_gateway_refuses_before_sending_is_not_counted_and_one_that_failed_is(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()  # seq 1: its entry
    gw = RefusingGateway(codes=("NO_TRADE",), positions=list(g.gw.positions), statuses=dict(g.gw.statuses))
    _use(g, gw)
    g.r.exit(p, "premium", g.clock.t, 0.9)
    assert g.gw.kinds() == ["exit"] and (p.seq, p.held_back) == (2, 1) and g.r.context().orders_today == 1
    gw.codes = ("EXIT_FAILED",)
    g.clock.advance(float(g.r.cfg["exits"]["exit_resend_s"]) + 1)
    g.sync()
    g.r.exit(p, "premium", g.clock.t, 0.9)
    assert g.gw.kinds() == ["exit", "exit"] and (p.seq, p.held_back) == (3, 1) and g.r.context().orders_today == 2


# ---- a gateway that refuses everything all session: nothing is posted without bound ---------------------------------------
def _bar_end(now: dt.datetime, minutes: int) -> str:
    t = now.astimezone(NEW_YORK)
    m = (t.hour * 60 + t.minute) // minutes * minutes
    return f"{m // 60:02d}:{m % 60:02d}"


def test_entries_refused_before_sending_all_session_are_one_per_name_and_bar_and_never_use_the_order_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every finished bar decides to enter and the gateway refuses every entry before it leaves. Uncounted, the refusals
    do not close entries at `max_orders_per_day`; what bounds the posting is one entry per name per finished bar (the
    runner judges a bar once, `Name.last_bar`, and never acts twice on one signal), however often it polls."""
    g = Rig(tmp_path, "10:00")
    _use(g, RefusingGateway(codes=("QUOTE_STALE",)))
    minutes = int(g.r.cfg["bars"]["minutes"])
    monkeypatch.setattr(decide, "find_signals", lambda two, *a, **k: ([], [sc.signal(two[-1].end.strftime("%H:%M"))]))
    g.r.names["SPY"].oi = {sc.OCC: 5000.0}
    g.r.names["SPY"].marks = list(sc.inputs().marks)
    g.r.halts["SPY"] = HaltState(False)
    bars_seen: set[str] = set()
    while g.clock.t <= g.r.ck.last_entry:
        g.sync()
        end = _bar_end(g.clock.t, minutes)
        bars_seen.add(end)
        snap = d.snapshot(1.46, 1.50, g.clock.t - dt.timedelta(seconds=1))
        snap["impliedVolatility"] = 0.5
        g.data.snapshots = {sc.OCC: snap}
        g.r.entries(g.clock.t, {"SPY": [sc.bar(end)]}, {"SPY": sc.tape()}, set(), 0, None, False, False, None)
        g.clock.advance(10)  # a poll every 10 s: many polls per bar
    entries = [x for x in g.gw.sent if x["kind"] == "entry"]
    cap = g.r.lim.max_orders_per_day
    bars_entered = [q.signal_bar for q in g.r.plans]
    assert len(entries) == len({x["intent_id"] for x in entries}) == len(bars_entered)  # each posted once, never again
    assert len(set(bars_entered)) == len(bars_entered) and len(entries) <= len(bars_seen)  # at most one per bar
    assert len(entries) > cap  # the refusals did not close entries at the cap ...
    assert g.r.context().orders_today == 0  # ... because none of them is counted
    names, window_min = len(g.r.names), (g.r.ck.last_entry - g.r.ck.first_entry).total_seconds() / 60
    assert len(entries) <= names * (window_min // minutes + 1)  # the session's worst case, from the config
    with pytest.raises(EntryRefused) as e:  # the cap still holds for orders that were sent
        ctx = g.r.context()
        ctx.orders_today = cap
        check_entry(1, 1.5, ctx, g.r.lim, sc.OCC, "SPY")
    assert e.value.code == "max-orders"


def test_exits_refused_all_session_go_out_once_per_resend_interval_and_never_use_the_order_cap(tmp_path: Path) -> None:
    """An open position whose every exit the gateway refuses before sending, polled every 15 s until after the session's
    flatten: one new exit per `exits.exit_resend_s` (the forced flatten once at once), none counted."""
    g = Rig(tmp_path, "11:00")
    p = g.open_plan()
    _use(g, RefusingGateway(codes=("NO_TRADE",), positions=list(g.gw.positions), statuses=dict(g.gw.statuses)))
    start, end = g.clock.t, sc.at("15:15")
    while g.clock.t < end:
        g.clock.advance(15)
        g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.quote(0.9)  # under the stop: the premium exit, then the flatten at its deadline
        g.r.step()
    sells = [x for x in g.gw.sent if x["kind"] in ("exit", "flatten")]
    every = float(g.r.cfg["exits"]["exit_resend_s"])
    assert sells and p.state == "exiting"
    assert len(sells) <= (end - start).total_seconds() // every + 2
    assert [x for x in g.gw.sent if x["kind"] in ("entry", "protect")] == []
    assert (p.seq - p.held_back, g.r.context().orders_today) == (1, 1)  # only its entry counts


@pytest.mark.parametrize("codes", [("NO_TRADE",), ("STOP_NOT_RAISED",)])
def test_protects_refused_all_session_stop_at_their_limit_then_the_position_is_flattened_at_the_resend_pace(
    tmp_path: Path, codes: tuple[str, ...]
) -> None:
    """The entry's stop is missing and the account reports the position unprotected; the gateway refuses every intent
    before sending. Protects stop at `exits.protect_max_rerest` (a refusal saying the stop stands is not an attempt, so
    there the account's 60 s without a stop ends it), then the position is flattened, one intent per resend interval."""
    g = Rig(tmp_path, "11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = dataclasses.replace(g.gw.statuses[p.entry_id], protection=it.ProtectionView("missing"))
    g.gw.positions = [dataclasses.replace(x, protected=False) for x in g.gw.positions]
    gw = RefusingGateway(codes=("NO_TRADE",), by_kind={"protect": codes})
    _use(g, dataclasses.replace(gw, positions=list(g.gw.positions), statuses=dict(g.gw.statuses)))
    start, end = g.clock.t, sc.at("15:15")
    while g.clock.t < end:
        g.clock.advance(15)
        g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.quote(1.5)  # no exit rule fires: only the missing stop closes the trade
        g.r.step()
    protects = [x for x in g.gw.sent if x["kind"] == "protect"]
    sells = [x for x in g.gw.sent if x["kind"] in ("exit", "flatten")]
    rerest = int(g.r.cfg["exits"]["protect_max_rerest"])
    by_timer = int(ib.PROTECT_UNPROTECTED_MAX_S // ib.PROTECT_GRACE_S) + 1
    assert 0 < len(protects) <= max(rerest, by_timer) and p.exit_reason == "protect-failed"
    assert sells and sells[0]["kind"] == "flatten"  # the forced close first
    assert len(sells) <= (end - start).total_seconds() // float(g.r.cfg["exits"]["exit_resend_s"]) + 2
    assert g.r.context().orders_today == 1  # only its entry counts


# ---- a restart keeps the fill-over-cap latch --------------------------------------------------------------------------------
def _restart(tmp_path: Path, g: Rig) -> Rig:
    g2 = Rig(tmp_path)  # a new process over the same state folder
    _use(g2, g.gw)
    g2.r.arm()
    return g2


def test_a_restart_after_a_fill_over_the_premium_cap_keeps_entries_off(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    cap = float(g.r.cfg["contract"]["max_ask"])
    g.r.store.save(g.open_plan(fill=cap + 0.10))
    g2 = _restart(tmp_path, g)
    assert g2.r.off.get("fill-over-cap") == "a fill above the premium cap"


@pytest.mark.parametrize("over_cap_yesterday", [False, True])
def test_a_restart_after_a_fill_within_the_cap_or_one_over_it_on_another_day_does_not_latch(
    tmp_path: Path, over_cap_yesterday: bool
) -> None:
    g = Rig(tmp_path)
    cap = float(g.r.cfg["contract"]["max_ask"])
    p = g.open_plan(fill=cap + 0.10 if over_cap_yesterday else cap)
    if over_cap_yesterday:
        p.date = (g.day - dt.timedelta(days=1)).isoformat()
        p.trade_id = f"{p.date}-O-1"
        p.state = "closed"
    g.r.store.save(p)
    g2 = _restart(tmp_path, g)
    assert "fill-over-cap" not in g2.r.off


def test_no_code_that_may_follow_a_send_is_ever_listed_as_refused_before_send() -> None:
    """The invariant behind the count: a code the gateway can give after a broker call, or that it runs again on a
    re-post, must never be read as "nothing was sent". One such code in the list would let real orders escape
    `max_orders_per_day`."""
    never = {"JOURNAL_FAILURE", "SEND_FAILED", "NOT_PLACED", "OUTCOME_UNKNOWN", "DUPLICATE_TERMS_DIFFER", "RATE_BUDGET"}
    for kind, codes in it.REFUSED_BEFORE_SEND.items():
        assert not codes & never, kind
        assert not any(c.startswith(("BROKER_REJECTED", "STOP_MOVE_")) for c in codes), kind
    for kind in ("protect", "exit", "flatten"):  # the gateway runs these again when the same intent is re-posted
        codes = it.REFUSED_BEFORE_SEND[kind]
        assert not codes & {"BROKER_UNREADABLE", "EXIT_FAILED"}, kind
        assert not any(c.startswith("LEASE_") for c in codes), kind
