"""The order service counts an entry's time to live from its own receipt, so an entry whose answer was lost is not posted again
in the last 30 s before its end; until then the same intent may go again, under every check a new one must pass."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests.rig import Rig
from tests.test_runner_more import entering


def _at(tmp: Path, left: float) -> tuple[Rig, str]:
    """The entry was sent and its record is not found; `left` seconds before its end."""
    g = Rig(tmp, "10:58")
    iid = entering(g)
    (p,) = g.r.plans
    ttl = int(p.sent_docs[iid]["order"]["ttl_s"])
    g.clock.t = dt.datetime.fromisoformat(p.entry_sent_at) + dt.timedelta(seconds=ttl - left)
    g.sync()
    return g, iid


@pytest.mark.parametrize("left, again", [(60, True), (31, True), (30, False), (29, False), (10, False), (0, False)])
def test_no_repost_in_the_last_30_seconds(tmp_path: Path, left: float, again: bool) -> None:
    g, iid = _at(tmp_path, left)
    g.r.book.sync_entry(g.r.plans[0])
    assert [d["intent_id"] for d in g.gw.sent] == [iid] * (2 if again else 1)
    assert g.r.plans[0].state == "entering"


def test_nor_when_the_save_before_it_took_that_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g, iid = _at(tmp_path, 60)
    real = PlanStore.save

    def slow(self: PlanStore, p: OptionPlan) -> None:
        real(self, p)
        g.clock.advance(45)

    monkeypatch.setattr(PlanStore, "save", slow)
    g.r.book.sync_entry(g.r.plans[0])
    assert [d["intent_id"] for d in g.gw.sent] == [iid]


def test_nor_when_entries_were_turned_off_since(tmp_path: Path) -> None:
    g, iid = _at(tmp_path, 60)
    g.r.off["owner"] = "entries off"
    g.r.book.sync_entry(g.r.plans[0])
    assert [d["intent_id"] for d in g.gw.sent] == [iid]
