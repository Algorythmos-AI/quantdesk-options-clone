"""An entry or protect record that cannot be read never holds an exit or a flatten back, and it is paged in the same poll. What the
record still says counts. The order service never sells more than it holds. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import runner
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import HEALTHY, _healthy, _poll

DUE = sc.at("15:10")
LEG: dict[str, Any] = {
    "kind": "protect",
    "state": "oto_leg",
    "broker_status": "new",
    "filled_qty": 0,
    "avg_price": None,
}
RECORD: dict[str, Any] = {
    "kind": "entry",
    "state": "exiting",
    "status": "accepted",
    "codes": [],
    "legs": [LEG],
    "filled_qty": 1,
    "avg_entry": 1.5,
}
BAD: dict[str, dict[str, Any]] = {
    "legs-object": {"legs": {}},
    "legs-null": {"legs": None},
    "legs-true": {"legs": True},
    "legs-text": {"legs": "x"},
    "codes-text": {"codes": "x"},
    "codes-null": {"codes": None},
    "both": {"codes": {}, "legs": {}},
    "a-filled-leg-without-a-count": {"legs": [{**LEG, "broker_status": "filled", "filled_qty": "x"}]},
    "a-count-that-is-none": {"filled_qty": float("nan")},
}


def _record(g: Rig, intent_id: str, **over: Any) -> None:
    """The order service's own record of one intent, read as the client reads it; `over` replaces keys."""
    real = g.gw.status

    def status(intent: str) -> it.IntentStatus:
        if intent != intent_id:
            return real(intent)
        held = [x for x in g.gw.positions if x.qty and x.intent_id == intent]
        return it.parse_status(intent, {**RECORD, **over}, any(x.protected for x in held))

    setattr(g.gw, "status", status)


def _pages(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "record-unreadable" in k]


def _faults(g: Rig) -> list[Any]:
    return [r for r in ledger.read(g.journal.path) if r["event"] == "manage_fault"]


@pytest.mark.parametrize("due", [False, True])
@pytest.mark.parametrize("bad", list(BAD))
def test_an_entry_record_that_cannot_be_read_holds_no_exit_and_is_paged_at_once(
    tmp_path: Path, bad: str, due: bool
) -> None:
    g, p = _healthy(tmp_path)
    if due:
        g.clock.t = DUE - dt.timedelta(seconds=10)
    _record(g, p.entry_id, **BAD[bad])
    g.quote(HEALTHY if due else 1.0, age_s=-9)  # not due: the bid is under the stop
    _poll(g)
    assert g.gw.kinds() == (["flatten"] if due else ["exit"])
    assert p.exit_reason == ("flatten" if due else "premium") and _faults(g) == []
    page = f"options-clone-record-unreadable-{runner.trade_key(p.trade_id)}".replace(
        "options-clone-", "options-clone:", 1
    )
    assert _pages(g) == [page]
    _poll(g)
    assert _pages(g) == [page]  # once a trade


@pytest.mark.parametrize("bad", list(BAD))
def test_a_healthy_trade_goes_on_while_its_entry_record_cannot_be_read(tmp_path: Path, bad: str) -> None:
    g, p = _healthy(tmp_path)
    _record(g, p.entry_id, **BAD[bad])
    for _ in range(9):
        g.quote(HEALTHY, age_s=-9)
        _poll(g)
    assert g.gw.sent == [] and p.state == "open" and len(_pages(g)) == 1


@pytest.mark.parametrize("bad", [k for k in BAD if k != "a-count-that-is-none"])
def test_an_entry_that_filled_is_managed_when_only_its_lists_cannot_be_read(tmp_path: Path, bad: str) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.state, p.fill, p.filled_at, p.own_qty = "entering", None, "", 0
    p.signal_bar, p.quoted_ask = "11:00", 1.53
    _record(g, p.entry_id, **{"state": "open", **BAD[bad]})
    g.quote(HEALTHY)
    g.r.step()
    now = dataclasses.asdict(p)
    assert (now["state"], now["fill"], now["own_qty"]) == ("open", 1.5, 1) and len(_pages(g)) == 1
    g.clock.t = DUE - dt.timedelta(seconds=10)
    _poll(g)
    assert g.gw.kinds() == ["flatten"]


def test_an_entry_whose_fill_cannot_be_read_stays_pending_and_is_paged(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.state, p.fill, p.filled_at, p.own_qty, p.signal_bar = "entering", None, "", 0, "11:00"
    _record(g, p.entry_id, state="open", filled_qty=float("nan"))
    g.r.step()
    assert p.state == "entering" and g.gw.sent == [] and len(_pages(g)) == 1 and len(_faults(g)) == 1


def test_a_stop_that_filled_closes_the_trade_when_only_the_codes_cannot_be_read(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    leg = {**LEG, "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.0}
    _record(g, p.entry_id, state="closed", codes="x", legs=[leg])
    g.gw.positions = []
    _poll(g)
    assert (p.state, p.exit_reason, p.exit_fill) == ("closed", "broker-stop", 1.0) and g.gw.sent == []


@pytest.mark.parametrize("bad", ["legs-null", "a-count-that-is-none"])
def test_a_missing_stop_is_still_sent_again(tmp_path: Path, bad: str) -> None:
    """The account says that no stop rests: that word does not need the record."""
    g, p = _healthy(tmp_path)
    _record(g, p.entry_id, **BAD[bad])
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, False, p.entry_id)]
    g.quote(HEALTHY, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["protect"] and p.state == "open"


@pytest.mark.parametrize("bad", ["legs-null", "codes-text", "a-count-that-is-none"])
def test_a_protect_record_that_cannot_be_read_holds_no_flatten_either(tmp_path: Path, bad: str) -> None:
    g, p = _healthy(tmp_path)
    p.protect_id = p.entry_id[:-1] + "f"
    _record(g, p.protect_id, **{"kind": "protect", "state": "working", "filled_qty": 0, **BAD[bad]})
    if bad == "a-count-that-is-none":
        _record(g, p.protect_id, kind="protect", state="working", legs=[{**LEG, "filled_qty": "x"}])
    g.clock.t = DUE - dt.timedelta(seconds=10)
    _poll(g)
    assert g.gw.kinds() == ["flatten"] and len(_pages(g)) == 1


def test_an_exit_whose_own_record_cannot_be_read_is_not_replaced_and_is_paged(tmp_path: Path) -> None:
    """It went out, and may have sold: a second one waits until its record can be read."""
    g, p = _healthy(tmp_path)
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["exit"] and _pages(g) == []
    _record(g, p.exit_ids[-1], kind="exit", state="done", legs=None)
    for _ in range(4):
        _poll(g)
    assert g.gw.kinds() == ["exit"] and p.state == "exiting" and len(_pages(g)) == 1 and len(_faults(g)) == 4


def test_a_record_read_that_fails_holds_no_exit_back_either(tmp_path: Path) -> None:
    """No answer is as good as one that cannot be read, while the account shows the lot."""
    g, p = _healthy(tmp_path)

    def down(_intent: str) -> it.IntentStatus:
        raise it.GatewayError("status read: http 500")

    setattr(g.gw, "status", down)
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.state == "exiting" and _faults(g) == [] and len(_pages(g)) == 1


def test_guard_a_record_that_can_be_read_is_no_page(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _record(g, p.entry_id)
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["exit"] and _pages(g) == []
