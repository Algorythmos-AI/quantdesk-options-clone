"""The end of a day whose entry has no record: the flat check rings for a lot, or for an account that is not known, and not for
an entry of which a fresh read shows nothing."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.runner import POSITIONS_READ_MAX_S
from tests import scenario as sc
from tests.test_entry_record_never_read import BAD, _rig
from tests.test_session_end_flat import HELD, Job, not_flat_pages, one_check


def _job(tmp: Path, mp: pytest.MonkeyPatch, how: str, held: bool) -> tuple[Job, str]:
    """A session job over the plan of an entry sent at 10:58; its order service answers for it with `how`."""
    g = _rig(tmp / "rig", how, held)
    job = Job(tmp, mp)
    job.gw.positions, job.gw.sent = g.gw.positions, g.gw.sent
    setattr(job.gw, "status", g.gw.status)
    (p,) = g.r.plans
    plans = tmp / "state" / "plans"
    plans.mkdir(parents=True)
    (plans / g.r.store.path(p.trade_id).name).write_bytes(g.r.store.path(p.trade_id).read_bytes())
    return job, p.trade_id


def _said(job: Job) -> list[tuple[str, int]]:
    return [(k, prio) for k, _, _, prio in job.pages.texts if "entry-outcome" in k]


@pytest.mark.parametrize("how", BAD)
def test_an_entry_with_no_record_and_an_empty_account_does_not_ring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    job, tid = _job(tmp_path, monkeypatch, how, held=False)
    check, _ = one_check(job.run())
    assert not_flat_pages(job) == [] and [prio for _, prio in _said(job)] == [3]
    assert check["flat"] is False and check["own_open"] and check["held"] == []  # its outcome is still not known


@pytest.mark.parametrize("how", BAD)
def test_guard_it_rings_when_the_account_holds_the_lot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    job, _ = _job(tmp_path, monkeypatch, how, held=True)
    one_check(job.run())
    assert not_flat_pages(job) == ["options-clone:not-flat"] and _said(job) == []


def test_guard_it_rings_when_the_account_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job, _ = _job(tmp_path, monkeypatch, "404", held=False)

    def tick() -> None:
        job.gw.account_down = job.clock.t >= sc.at("15:20")

    monkeypatch.setattr(job, "tick", tick)
    one_check(job.run())
    assert not_flat_pages(job) == ["options-clone:not-flat"] and _said(job) == []


def test_guard_it_rings_when_the_broker_read_stays_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job, _ = _job(tmp_path, monkeypatch, "404", held=False)
    real = job.gw.account

    def account() -> it.AccountView:
        a = real()
        return dataclasses.replace(a, positions_read_at=a.as_of - dt.timedelta(seconds=POSITIONS_READ_MAX_S + 30))

    setattr(job.gw, "account", account)
    one_check(job.run())
    assert not_flat_pages(job) == ["options-clone:not-flat"] and _said(job) == []


def test_guard_another_position_still_rings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job, _ = _job(tmp_path, monkeypatch, "404", held=False)
    job.gw.positions = [HELD]
    one_check(job.run())
    assert not_flat_pages(job) == ["options-clone:not-flat-unplanned"]
