"""The entry caps of config/risk.yaml at their edges: five entries a day, two per name, forty orders a day, one contract,
and the limit-price cap. Each count is written here as the registered rule has it, so a changed value fails a test; the
runner under test is the rig's, whose counts are the shipped ones."""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from pathlib import Path

import pytest

from quantdesk_options_clone.limits import Context, EntryRefused, check_entry
from tests import edges as e
from tests.rig import Rig

NOW = "11:00:00"
ROOTS = ("QQQ", "IWM", "DIA", "AAPL", "MSFT", "NVDA", "AMD")


def _rig(tmp_path: Path) -> Rig:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms(NOW)
    e.on_shipped_limits(g)
    e.ready(g)
    return g


def _wins(g: Rig, roots: tuple[str, ...], seq: int = 2, first: int = 1) -> None:
    """Winning trades closed an hour ago, one per root given: filled entries that start no loss rule."""
    for i, root in enumerate(roots):
        e.closed(g, first + i, root, e.hms("10:00:00") + dt.timedelta(minutes=i), exit_fill=2.10, seq=seq)


def _ctx(**kw: object) -> Context:
    return Context(now=e.hms(NOW), names_today={"SPY"}, last_entry=e.hms("14:30:00"), **kw)  # type: ignore[arg-type]


# ---- max_entries_per_day (5) ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("filled_today", "allowed"), [(4, True), (5, False), (6, False)])
def test_the_sixth_entry_of_a_day_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filled_today: int, allowed: bool
) -> None:
    g = _rig(tmp_path)
    _wins(g, ROOTS[:filled_today])
    rec = e.look(g, monkeypatch)
    if allowed:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
    else:
        assert e.line_reason(rec) == "guard-max-entries" and e.entries_sent(g) == []
        assert rec is not None and rec["action"] == "entry-refused"
        assert rec["signals"][0]["why"]["entries"] == filled_today


@pytest.mark.parametrize(("entries", "refused"), [(4, False), (5, True), (6, True)])
def test_the_guard_counts_five_entries(entries: int, refused: bool) -> None:
    lim = e.shipped_limits()
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, 1.5, _ctx(entries_today=entries), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "max-entries"
    else:
        check_entry(1, 1.5, _ctx(entries_today=entries), lim, e.OCC_LATER, "SPY")


def test_an_entry_that_never_filled_is_not_one_of_the_days_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day's entries are fills (`Runner.context`): five entries sent and ended unfilled leave the count where it was."""
    g = _rig(tmp_path)
    _wins(g, ROOTS[:4])
    for n, root in enumerate(ROOTS[:5], 5):
        e.unfilled(g, n, root)
    assert g.r.context().entries_today == 4
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


# ---- max_attempts_per_name (2) -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("filled_in_the_name", "allowed"), [(1, True), (2, False), (3, False)])
def test_the_third_entry_in_one_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filled_in_the_name: int, allowed: bool
) -> None:
    g = _rig(tmp_path)
    _wins(g, ("SPY",) * filled_in_the_name)
    rec = e.look(g, monkeypatch)
    if allowed:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
    else:
        assert e.line_reason(rec) == "guard-max-attempts" and e.entries_sent(g) == []
        assert rec is not None and rec["signals"][0]["why"]["attempts"] == filled_in_the_name


def test_two_entries_in_another_name_leave_this_one_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = _rig(tmp_path)
    _wins(g, ("QQQ", "QQQ"))
    assert g.r.context().attempts == {"QQQ": 2}
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


@pytest.mark.parametrize(("attempts", "refused"), [(1, False), (2, True), (3, True)])
def test_the_guard_counts_two_per_name(attempts: int, refused: bool) -> None:
    lim = e.shipped_limits()
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, 1.5, _ctx(attempts={"SPY": attempts}), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "max-attempts"
    else:
        check_entry(1, 1.5, _ctx(attempts={"SPY": attempts}), lim, e.OCC_LATER, "SPY")


def test_an_attempt_is_a_filled_entry_an_unfilled_one_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`max_attempts_per_name` as the code reads it: fills per name (`limits.Context.attempts`). Entries in the name
    that were sent and ended unfilled do not use it up; the report lists the wording for the owner."""
    g = _rig(tmp_path)
    _wins(g, ("SPY",))
    for n in (2, 3, 4):
        e.unfilled(g, n, "SPY")
    assert g.r.context().attempts == {"SPY": 1}
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


# ---- max_orders_per_day (40) ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("orders_today", "allowed"), [(39, True), (40, False), (41, False)])
def test_the_forty_first_order_of_a_day_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orders_today: int, allowed: bool
) -> None:
    """Every intent a trade posted counts (its entry, its protects, its exits): four closed trades carry the day's count."""
    g = _rig(tmp_path)
    _wins(g, ROOTS[:3], seq=10)
    _wins(g, ROOTS[3:4], seq=orders_today - 30, first=4)
    assert g.r.context().orders_today == orders_today
    rec = e.look(g, monkeypatch)
    if allowed:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
    else:
        assert e.line_reason(rec) == "guard-max-orders" and e.entries_sent(g) == []
        assert rec is not None and rec["signals"][0]["why"]["orders"] == orders_today


@pytest.mark.parametrize(("orders", "refused"), [(39, False), (40, True), (41, True)])
def test_the_guard_counts_forty_orders(orders: int, refused: bool) -> None:
    lim = e.shipped_limits()
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, 1.5, _ctx(orders_today=orders), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "max-orders"
    else:
        check_entry(1, 1.5, _ctx(orders_today=orders), lim, e.OCC_LATER, "SPY")


def test_intents_refused_before_sending_are_left_out_of_the_forty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = _rig(tmp_path)
    _wins(g, ROOTS[:3], seq=10)
    p = e.closed(g, 4, ROOTS[3], e.hms("10:10:00"), exit_fill=2.10, seq=15)
    p.held_back = 6  # six of its fifteen never left the gateway
    assert g.r.context().orders_today == 39
    assert e.line_reason(e.look(g, monkeypatch)) is None and len(e.entries_sent(g)) == 1


def test_an_order_of_another_day_is_not_in_todays_count(tmp_path: Path) -> None:
    g = _rig(tmp_path)
    yesterday = g.day - dt.timedelta(days=1)
    e.closed(g, 1, "QQQ", e.at("11:00", day=yesterday), exit_fill=2.10, seq=40, date=yesterday)
    assert g.r.context().orders_today == 0


# ---- max_contracts (1) ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("qty", "refused"), [(0, True), (1, False), (2, True)])
def test_the_guard_takes_one_contract_and_no_other_quantity(qty: int, refused: bool) -> None:
    """At a price low enough that two contracts are still under the premium cap: the quantity alone refuses."""
    lim = e.shipped_limits()
    assert 2 * 1.00 * 100 < lim.max_premium
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(qty, 1.00, _ctx(), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "quantity"
    else:
        check_entry(qty, 1.00, _ctx(), lim, e.OCC_LATER, "SPY")


def test_an_entry_of_two_contracts_never_leaves_the_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`order.contracts` is 1 in the shipped file; were it 2, the guard would refuse every entry."""
    g = _rig(tmp_path)
    assert g.r.cfg["order"]["contracts"] == 1
    g.r.cfg["order"]["contracts"] = 2  # the rig's own copy of the configuration
    assert e.line_reason(e.look(g, monkeypatch)) == "guard-quantity" and e.entries_sent(g) == []


def test_the_shipped_entry_is_one_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = _rig(tmp_path)
    e.look(g, monkeypatch)
    (sent,) = e.entries_sent(g)
    assert sent["qty"] == 1


# ---- max_limit_price (15.00) ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("limit", "refused"), [(14.99, False), (15.00, False), (15.01, True), (15.10, True)])
def test_the_guard_refuses_a_limit_above_15_00(limit: float, refused: bool) -> None:
    """The limit-price cap on its own. At one contract the premium cap falls on the same price (15.00 a share is the
    whole premium cap), so it is lifted in this test's copy of the limits; the next test holds the two together."""
    lim = dataclasses.replace(e.shipped_limits(), max_premium=math.inf)
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, limit, _ctx(), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "limit-over-cap" and x.value.detail["max"] == 15.00
    else:
        check_entry(1, limit, _ctx(), lim, e.OCC_LATER, "SPY")


@pytest.mark.parametrize(("limit", "refused"), [(15.00, False), (15.01, True)])
def test_at_one_contract_the_premium_cap_and_the_limit_cap_meet_at_the_same_price(limit: float, refused: bool) -> None:
    """With the limit-price cap lifted the premium cap alone refuses at the same step: each hides a change to the
    other while the entry is one contract."""
    lim = dataclasses.replace(e.shipped_limits(), max_limit_price=math.inf)
    if refused:
        with pytest.raises(EntryRefused) as x:
            check_entry(1, limit, _ctx(), lim, e.OCC_LATER, "SPY")
        assert x.value.code == "limit-over-cap"
    else:
        check_entry(1, limit, _ctx(), lim, e.OCC_LATER, "SPY")


@pytest.mark.parametrize(("ask", "limit", "sent"), [(14.70, 14.90, True), (15.20, 15.50, False)])
def test_the_runner_never_sends_a_limit_above_15_00(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ask: float, limit: float, sent: bool
) -> None:
    """The contract filter's own cap (`contract.max_ask`, 15.00) keeps the runner's limit at or under 15.00, so the
    guard's cap is reached only if that filter is loosened: here it is, in the rig's copy, and the premium cap lifted."""
    g = _rig(tmp_path)
    g.r.cfg["contract"]["max_ask"] = 20.00
    g.r.lim = g.r.book.lim = dataclasses.replace(g.r.lim, max_premium=math.inf)
    e.ready(g, bid=ask - 0.10, ask=ask)
    rec = e.look(g, monkeypatch)
    assert g.r.plans[-1].limit == limit
    if sent:
        assert e.line_reason(rec) is None and e.entries_sent(g)[0]["order"]["limit_price"] == limit
    else:
        assert e.line_reason(rec) == "guard-limit-over-cap" and e.entries_sent(g) == []
