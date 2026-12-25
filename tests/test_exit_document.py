"""The document of an exit is on disk with its id, in one write, so an exit whose post never happened can always be posted. An id
that has no document was never posted: the exit is made again on the same terms."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import _healthy, _poll


def _file(g: Rig, p: OptionPlan) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(g.r.store.path(p.trade_id).read_text())
    return doc


def _go(g: Rig, polls: int = 1, bid: float | None = 1.0) -> None:
    for _ in range(polls):
        g.data.quote_snaps = {}
        if bid is not None:
            g.quote(bid, age_s=-9)
        _poll(g)


def test_no_write_holds_an_id_without_its_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g, _ = _healthy(tmp_path)
    save, seen = PlanStore.save, list[bool]()

    def checked(self: PlanStore, q: OptionPlan) -> None:
        save(self, q)
        kept = _file(g, q)
        seen.append(set(kept["exit_ids"]) <= set(kept["sent_docs"]))

    monkeypatch.setattr(PlanStore, "save", checked)
    _go(g)
    assert g.gw.kinds() == ["exit"] and seen and all(seen)


@pytest.mark.parametrize("full", [1, 2, 3])
@pytest.mark.parametrize("bid", [1.6, None])
def test_the_forced_close_goes_out_once_the_disk_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: int, bid: float | None
) -> None:
    g, p = _healthy(tmp_path)
    g.clock.t = sc.at("15:10") - dt.timedelta(seconds=10)
    before = p.seq

    def no_space(_self: PlanStore, _p: OptionPlan) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as mp:
        mp.setattr(PlanStore, "save", no_space)
        for _ in range(full):
            with contextlib.suppress(OSError):
                _go(g, 1, bid)
    _go(g, 2, bid)
    assert g.gw.kinds()[0] == "flatten"
    assert len({d["intent_id"] for d in g.gw.sent}) == 1 == len(p.exit_ids) and p.seq == before + 1


def test_an_id_without_a_document_is_made_again_on_the_same_terms(tmp_path: Path) -> None:
    """As an engine before this rule could leave it on disk."""
    g, p = _healthy(tmp_path)
    p.state, p.exit_reason, p.exit_ids = "exiting", "premium", [p.entry_id[:-1] + "e"]
    p.exit_sent_at = g.clock.t.isoformat()
    _go(g)
    (doc,) = g.gw.sent
    assert doc["kind"] == "exit" and doc["qty"] == 1 and p.exit_ids == [doc["intent_id"]]
    fresh, q = _healthy(tmp_path / "fresh")
    _go(fresh)
    assert doc["reason_code"] == fresh.gw.sent[0]["reason_code"] and doc["order"] == fresh.gw.sent[0]["order"]
    assert q.exit_ids


@pytest.mark.parametrize("state", ["pending", "working", "unread"])
def test_guard_an_id_the_order_service_knows_is_never_made_again(tmp_path: Path, state: str) -> None:
    g, p = _healthy(tmp_path)
    p.state, p.exit_reason, p.exit_ids = "exiting", "premium", [p.entry_id[:-1] + "e"]
    real = g.gw.status

    def status(intent: str) -> it.IntentStatus:
        if intent != p.exit_ids[0]:
            return real(intent)
        if state == "unread":
            raise it.GatewayError("status read: http 500")
        return it.IntentStatus(intent, state)

    setattr(g.gw, "status", status)
    _go(g, 12)
    assert g.gw.sent == [] and len(p.exit_ids) == 1


def test_guard_an_exit_that_could_not_be_saved_goes_out_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On purpose, and the one exception to "saved before it is sent". The poll whose save of the exit failed sends nothing. A later
    one reads the exit by its id, is told that it is not known, and posts it, though the disk still takes no write. (With no quote:
    with one, the poll ends at its own save of the bid.)"""
    g, p = _healthy(tmp_path)
    g.r.store.save(p)

    def no_space(_self: PlanStore, _p: OptionPlan) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(PlanStore, "save", no_space)
    for _ in range(12):
        with contextlib.suppress(OSError):
            _go(g, 1, None)
    assert g.gw.sent and {d["intent_id"] for d in g.gw.sent} == set(p.exit_ids) and len(p.exit_ids) == 1
    assert _file(g, p)["exit_ids"] == []
