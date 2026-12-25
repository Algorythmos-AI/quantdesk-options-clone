"""No buy goes out once its deadline has come: the time is read again after every wait between the decision and the post. The
order service counts the entry's time to live from its own receipt, so that time is what is left at the post, never more."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ids, ledger

from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import edges as e
from tests.rig import Rig


def _rows(g: Rig, event: str) -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == event]


def _slow(g: Rig, monkeypatch: pytest.MonkeyPatch, where: str, seconds: float) -> None:
    """The call `where` takes `seconds`, once."""
    left = [seconds]

    def wait() -> None:
        g.clock.advance(left[0])
        left[0] = 0.0

    if where == "save":
        real_save = PlanStore.save

        def save(self: PlanStore, p: OptionPlan) -> None:
            real_save(self, p)
            if p.state == "entering":
                wait()

        monkeypatch.setattr(PlanStore, "save", save)
        return
    real = getattr(g.data, where)

    def read(*a: Any, **k: Any) -> Any:
        wait()
        return real(*a, **k)

    setattr(g.data, where, read)


def _poll(tmp: Path, mp: pytest.MonkeyPatch, where: str, seconds: float) -> tuple[Rig, dt.datetime, dict[str, Any]]:
    g = Rig(tmp, "11:00")
    g.clock.advance(3)
    e.ready(g)
    _slow(g, mp, where, seconds)
    rec = e.poll(g, mp)
    assert rec is not None and len(g.r.plans) == 1
    return g, g.r.entry_deadline(g.r.plans[0]), rec


WAITS = ["last_look", "save"]


@pytest.mark.parametrize("where", WAITS)
@pytest.mark.parametrize("over", [-0.5, 0.0, 2.0, 285.0])
def test_nothing_is_sent_at_its_deadline_or_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, over: float
) -> None:
    probe = Rig(tmp_path / "probe", "11:00")
    probe.clock.advance(3)
    e.ready(probe)
    e.poll(probe, monkeypatch)
    until = (probe.r.entry_deadline(probe.r.plans[0]) - probe.clock.t).total_seconds()
    g, ends, rec = _poll(tmp_path, monkeypatch, where, until + over)
    (p,) = g.r.plans
    assert g.clock.t == ends + dt.timedelta(seconds=over) and g.gw.sent == []
    assert p.state == "rejected" and rec["action"] == "entry-refused"
    assert e.line_reason(rec) == "guard-deadline-passed"
    assert [r["code"] for r in _rows(g, "entry_not_sent")] == ["deadline-passed"] and _rows(g, "entry_sent") == []
    assert [x.state for x in g.r.store.load_all()] == ["rejected"]
    c = g.r.context()
    assert not c.unknown_outstanding and c.orders_today == 0


@pytest.mark.parametrize("where", WAITS)
@pytest.mark.parametrize("seconds", [0.0, 0.4, 5.0, 60.0, 110.0])
def test_its_time_to_live_never_reaches_past_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, seconds: float
) -> None:
    """The document is on the disk before the post, whatever its save took: one intent, one count, under its own id."""
    g, ends, _ = _poll(tmp_path, monkeypatch, where, seconds)
    (sent,) = e.entries_sent(g)
    ttl = sent["order"]["ttl_s"]
    assert 1 <= ttl and g.clock.t + dt.timedelta(seconds=ttl) <= ends < g.clock.t + dt.timedelta(seconds=ttl + 2)
    ids.verify_intent_id(sent, session_date=g.day)
    (p,) = g.r.store.load_all()
    assert p.entry_id == sent["intent_id"] and p.sent_docs == {sent["intent_id"]: sent}
    assert g.r.context().orders_today == 1
