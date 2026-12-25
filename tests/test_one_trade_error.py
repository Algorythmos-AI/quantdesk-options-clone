"""An error that no one expected, at one trade, stays with that trade: it is journaled and paged once, the next trades and the flat
check still run in that poll, and the poll still counts as failed. Tests named `guard_` pass without the change."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger, sanitise

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import runner
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_flat_check_expiry_flatten import SYMBOLS
from tests.test_session_end_flat import Job
from tests.test_t3_m3_blind_exit import _healthy, _poll

FAULTS: list[Exception] = [ValueError("a fault no one expected"), KeyError("x"), OSError("disk"), RuntimeError("y")]


def _two(g: Rig, fault: Exception) -> list[OptionPlan]:
    """Two open trades of which the first raises `fault` whenever its record is asked for."""
    plans = [g.open_plan(symbol, n=n + 1) for n, symbol in enumerate(SYMBOLS)]
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id) for p in plans]
    real = g.gw.status

    def status(intent: str) -> it.IntentStatus:
        if intent == plans[0].entry_id:
            raise fault
        return real(intent)

    setattr(g.gw, "status", status)
    return plans


def _rows(g: Rig, event: str) -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == event]


@pytest.mark.parametrize("fault", FAULTS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("at", ["15:10", "15:20"])
def test_the_next_trade_and_the_flat_check_still_run(tmp_path: Path, at: str, fault: Exception) -> None:
    g = Rig(tmp_path, at)
    first, second = _two(g, fault)
    for poll in range(3):
        with pytest.raises(type(fault)):  # the poll failed, as ever: the loop journals it and counts it
            g.r.step()
        g.clock.advance(10)
        g.gw.now = g.data.broker_time = g.clock.t
        assert len(_rows(g, "manage_error")) == poll + 1
    assert {d["occ"] for d in g.gw.sent if d["kind"] == "flatten"} >= {second.symbol}
    assert _rows(g, "manage_error")[0]["trade_id"] == first.trade_id
    assert type(fault).__name__ in _rows(g, "manage_error")[0]["error"]
    pages = [(k, m, prio) for k, _, m, prio in g.pages.texts if "trade-error" in k]
    assert len(pages) == 1 and pages[0][0].endswith(runner.trade_key(first.trade_id)) and pages[0][2] == 5
    assert sanitise.scrub(pages[0][1]) == pages[0][1]
    assert len(_rows(g, "verify_flat")) == (at == "15:20")


@pytest.mark.parametrize("at", ["15:10", "15:20"])
def test_a_pager_that_fails_on_it_stops_nothing_either(tmp_path: Path, at: str) -> None:
    g = Rig(tmp_path, at)
    _, second = _two(g, ValueError("a fault no one expected"))
    fire = g.pages.fire

    def no_pager(key: str, title: str, msg: str, prio: int = 4) -> None:
        if "trade-error" in key:
            raise RuntimeError("the pager is gone")
        fire(key, title, msg, prio)

    setattr(g.pages, "fire", no_pager)
    with pytest.raises(ValueError, match="no one expected"):
        g.r.step()
    assert second.symbol in {d["occ"] for d in g.gw.sent}
    assert _rows(g, "page_error")[0]["key"] == "trade-error" and len(_rows(g, "verify_flat")) == (at == "15:20")


def test_guard_the_loop_counts_and_pages_as_it_did(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch, "15:00")
    p = Rig(tmp_path / "rig", "15:00").open_plan()
    PlanStore(tmp_path / "state" / "plans").save(p)
    job.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id)]
    polls = [0]

    def status(_intent: str) -> it.IntentStatus:
        raise ValueError("a fault no one expected")

    def tick() -> None:
        polls[0] += 1
        if polls[0] == 1:
            setattr(job.gw, "status", status)
        if polls[0] == 6:
            job.clock.t = sc.at("16:06")

    monkeypatch.setattr(job, "tick", tick)
    rows = job.run()
    runs = [r["run"] for r in rows if r["event"] == "loop_error"]
    assert runs[:5] == [1, 2, 3, 4, 5] and sum("loop-error" in k for k in job.pages.keys()) == 1


@pytest.mark.parametrize("broken", ["exit_page", "write", "save"])
def test_a_loss_cools_the_name_down_whatever_fails_after_the_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    g, p = _healthy(tmp_path)
    done = it.ProtectionView("filled", 1, 1.05, None)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=done)
    g.gw.positions = []

    def fails(*_a: Any, **_k: Any) -> Any:
        raise OSError("a fault no one expected")

    real = g.r.write
    if broken == "save":
        monkeypatch.setattr(PlanStore, "save", fails)
    elif broken == "write":
        setattr(g.r, "write", lambda event, **k: fails() if event == "trade_closed" else real(event, **k))
    else:
        setattr(g.r, "exit_page", fails)
    with pytest.raises(OSError, match="no one expected"):
        _poll(g)
    minutes = float(g.r.cfg["day"]["name_cooldown_after_loss_min"])
    assert p.state == "closed" and g.r.losing_streak()[0] == 1
    assert g.r.names["SPY"].cooldown_until == g.clock.t + dt.timedelta(minutes=minutes)


@pytest.mark.parametrize("broken", ["exit_page", "save"])
def test_so_does_a_loss_found_by_the_flat_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    g, p = _healthy(tmp_path)
    g.quote(1.0, age_s=-9)
    _poll(g)
    xid = p.exit_ids[-1]
    g.gw.statuses[xid] = it.IntentStatus(xid, "filled", 1, 1.05)
    g.gw.positions = []

    def fails(*_a: Any, **_k: Any) -> Any:
        raise OSError("a fault no one expected")

    if broken == "save":
        monkeypatch.setattr(PlanStore, "save", fails)
    else:
        setattr(g.r, "exit_page", fails)
    with pytest.raises(OSError, match="no one expected"):
        g.r.verify(g.clock.t)
    assert p.state == "closed" and g.r.names["SPY"].cooldown_until is not None
