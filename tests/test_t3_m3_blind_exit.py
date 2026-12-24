"""T3 and M3 of the 24 Dec 2026 review (quantdesk-infra, docs/handover).

The registered rule (`feeds.blind_exit_s`): in a trade, sell when the quote and the position mark are both older than
120 seconds.

T3: the broker's mark in the gateway's state was never read, so one quote read that brought no price sold at once.
M3: a poll reads the clock once, at its start. When its reads are slow, a quote stamped while it ran looks stamped ahead
    of the clock. It is the freshest price there is: it neither sells a healthy trade nor loses a signal. The clock read
    after the answer tells only that; every age and every time gate stays on the poll's start.

The tests named `guard_` pass without the fix: they hold the rule a careless fix would break. Those named `pin_` hold
behaviour left as it is on purpose until the owner decides; a decision flips exactly them.
"""

from __future__ import annotations

import datetime as dt
import importlib.resources
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.marketdata import DataError
from quantdesk_options_clone.plan import trade_row
from quantdesk_options_clone.runner import Name
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig

BLIND_S = 120  # config/options_clone.yaml, feeds.blind_exit_s
HEALTHY = 1.6  # filled at 1.5, stop 1.125, target 2.25: no exit rule applies at this bid


def _poll(g: Rig, seconds: float = 10) -> None:
    g.clock.advance(seconds)
    g.sync()
    g.minute_rows(g.clock.t.strftime("%H:%M"))
    g.r.step()


class Broker:
    """The gateway's engine state as HttpGateway reads it (through `parse_state`), with the broker's mark in it."""

    def __init__(self, g: Rig, mark: Any = None) -> None:
        self.mark = mark
        self.read_at: dt.datetime | None = None  # a view that has stopped updating; None: read on every poll
        self.raw_at: Any = None  # sent as it is, in place of a time
        real = g.gw.account

        def account() -> it.AccountView:
            v = real()
            rows = [
                {
                    "intent_id": x.intent_id,
                    "asset_class": x.asset_class,
                    "occ": x.symbol,
                    "qty": x.qty,
                    "protected_at_broker": x.protected,
                    "broker_mark": self.mark,
                    "broker_mark_at": self.raw_at or (self.read_at or v.as_of).isoformat(),
                }
                for x in v.positions
            ]
            return it.parse_state(
                {
                    "as_of": v.as_of.isoformat(),
                    "armed": v.armed,
                    "ledger_ok": v.ledger_ok,
                    "positions": rows,
                    "reconcile": {"clean": v.ok, "codes": []},
                }
            )

        g.gw.account = account  # type: ignore[method-assign]


def _healthy(tmp_path: Path, mark: float | None = None) -> tuple[Rig, Any]:
    """An open trade that has just been polled with a fresh, healthy quote, and the broker's mark if one is given."""
    g = Rig(tmp_path)
    p = g.open_plan()
    if mark is not None:
        Broker(g, mark)
    g.minute_rows("11:00")
    g.quote(HEALTHY)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"
    return g, p


def _raises(symbols: Sequence[str]) -> dict[str, Any]:
    raise DataError("down")


def _empty(symbols: Sequence[str]) -> dict[str, Any]:
    return {}


def _no_quote(symbols: Sequence[str]) -> dict[str, Any]:
    return {s: {"usable": True} for s in symbols}


def _one_sided(symbols: Sequence[str]) -> dict[str, Any]:
    return {s: d.snapshot(0.0, 1.64, sc.at("11:00")) for s in symbols}


def _crossed(symbols: Sequence[str]) -> dict[str, Any]:
    return {s: d.snapshot(1.70, 1.60, sc.at("11:00")) for s in symbols}


def _ahead(symbols: Sequence[str]) -> dict[str, Any]:
    return {s: d.snapshot(0.5, 0.54, sc.at("11:30")) for s in symbols}


LOST: dict[str, Callable[[Sequence[str]], dict[str, Any]]] = {
    "read-failed": _raises,
    "contract-missing": _empty,
    "no-quote-in-answer": _no_quote,
    "no-bid": _one_sided,
    "crossed": _crossed,
    "stamped-ahead": _ahead,
}


# ---- T3: with the broker's mark ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("lost", list(LOST))
def test_t3_one_lost_quote_read_never_sells_a_healthy_trade(tmp_path: Path, lost: str) -> None:
    g, p = _healthy(tmp_path, mark=HEALTHY)
    good = g.data.quotes
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"
    g.data.quotes = good  # type: ignore[method-assign]
    g.quote(HEALTHY)
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"


@pytest.mark.parametrize("lost", list(LOST))
def test_t3_lost_reads_sell_only_once_the_newest_price_is_older_than_blind_exit_s(tmp_path: Path, lost: str) -> None:
    """The mark stands still from the first poll on: it is aged from its last change."""
    g, p = _healthy(tmp_path, mark=HEALTHY)
    g.data.quotes = LOST[lost]  # type: ignore[method-assign, assignment]
    waited = 0
    while not g.gw.sent and waited < 300:
        _poll(g)
        waited += 10
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"
    assert BLIND_S <= waited <= BLIND_S + 10
    assert g.gw.sent[0]["order"]["limit_price"] == it.collared_limit(HEALTHY, 10.0)  # the last price, the blind collar


def test_t3_a_mark_that_moves_carries_a_trade_through_a_long_quote_outage(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    broker = Broker(g, HEALTHY)
    g.data.quotes = _raises  # type: ignore[method-assign]
    for i in range(30):
        broker.mark = HEALTHY + 0.01 * (i % 3)
        _poll(g)
    assert g.gw.sent == [] and p.state == "open"


def test_t3_a_mark_under_the_stop_sells_as_the_stop_while_the_quotes_are_lost(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    Broker(g, 1.0)  # the premium stop is 1.125
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


def test_t3_a_first_quote_read_that_is_lost_does_not_sell_when_the_broker_gives_a_mark(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    Broker(g, HEALTHY)
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"


def _restarted(tmp_path: Path, mark: float | None) -> tuple[Rig, Any]:
    """A new process on the state folder of one that held a healthy trade; its first quote read fails."""
    before, _ = _healthy(tmp_path, mark)
    g = Rig(tmp_path)
    g.clock.t, g.gw = before.clock.t, before.gw
    g.r.gateway = g.r.book.g = before.gw
    g.r.plans = g.r.store.load_all()
    (p,) = g.r.plans
    assert p.state == "open"
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    return g, p


def test_t3_after_a_restart_the_brokers_mark_covers_a_lost_quote_read(tmp_path: Path) -> None:
    g, p = _restarted(tmp_path, HEALTHY)
    assert g.gw.sent == [] and p.state == "open"


@pytest.mark.parametrize(
    ("raw", "mark"),
    [
        (1.6, 1.6),
        ("1.6", None),
        (float("inf"), None),
        (0, 0.0),
        (None, None),
        ("", None),
        (-1.0, None),
        (float("nan"), None),
        (True, None),
    ],
)
def test_t3_the_state_answers_mark_is_read_and_one_that_is_no_price_is_none(raw: Any, mark: float | None) -> None:
    row = {"occ": sc.OCC, "qty": 1, "broker_mark": raw, "broker_mark_at": sc.at("10:59").isoformat()}
    body = {
        "as_of": sc.at("11:00").isoformat(),
        "armed": True,
        "ledger_ok": True,
        "positions": [row],
        "reconcile": {"clean": True},
    }
    assert it.parse_state(body).positions[0].mark == mark
    del row["broker_mark"]  # a release that does not publish it
    assert it.parse_state(body).positions[0].mark is None


@pytest.mark.parametrize("stamp", [None, "", "10:59", "2026-12-02T10:59:00"])
def test_t3_a_mark_whose_time_cannot_be_read_is_none(stamp: Any) -> None:
    row = {"occ": sc.OCC, "qty": 1, "broker_mark": 1.6, "broker_mark_at": stamp}
    body = {
        "as_of": sc.at("11:00").isoformat(),
        "armed": True,
        "ledger_ok": True,
        "positions": [row],
        "reconcile": {"clean": True},
    }
    assert it.parse_state(body).marks() == {}
    row["broker_mark_at"] = sc.at("10:59").isoformat()
    assert it.parse_state(body).marks() == {sc.OCC: 1.6}


@pytest.mark.parametrize(("read_s_ago", "sells"), [(100, False), (130, True)])
def test_t3_after_a_restart_an_old_broker_read_does_not_look_new(
    tmp_path: Path, read_s_ago: float, sells: bool
) -> None:
    """The first mark a process sees is aged from the gateway's read of it, not from this process's first look."""
    g = Rig(tmp_path)
    p = g.open_plan()
    Broker(g, HEALTHY).read_at = g.clock.t - dt.timedelta(seconds=read_s_ago)
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.r.step()
    assert (g.gw.kinds() == ["exit"] and p.exit_reason == "blind") if sells else g.gw.sent == []


def test_t3_a_broker_view_that_stops_updating_reaches_blind_at_blind_exit_s(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    broker = Broker(g, HEALTHY)
    broker.read_at = g.clock.t
    g.data.quotes = _raises  # type: ignore[method-assign]
    waited = 0
    while not g.gw.sent and waited < 300:
        _poll(g)
        waited += 10
    assert p.exit_reason == "blind" and BLIND_S <= waited <= BLIND_S + 10


def test_t3_a_mark_that_changes_on_an_old_broker_read_is_as_old_as_that_read(tmp_path: Path) -> None:
    """Not only the first mark a process sees: every change is aged from the gateway's read of it."""
    g, p = _healthy(tmp_path)
    broker = Broker(g, HEALTHY)
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    broker.mark, broker.read_at = 1.61, g.clock.t - dt.timedelta(minutes=10)
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert _sold_blind_at_once(g, p)


BAD: dict[str, tuple[Any, Any]] = {
    "year-1": (1.6, "0001-01-01T00:00:00+00:00"),
    "year-9999": (1.6, "9999-12-31T23:59:59-23:59"),
    "a-number-for-a-time": (1.6, 1796227200),
    "a-list-for-a-time": (1.6, ["2026-12-02T10:59:00-05:00"]),
    "too-large-for-a-float": (10**400, None),
    "above-the-order-contract": (1e9, None),
    "just-above-it": (it.MAX_PRICE + 1, None),
    "largest-float": (1e308, None),
    "a-dict-for-a-price": ({"p": 1.6}, None),
}


def _bad_marks(g: Rig, price: Any, stamp: Any) -> None:
    broker = Broker(g, price)
    broker.raw_at = stamp


@pytest.mark.parametrize("bad", list(BAD))
def test_t3_a_mark_that_cannot_be_read_is_no_mark_and_never_stops_the_flatten(tmp_path: Path, bad: str) -> None:
    g = Rig(tmp_path, "15:09")
    p = g.open_plan()
    _bad_marks(g, *BAD[bad])
    g.minute_rows("15:09")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.clock.t = g.r.flatten_for(p)
    g.sync()
    g.r.step()
    assert g.gw.kinds() == ["flatten"] and g.r.mark_seen == {}


@pytest.mark.parametrize("mark", [0, 0.001, it.MAX_PRICE])
@pytest.mark.parametrize("lost", [True, False])
def test_t3_no_readable_mark_raises_out_of_a_poll(tmp_path: Path, mark: float, lost: bool) -> None:
    g, _ = _healthy(tmp_path)
    Broker(g, mark)
    if lost:
        g.data.quotes = _raises  # type: ignore[method-assign]
    for _ in range(3):
        _poll(g)
    assert g.r.mark_seen[sc.OCC][0] == mark


def test_t3_the_mark_limit_is_the_order_contracts_own() -> None:
    path = importlib.resources.files("quantdesk_core") / "_contracts" / "intent.schema.json"
    assert json.loads(path.read_text())["$defs"]["price"]["maximum"] == it.MAX_PRICE


def test_t3_an_empty_row_lends_its_newer_time_to_no_mark() -> None:
    old, new = sc.at("10:50"), sc.at("11:00")
    body = {
        "as_of": new.isoformat(),
        "armed": True,
        "ledger_ok": True,
        "positions": [
            {"occ": sc.OCC, "qty": 1, "broker_mark": 1.6, "broker_mark_at": old.isoformat()},
            {"occ": sc.OCC, "qty": 0, "broker_mark": 1.5, "broker_mark_at": new.isoformat()},
        ],
        "reconcile": {"clean": True},
    }
    view = it.parse_state(body)
    assert view.marks() == {sc.OCC: 1.6} and view.marks_read_at() == {sc.OCC: old}


def test_t3_a_new_trade_never_goes_by_the_mark_of_an_earlier_one(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    broker = Broker(g, 1.0)  # under the stop: it would sell
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("filled", 1, 1.12, g.clock.t.isoformat())
    )
    g.gw.positions = []
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    assert p.state == "closed"
    before = len(g.gw.sent)
    p2 = g.open_plan(n=2)
    broker.mark = None  # the broker has no price for it yet
    g.quote(HEALTHY, age_s=-4)
    _poll(g)
    assert len(g.gw.sent) == before and p2.state == "open"
    broker.mark = 1.0  # its own mark counts
    g.quote(HEALTHY, age_s=-4)
    _poll(g)
    assert p2.exit_reason == "premium"


# ---- T3: a mark beside a quote that is 6 s old (stale after 5): the registered rule (#758), a named limit ---------------
def _beside_a_stale_quote(g: Rig) -> None:
    g.quote(HEALTHY, age_s=-4)  # 6 s old at the next poll
    _poll(g)


@pytest.mark.parametrize(("mark", "reason"), [(1.0, "premium"), (0.0, "premium"), (1.9, ""), (2.4, "")])
def test_pin_t3_beside_a_stale_quote_the_lower_of_quote_and_mark_is_the_price(
    tmp_path: Path, mark: float, reason: str
) -> None:
    g, p = _healthy(tmp_path)
    Broker(g, mark)
    _beside_a_stale_quote(g)
    assert p.exit_reason == reason and p.state == ("exiting" if reason else "open")
    assert not p.breakeven  # a mark above the quote arms nothing


def test_pin_t3_a_low_mark_unchanged_for_ten_minutes_still_prices_a_stale_quote(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path, mark=1.0)
    for _ in range(60):
        g.quote(HEALTHY, age_s=-9)
        _poll(g)
    assert g.gw.sent == []
    _beside_a_stale_quote(g)
    assert p.exit_reason == "premium"


def test_pin_t3_a_low_mark_first_seen_with_an_old_read_still_prices_a_stale_quote(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    Broker(g, 1.0).read_at = g.clock.t - dt.timedelta(minutes=10)
    _beside_a_stale_quote(g)
    assert p.exit_reason == "premium"


def test_pin_t3_a_mark_that_goes_null_stays_the_last_mark(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    broker = Broker(g, 1.0)
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    broker.mark = None
    _beside_a_stale_quote(g)
    assert p.exit_reason == "premium"


# ---- T3: left as it is on purpose, the owner's decision -----------------------------------------------------------------
def _sold_blind_at_once(g: Rig, p: Any) -> bool:
    return g.gw.kinds() == ["exit"] and p.exit_reason == "blind"


def test_pin_t3_no_quote_and_no_mark_ever_seen_sells_blind_at_once(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    g.minute_rows("11:00")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.r.step()
    assert _sold_blind_at_once(g, p)


def test_pin_t3_without_a_mark_one_lost_read_sells_blind_at_once(tmp_path: Path) -> None:
    """The bot in front of an execution release that does not publish the mark."""
    g, p = _healthy(tmp_path)
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert _sold_blind_at_once(g, p)


def test_pin_t3_after_a_restart_without_a_mark_a_lost_read_sells_blind_at_once(tmp_path: Path) -> None:
    assert _sold_blind_at_once(*_restarted(tmp_path, None))


def test_pin_t3_a_mark_that_has_stood_still_past_blind_exit_s_and_one_lost_read_sell_blind(tmp_path: Path) -> None:
    """The quote was good 10 s ago; the mark has not moved for longer. The paper desk's rule, as registered."""
    g, p = _healthy(tmp_path, mark=HEALTHY)
    for _ in range(12):
        g.quote(HEALTHY, age_s=-10)  # stamped as the next poll will read it
        _poll(g)
    assert g.gw.sent == []
    g.data.quotes = _raises  # type: ignore[method-assign]
    _poll(g)
    assert _sold_blind_at_once(g, p)


# ---- T3: what else must hold -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("read", "reason", "code"),
    [("quotes", "blind", "EXIT_BLIND"), ("minutes_checked", "stock-feed-stalled", "EXIT_STOCK_FEED_STALLED")],
)
def test_guard_t3_the_record_says_which_lost_read_sold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, reason: str, code: str
) -> None:
    """Only one of the two reads fails, and goes on failing. How soon each sells is not this test's matter."""
    g, p = _healthy(tmp_path, mark=HEALTHY)

    def down(*a: Any) -> Any:
        raise DataError("down")

    monkeypatch.setattr(g.data, read, down)
    for _ in range(30):
        if not g.gw.sent:
            g.quote(HEALTHY, age_s=-10)
            _poll(g)
    assert [x["reason_code"] for x in g.gw.sent] == [code]
    assert p.exit_reason == reason and trade_row(p, 0.0)["exit_reason"] == reason  # what `trade_closed` journals


def test_guard_t3_a_lost_read_does_not_hold_back_the_flatten(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:09")
    p = g.open_plan()
    g.minute_rows("15:09")
    g.data.quotes = _raises  # type: ignore[method-assign]
    g.clock.t = g.r.flatten_for(p)
    g.sync()
    g.r.step()
    assert g.gw.kinds() == ["flatten"] and p.exit_reason == "flatten"


def test_guard_t3_a_quote_that_stops_moving_still_goes_blind(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)  # the same quote is served again and again: its stamp gets older
    for _ in range(11):
        _poll(g)
    assert g.gw.sent == []
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "blind"


# ---- M3 ----------------------------------------------------------------------------------------------------------------
def _slow_account(g: Rig, seconds: float) -> None:
    """Execution answers its state after `seconds` (its client waits up to 5): the poll's clock is behind by then."""
    real = g.gw.account

    def slow() -> it.AccountView:
        g.clock.advance(seconds)
        g.data.broker_time = g.clock.t
        return real()

    g.gw.account = slow  # type: ignore[method-assign]


def _live_quote(g: Rig, bid: float) -> None:
    """market-data answers with a quote stamped just before the moment it is asked."""

    def now_quote(symbols: Sequence[str]) -> dict[str, Any]:
        return {s: d.snapshot(bid, bid + 0.04, g.clock.t - dt.timedelta(seconds=0.2)) for s in symbols}

    g.data.quotes = now_quote  # type: ignore[method-assign]


@pytest.mark.parametrize("slow_s", [1.0, 3.0, 5.0, 14.0])  # 1.0 passes without the fix: inside the 2 s allowance
def test_m3_a_slow_poll_never_sells_a_healthy_trade(tmp_path: Path, slow_s: float) -> None:
    g, p = _healthy(tmp_path)
    _slow_account(g, slow_s)
    _live_quote(g, HEALTHY)
    for _ in range(3):
        _poll(g)
    assert g.gw.sent == [] and p.state == "open"


@pytest.mark.parametrize("slow", [1.0, 3.0, 4.9])
def test_m3_a_slow_quote_read_never_sells_a_healthy_trade(tmp_path: Path, slow: float) -> None:
    """The quote read itself takes `slow` seconds, and the quote it brings is 0.2 s old."""
    g, p = _healthy(tmp_path)

    def quotes(symbols: Sequence[str]) -> dict[str, Any]:
        g.clock.advance(slow)
        g.data.broker_time = g.clock.t
        return {s: d.snapshot(HEALTHY, HEALTHY + 0.04, g.clock.t - dt.timedelta(seconds=0.2)) for s in symbols}

    g.data.quotes = quotes  # type: ignore[method-assign]
    _poll(g)
    assert g.gw.sent == [] and p.state == "open"


def test_m3_a_slow_poll_still_sells_at_the_stop_and_calls_it_the_stop(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _slow_account(g, 3.0)
    _live_quote(g, 1.0)  # under the premium stop of 1.125
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


Setup = Callable[[Rig, dt.datetime], None]


def _entry_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: dt.datetime,
    slow_s: float,
    setup: Setup,
    ahead_s: float = 0.0,
) -> tuple[Rig, list[Mapping[str, Any]]]:
    """One whole poll that starts at `start` with a signal on SPY's new bar, and a chain read of `slow_s` seconds."""
    g = Rig(tmp_path, "10:30")
    g.clock.t = start
    g.sync()
    bars = [sc.bar(start.strftime("%H:%M"))]
    monkeypatch.setattr(decide, "find_signals", lambda two, *a, **k: ([], [sc.signal(two[-1].end.strftime("%H:%M"))]))
    name = g.r.names["SPY"]
    name.oi, name.marks = {sc.OCC: 5000.0}, list(sc.inputs().marks)
    g.r.halts["SPY"] = HaltState(False)
    monkeypatch.setattr(g.r, "read_halts", lambda: None)
    g.r.names["SPY"].last_bar = ""
    tape = {"SPY": sc.tape()}
    view: dict[str, Any] = {"bars": {"SPY": bars}, "tapes": tape}
    monkeypatch.setattr(
        g.r, "read_tape", lambda now: (view["bars"], view["tapes"], set(), dict.fromkeys(view["bars"], True))
    )
    decided: list[Mapping[str, Any]] = []
    monkeypatch.setattr(g.r, "decision", lambda rec: decided.append(rec))

    def chain(root: str, expiry: dt.date) -> dict[str, Any]:
        g.clock.advance(slow_s)
        g.data.broker_time = g.clock.t
        if root != "SPY":
            return {}
        snap = d.snapshot(1.46, 1.50, g.clock.t + dt.timedelta(seconds=ahead_s - 0.2))
        snap["impliedVolatility"] = 0.5
        return {sc.OCC: snap}

    g.data.chain = chain  # type: ignore[method-assign]
    g.view = view  # type: ignore[attr-defined]
    setup(g, start)
    g.r.step()
    return g, decided


@pytest.mark.parametrize("slow_s", [0.0, 3.0, 5.0])  # 0.0 is the control: it passes without the fix
def test_m3_a_slow_chain_read_does_not_lose_the_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_s: float
) -> None:
    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), slow_s, lambda g, t: None)
    assert g.gw.kinds() == ["entry"], decided


def test_guard_m3_a_chain_quote_really_stamped_ahead_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g, decided = _entry_poll(tmp_path, monkeypatch, sc.at("10:30", 2), 5.0, lambda g, t: None, ahead_s=10.0)
    assert g.gw.kinds() == [] and "future-quote" in str(decided)


def _halt_pause(ends_in_s: float) -> Setup:
    def setup(g: Rig, start: dt.datetime) -> None:
        pause = dt.timedelta(minutes=float(g.r.cfg["gates"]["halt_pause_min"]))
        g.r.halts["SPY"] = HaltState(False, None, start - pause + dt.timedelta(seconds=ends_in_s))

    return setup


def _cooldown(ends_in_s: float) -> Setup:
    """SPY is read second: the slow read is that of the name before it."""

    def setup(g: Rig, start: dt.datetime) -> None:
        g.r.names["AAA"] = Name("AAA", list(sc.inputs().marks), {}, g.day)
        g.r.halts["AAA"] = HaltState(False)
        bars = g.view["bars"]["SPY"]  # type: ignore[attr-defined]
        g.view["bars"]["AAA"], g.view["tapes"]["AAA"] = bars, sc.tape()  # type: ignore[attr-defined]
        g.r.names["SPY"].cooldown_until = start + dt.timedelta(seconds=ends_in_s)

    return setup


def _event_window(ends_in_s: float) -> Setup:
    def setup(g: Rig, start: dt.datetime) -> None:
        after = dt.timedelta(minutes=int(g.r.cfg["gates"]["macro_after_min"]))
        at = start + dt.timedelta(seconds=ends_in_s) - after
        row = {"date": g.day.isoformat(), "time_et": at.strftime("%H:%M"), "type": "cpi", "policy": "blackout_window"}
        g.r.macro = [row]

    return setup


GATES: dict[str, tuple[Callable[[float], Setup], str]] = {
    "halt": (_halt_pause, "halt"),
    "cooldown": (_cooldown, "cooldown"),
    "shock": (lambda _: lambda g, t: None, "shock"),  # patched in the test: the pause is worked out from the bars
    "event": (_event_window, "event"),
}


@pytest.mark.parametrize("ends_in_s", [3.0, -1.0])  # -1.0 is the control: the gate is over, and the entry goes
@pytest.mark.parametrize("gate", list(GATES))
def test_guard_m3_a_slow_chain_read_opens_no_time_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str, ends_in_s: float
) -> None:
    """The gate ends 3 s after the poll began and the chain read takes 5 s: the poll's own clock decides."""
    make, reason = GATES[gate]
    start = sc.at("10:30") - dt.timedelta(seconds=ends_in_s)
    if gate == "shock":
        end = start + dt.timedelta(seconds=ends_in_s)
        monkeypatch.setattr(decide, "shock_until", lambda two, cfg, now, pause: end if now < end else None)
    g, decided = _entry_poll(tmp_path, monkeypatch, start, 5.0, make(ends_in_s))
    if ends_in_s < 0:
        assert g.gw.kinds() == ["entry"], decided
    else:
        assert g.gw.kinds() == [] and reason in str(decided[-1])


def _slow_quotes(g: Rig, age_s: float, read_s: float) -> None:
    """market-data answers after `read_s` with a quote that was `age_s` old when it was asked."""

    def quotes(symbols: Sequence[str]) -> dict[str, Any]:
        stamp = g.clock.t - dt.timedelta(seconds=age_s)
        g.clock.advance(read_s)
        g.data.broker_time = g.clock.t
        return {s: d.snapshot(HEALTHY, HEALTHY + 0.04, stamp) for s in symbols}

    g.data.quotes = quotes  # type: ignore[method-assign]


def test_guard_m3_a_slow_read_does_not_make_a_fresh_quote_stale(tmp_path: Path) -> None:
    """4 s old when the poll began, 7 s by the clock after the read. The lower mark must not take over."""
    g, p = _healthy(tmp_path, mark=1.0)
    _slow_quotes(g, 4.0, 3.0)
    _poll(g)
    assert g.gw.sent == [] and g.r.last_bid[p.trade_id] == HEALTHY


def test_guard_m3_slow_reads_do_not_switch_entries_off_for_the_feed(tmp_path: Path) -> None:
    g, _ = _healthy(tmp_path)
    g.r.quote_ages.clear()
    _slow_quotes(g, 3.0, 3.0)
    for _ in range(6):
        _poll(g)
    g.r.check_feed_fit()
    assert [a for _, a in g.r.quote_ages] == [3.0] * 6 and "quotes" not in g.r.off


def test_guard_m3_a_quote_really_stamped_ahead_is_still_no_price(tmp_path: Path) -> None:
    """A slow poll explains a quote from while it ran, never one from ten minutes ahead (#725)."""
    g, p = _healthy(tmp_path)
    _slow_account(g, 3.0)
    ahead = 600.0

    def future(symbols: Sequence[str]) -> dict[str, Any]:
        return {s: d.snapshot(0.5, 0.54, g.clock.t + dt.timedelta(seconds=ahead)) for s in symbols}

    g.data.quotes = future  # type: ignore[method-assign]
    _poll(g)
    assert g.r.last_bid[p.trade_id] == HEALTHY
    assert _sold_blind_at_once(g, p)  # no mark, and its bid is not a price: blind, never the stop at 0.5
