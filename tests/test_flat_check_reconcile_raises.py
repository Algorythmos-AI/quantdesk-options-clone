"""At 15:20 with a trade still open, a reconcile read that raises anything at all counts as not clean: the check is written, and its
page goes out, in that poll, not at the session's end."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_session_end_flat import Job, one_check

FAULTS: list[Exception] = [ValueError("a fault"), KeyError("x"), TypeError("y"), OSError("z"), RecursionError("deep")]


@pytest.mark.parametrize("which", ["reconcile", "account"])
@pytest.mark.parametrize("fault", FAULTS, ids=lambda e: type(e).__name__)
def test_the_page_goes_out_in_that_poll(tmp_path: Path, fault: Exception, which: str) -> None:
    g = Rig(tmp_path, "15:20")
    p = g.open_plan()

    def broken() -> Any:
        raise fault

    setattr(g.gw, which, broken)
    with pytest.raises(type(fault)):  # the poll failed, as ever: the loop journals it and counts it
        g.r.verify(g.clock.t, may_wait=True)
    (line,) = [r for r in ledger.read(g.journal.path) if r["event"] == "verify_flat"]
    assert line["flat"] is False and line["reconcile_clean"] is None and line["own_open"] == [p.symbol]
    assert g.r.flat is False and [k for k in g.pages.keys() if "not-flat" in k] == ["options-clone:not-flat"]
    assert g.gw.kinds() == ["flatten"]  # its own expiry-day flatten goes out all the same


def test_it_is_paged_at_1520_and_checked_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch, "15:18")
    p = Rig(tmp_path / "rig", "15:18").open_plan()
    job.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id)]
    PlanStore(tmp_path / "state" / "plans").save(p)
    at: dict[str, str] = {}

    def broken() -> it.Reconcile:
        raise ValueError("a fault no one expected")

    def tick() -> None:
        for k in job.pages.keys():
            at.setdefault(k, job.clock.t.strftime("%H:%M"))

    monkeypatch.setattr(job.gw, "reconcile", broken)
    monkeypatch.setattr(job, "tick", tick)
    rows = job.run()
    check, end = one_check(rows)
    assert check["flat"] is False and end["flat_at_check"] is False and at["options-clone:not-flat"] == "15:20"
    assert [r["run"] for r in rows if r["event"] == "loop_error"] == [1]
    assert job.clock.t >= sc.at("16:05")
