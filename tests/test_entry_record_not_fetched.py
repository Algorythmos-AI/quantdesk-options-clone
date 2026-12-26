"""An entry or protect record that cannot be had at all (an error status, an answer that is no record) holds no exit back while the
account shows the lot, and it is paged in the same poll. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path

import httpx
import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig
from tests.test_clients import gw as client_of
from tests.test_t3_m3_blind_exit import HEALTHY, _healthy, _poll
from tests.test_unreadable_record import _pages

DUE = sc.at("15:10")
NO_RECORD: dict[str, httpx.Response] = {
    "500": httpx.Response(500, json={"codes": ["ERROR"]}),
    "503": httpx.Response(503, text="busy"),
    "html": httpx.Response(200, text="<html>"),
    "null": httpx.Response(200, content=b"null"),
    "a-list": httpx.Response(200, json=[]),
}


def _none(g: Rig, intent_id: str, answer: httpx.Response) -> None:
    """The record of one intent is answered with `answer`, read by the real client."""
    real, client = g.gw.status, client_of(lambda _request: answer)

    def status(intent: str) -> it.IntentStatus:
        return client.status(intent) if intent == intent_id else real(intent)

    setattr(g.gw, "status", status)


@pytest.mark.parametrize("due", [False, True])
@pytest.mark.parametrize("which", ["entry", "protect"])
@pytest.mark.parametrize("answer", list(NO_RECORD))
def test_the_exit_goes_out_and_the_record_is_paged_in_that_poll(
    tmp_path: Path, answer: str, which: str, due: bool
) -> None:
    g, p = _healthy(tmp_path)
    if which == "protect":
        p.protect_id = p.entry_id[:-1] + "f"
    if due:
        g.clock.t = DUE - dt.timedelta(seconds=10)
    _none(g, p.protect_id if which == "protect" else p.entry_id, NO_RECORD[answer])
    g.quote(HEALTHY if due else 1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == (["flatten"] if due else ["exit"]) and len(_pages(g)) == 1
    assert g.gw.sent[-1]["qty"] == 1 == sum(x.qty for x in g.gw.positions)
    _poll(g)
    assert (
        len(_pages(g)) == 1 and len({d["intent_id"] for d in g.gw.sent}) == 1
    )  # the same exit at most, never a second


@pytest.mark.parametrize("answer", list(NO_RECORD))
def test_a_trade_that_is_over_waits_for_its_record(tmp_path: Path, answer: str) -> None:
    g, p = _healthy(tmp_path)
    real = g.gw.status
    _none(g, p.entry_id, NO_RECORD[answer])
    g.gw.positions = []
    g.clock.t = sc.at("15:20")
    _poll(g)
    assert g.gw.sent == [] and p.state == "open" and len(_pages(g)) == 1
    (check,) = [r for r in ledger.read(g.journal.path) if r["event"] == "verify_flat"]
    assert check["flat"] is False and check["own_open"] == [p.symbol]
    assert g.r.not_booked()
    setattr(g.gw, "status", real)
    done = it.ProtectionView("filled", 1, 1.05, None)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=done)
    _poll(g)
    assert dataclasses.asdict(p)["state"] == "closed" and p.exit_fill == 1.05


@pytest.mark.parametrize("answer", list(NO_RECORD))
def test_guard_the_record_of_an_exit_that_went_out_is_waited_for(tmp_path: Path, answer: str) -> None:
    """It may have sold: no second one on a guess."""
    g, p = _healthy(tmp_path)
    g.quote(1.0, age_s=-9)
    _poll(g)
    _none(g, p.exit_ids[-1], NO_RECORD[answer])
    for _ in range(12):
        _poll(g)
    assert g.gw.kinds() == ["exit"] and p.state == "exiting"


@pytest.mark.parametrize("answer", list(NO_RECORD))
def test_guard_an_entry_not_known_to_have_filled_waits(tmp_path: Path, answer: str) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.state, p.fill, p.filled_at, p.own_qty, p.signal_bar = "entering", None, "", 0, "11:00"
    _none(g, p.entry_id, NO_RECORD[answer])
    g.r.step()
    assert p.state == "entering" and g.gw.sent == []


@pytest.mark.parametrize("answer", list(NO_RECORD))
def test_guard_an_arm_without_the_record_is_tried_again(tmp_path: Path, answer: str) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    _none(g, p.entry_id, NO_RECORD[answer])
    assert g.r.connect_at_arm() is False and "gateway" in g.r.off


@pytest.mark.parametrize("which", ["entry", "protect"])
@pytest.mark.parametrize("at", ["11:00", "15:10", "15:20"])
def test_a_record_not_found_is_not_had_either_and_a_trade_that_is_over_waits(
    tmp_path: Path, which: str, at: str
) -> None:
    g, p = _healthy(tmp_path)
    if which == "protect":
        p.protect_id = p.entry_id[:-1] + "f"
        p.protect_sent, p.protect_sent_at = 1, (g.clock.t - dt.timedelta(minutes=10)).isoformat()
        g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("none"))
    real = g.gw.status
    _none(g, p.protect_id if which == "protect" else p.entry_id, httpx.Response(404, json={"codes": ["UNKNOWN"]}))
    g.gw.positions = []
    if at != "11:00":
        g.clock.t = sc.at(at) - dt.timedelta(seconds=10)
    for _ in range(12):
        g.quote(1.0, age_s=-9)
        _poll(g)
    assert g.gw.sent == [] and p.active and len(_pages(g)) == 1
    assert not [k for k in g.pages.keys() if "by-hand" in k or "protect-failed" in k]
    setattr(g.gw, "status", real)
    done = it.ProtectionView("filled", 1, 1.05, None)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=done)
    _poll(g)
    assert dataclasses.asdict(p)["state"] == "closed" and p.exit_fill == 1.05


def test_guard_a_record_not_found_holds_no_exit_back_while_the_lot_is_held(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _none(g, p.entry_id, httpx.Response(404, json={}))
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["protect", "exit"] and _pages(g) == []


def test_guard_an_account_that_was_not_read_stands_in_for_no_record(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    _none(g, p.entry_id, NO_RECORD["500"])
    with pytest.raises(it.GatewayError):
        g.r.book.sync_open(p)
    assert _pages(g) == [] and p.trade_id not in g.r.book.unreadable
