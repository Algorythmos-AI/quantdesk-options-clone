"""T1, the engine's half (24 Dec 2026 review): an exit the gateway could not send yet.

The engine is the one that posts it again: the same intent, so the same id and the same limit. A forced close (flatten,
day loss, a stop that cannot rest, an operational exit) takes its place, once, and never widens the collar for an exit
that sent nothing. What the old exit may still sell is credited to the trade before anything else is concluded.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.limits import EntryRefused, Limits, check_entry
from tests import scenario as sc
from tests.rig import Rig
from tests.test_runner_more import _exit_started, _poll, entering

HELD = {
    "pending": ("pending", ()),
    "refused-for-a-passing-reason": ("rejected", ("EXIT_FAILED",)),
    "refused-for-the-lease": ("rejected", ("LEASE_NOT_HELD",)),
}


def _held(tmp_path: Path, how: str = "pending", qty: int = 1) -> tuple[Any, Any, str]:
    g, p = _exit_started(tmp_path)
    p.own_qty = qty
    xid = p.exit_ids[-1]
    _says(g, xid, *HELD[how])
    return g, p, xid


def _says(g: Any, xid: str, state: str, codes: tuple[str, ...] = (), qty: int = 0, px: float | None = None) -> None:
    g.gw.statuses[xid] = it.IntentStatus(xid, state, qty, px, None, codes[0] if codes else "", codes=codes)


def _ask(g: Any, p: Any, reason: str, held: int | None = 1, bid: float = 0.9) -> bool:
    g.clock.advance(10)
    return bool(g.r.book.exit_now(p, reason, bid, held, False))


@pytest.mark.parametrize("reason", ["flatten", "day-loss", "protect-failed", "operational"])
@pytest.mark.parametrize("how", list(HELD))
def test_t1_a_forced_close_takes_the_place_of_a_held_exit_once(tmp_path: Path, how: str, reason: str) -> None:
    g, p, xid = _held(tmp_path, how)
    first = g.gw.sent[0]
    assert not _ask(g, p, reason)
    forced = g.gw.sent[-1]
    assert forced["kind"] == "flatten" and p.exit_ids == [xid, forced["intent_id"]]
    assert forced["order"]["limit_price"] == first["order"]["limit_price"]  # nothing went out: no wider collar
    _says(g, forced["intent_id"], *HELD[how])
    for _ in range(12):
        _ask(g, p, reason, bid=0.8)
    assert len(p.exit_ids) == 2 and [x["intent_id"] for x in g.gw.sent[2:]] == [forced["intent_id"]] * 12


@pytest.mark.parametrize("how", list(HELD))
def test_t1_another_reason_never_replaces_a_held_exit(tmp_path: Path, how: str) -> None:
    g, p, xid = _held(tmp_path, how)
    for reason in ("time", "blind", "chart", "premium"):
        _ask(g, p, reason, bid=0.5)
    assert p.exit_ids == [xid] and all(x == g.gw.sent[0] for x in g.gw.sent) and len(g.gw.sent) == 5


def test_guard_t1_a_forced_close_never_replaces_an_exit_that_works(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _says(g, xid, "working")
    for _ in range(12):
        _ask(g, p, "flatten")
    assert p.exit_ids == [xid] and len(g.gw.sent) == 1


def test_guard_t1_an_exit_whose_outcome_is_unknown_is_not_replaced(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _says(g, xid, "unknown")
    for _ in range(3):
        _ask(g, p, "flatten")
    assert p.exit_ids == [xid] and {x["intent_id"] for x in g.gw.sent} == {xid}


@pytest.mark.parametrize("held", [0, None])
def test_t1_the_replaced_exit_sold_after_all_and_the_trade_closes_on_its_fill(tmp_path: Path, held: int | None) -> None:
    """A post of the old exit was still on its way: it sold. The gateway has no trade left for the forced close."""
    g, p, xid = _held(tmp_path)
    _ask(g, p, "flatten")
    _says(g, xid, "filled", (), 1, 0.88)
    _says(g, p.exit_ids[-1], "rejected", ("NO_TRADE",))
    for _ in range(4):
        if _ask(g, p, "flatten", held):
            break
    assert (p.state, p.own_qty, p.exit_fill) == ("closed", 0, 0.88) and len(p.exit_ids) == 2


def test_t1_what_the_replaced_exit_sold_is_never_sold_again(tmp_path: Path) -> None:
    """Three contracts: the old exit sold one after all, the forced close one, and one is left."""
    g, p, xid = _held(tmp_path, qty=3)
    _ask(g, p, "flatten", 3)
    _says(g, xid, "cancelled", (), 1, 0.88)
    _says(g, p.exit_ids[-1], "cancelled", (), 1, 0.87)
    for _ in range(4):
        _ask(g, p, "flatten", 1)
    assert p.own_qty == 1 and p.state == "exiting" and g.gw.sent[-1]["qty"] == 1 and len(p.exit_ids) == 3


def test_t1_the_next_exit_after_a_forced_close_that_went_out_is_one_collar_wider(tmp_path: Path) -> None:
    g, p, _ = _held(tmp_path)
    _ask(g, p, "flatten")
    first = g.gw.sent[-1]["order"]["limit_price"]
    _says(g, p.exit_ids[-1], "cancelled")
    for _ in range(4):
        _ask(g, p, "flatten")
    base = float(g.r.cfg["exits"]["collar_pct"])
    assert len(p.exit_ids) == 3
    assert (first, g.gw.sent[-1]["order"]["limit_price"]) == (
        it.collared_limit(0.9, base),
        it.collared_limit(0.9, 2 * base),
    )


def test_t1_the_replaced_exit_is_remembered_after_a_restart(tmp_path: Path) -> None:
    g, p, xid = _held(tmp_path)
    _ask(g, p, "flatten")
    (again,) = [x for x in g.r.store.load_all() if x.trade_id == p.trade_id]
    assert again.exit_unsent == [xid] and again.exit_ids == p.exit_ids and again.symbol == sc.OCC


@pytest.mark.parametrize("why", ["flatten", "day-loss"])
@pytest.mark.parametrize("how", list(HELD))
def test_t1_the_runner_gets_a_forced_close_out_past_a_held_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, why: str
) -> None:
    """Through the engine's own poll: the flatten time comes, or the day's loss limit is reached."""
    g, p, xid = _held(tmp_path, how)
    _poll(g)
    assert p.exit_ids == [xid]
    if why == "flatten":
        monkeypatch.setattr(g.r, "flatten_for", lambda _p: g.clock.t)
    else:
        monkeypatch.setattr(g.r, "pnl_view", lambda: (-10_000.0, 0.0, 0.0))
    _poll(g)
    assert [x["kind"] for x in g.gw.sent][-1] == "flatten" and len(p.exit_ids) == 2
    _says(g, p.exit_ids[-1], *HELD[how])
    for _ in range(6):
        _poll(g)
    assert len(p.exit_ids) == 2


@pytest.mark.parametrize("credited", [True, False])
def test_t1_a_plan_an_earlier_version_saved_never_credits_an_exit_twice(tmp_path: Path, credited: bool) -> None:
    """Two contracts. The earlier version kept what it had credited for the last exit only; the first one sold a lot."""
    g, p = _exit_started(tmp_path)
    p.own_qty = 2
    first = p.exit_ids[-1]
    _says(g, first, "cancelled", qty=1, px=0.88)
    _ask(g, p, "time", 2)
    for _ in range(4):  # the next exit waits `exit_resend_s`
        _ask(g, p, "time", 1)
    last = p.exit_ids[-1]
    assert p.own_qty == 1 and last != first
    if not credited:  # saved before the second exit went out: the first is the one it had credited
        p.exit_ids.pop()
    path = g.r.book.store.path(p.trade_id)
    g.r.book.store.save(p)
    raw = json.loads(path.read_text())
    for name in ("exit_unsent", "exit_credits", "exit_settled"):
        raw.pop(name, None)
    raw["exit_credited_id"], raw["exit_credited_qty"] = (last, 0) if credited else (first, 1)
    path.write_text(json.dumps(raw))
    (p,) = g.r.book.store.load_all()
    _says(g, last, "cancelled")
    for _ in range(3):
        _ask(g, p, "time", 1)
    assert (p.state, p.own_qty) == ("exiting", 1)
    _says(g, p.exit_ids[-1], "filled", qty=1, px=0.8)
    _ask(g, p, "time", 0)
    assert (p.state, p.own_qty) == ("closed", 0)


def _as_an_earlier_version_saved_it(g: Any, p: Any, credited: tuple[str, int]) -> Any:
    path = g.r.book.store.path(p.trade_id)
    g.r.book.store.save(p)
    raw = json.loads(path.read_text())
    for name in ("exit_unsent", "exit_credits", "exit_settled"):
        raw.pop(name, None)
    raw["exit_credited_id"], raw["exit_credited_qty"] = credited
    path.write_text(json.dumps(raw))
    (p,) = g.r.book.store.load_all()
    return p


def _next_exit(g: Any, p: Any, held: int) -> str:
    n = len(p.exit_ids)
    for _ in range(4):  # the next exit waits `exit_resend_s`
        _ask(g, p, "time", held)
    assert len(p.exit_ids) == n + 1
    return str(p.exit_ids[-1])


def test_t1_what_an_earlier_version_credited_stays_credited_once_a_later_exit_sells(tmp_path: Path) -> None:
    """Three contracts, one a sell. The older plan names one credited exit only, and the next one takes that place."""
    g, p = _exit_started(tmp_path)
    p.own_qty = 2
    first = p.exit_ids[-1]
    _says(g, first, "cancelled", qty=1, px=0.88)
    p = _as_an_earlier_version_saved_it(g, p, (first, 1))
    second = _next_exit(g, p, 2)
    _says(g, second, "cancelled", qty=1, px=0.86)
    for _ in range(4):
        _ask(g, p, "time", 1)
    assert (p.state, p.own_qty) == ("exiting", 1)


def test_t1_an_exit_an_earlier_version_credited_in_part_is_still_read_for_the_rest(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    p.own_qty = 3
    first = p.exit_ids[-1]
    _says(g, first, "cancelled", qty=1, px=0.88)
    _ask(g, p, "time", 3)
    second = _next_exit(g, p, 2)
    p = _as_an_earlier_version_saved_it(g, p, (first, 1))
    _says(g, first, "cancelled", qty=2, px=0.88)  # a late fill
    _says(g, second, "cancelled")
    for _ in range(4):
        _ask(g, p, "time", 1)
    assert (p.state, p.own_qty) == ("exiting", 1)


def test_t1_a_plan_this_version_saved_still_reads_every_earlier_exit(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    p.own_qty = 2
    first = p.exit_ids[-1]
    _says(g, first, "cancelled")
    second = _next_exit(g, p, 2)
    g.r.book.store.save(p)
    (p,) = g.r.book.store.load_all()
    _says(g, first, "cancelled", qty=1, px=0.88)  # a late fill
    _says(g, second, "cancelled")
    for _ in range(4):
        _ask(g, p, "time", 1)
    assert (p.state, p.own_qty) == ("exiting", 1)


# ---- an old exit or a refused entry never meets a newer trade --------------------------------------------------------
@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("how", ["sold", "gone-from-the-account"])
def test_guard_t1_an_exit_of_a_plan_that_is_over_is_never_posted_again(
    tmp_path: Path, how: str, restarted: bool
) -> None:
    """Not even when the gateway would run it, and the account holds the same contract again."""
    g, p, xid = _held(tmp_path)
    if how == "sold":
        _says(g, xid, "filled", qty=1, px=0.9)
    else:
        _says(g, xid, "rejected", ("NO_TRADE",))
    g.gw.positions = []
    _poll(g)
    assert p.state == ("closed" if how == "sold" else "unresolved")
    if restarted:
        g.r.plans = g.r.book.store.load_all()
        (p,) = g.r.plans
        assert g.r.book.reconcile_plans(g.r.plans) == []
    sent = len(g.gw.sent)
    _says(g, xid, *HELD["pending"])
    g.gw.positions = [it.HeldPosition(sc.OCC, 1, "option", 0.9, True)]
    for _ in range(6):
        _poll(g)
    for reason in ("time", "flatten", "operational"):
        _ask(g, p, reason)
    assert not [x for x in g.gw.sent[sent:] if x["kind"] in ("exit", "flatten")]


@pytest.mark.parametrize("held", [1, 0])
def test_guard_t1_no_new_trade_is_opened_while_an_exit_may_still_be_posted_again(tmp_path: Path, held: int) -> None:
    """The engine posts a held exit again also when the account shows none of its lots: the gateway then answers that
    its trade has closed. It can never meet a newer trade, because the plan still counts as the one open position."""
    g, p, xid = _held(tmp_path)
    if not held:
        g.gw.positions = []
    sent = len(g.gw.sent)
    _poll(g)
    assert [x["intent_id"] for x in g.gw.sent[sent:]] == [xid] and p.active
    shipped = Limits.from_risk(yaml.safe_load(Path("config/risk.yaml").read_text()))
    assert g.r.context().open_positions == shipped.max_open_positions == 1
    with pytest.raises(EntryRefused) as e:
        check_entry(1, 1.0, g.r.context(), shipped, "SPY261204P00500000", "SPY")  # any contract, not only this one
    assert e.value.code == "open-position"


@pytest.mark.parametrize("code", ["JOURNAL_FAILURE", "QUOTE_STALE", "DISARMED_OWNER"])
def test_guard_t1_a_refused_entry_is_never_posted_again(tmp_path: Path, code: str) -> None:
    g = Rig(tmp_path, "10:58")
    g.gw.refuse = code
    iid = entering(g)
    assert [p.state for p in g.r.plans] == ["rejected"]
    g.gw.refuse = ""  # the gateway would take it now
    for restarted in (False, True):
        if restarted:
            g.r.plans = g.r.book.store.load_all()
            assert g.r.book.reconcile_plans(g.r.plans) == []
        for _ in range(4):
            _poll(g)
            g.r.book.sync_entry(g.r.plans[0])
        assert [x["intent_id"] for x in g.gw.sent].count(iid) == 1
