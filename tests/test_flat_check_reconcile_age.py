"""The flat check's reconcile verdict counts only while it is recent, and nothing in its error path stops the session's end.

`GET /v1/reconcile/{engine}` answers `clean`, `codes` and `as_of`, the time of the broker view the verdict was made on; it
does not say when it answered. The state read just before it does (`as_of`), on the same clock: the verdict's age is
taken against that, plus the time that passed here between the two reads. An old one is asked again as an old positions read is.
Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig
from tests.test_clients import gw
from tests.test_session_end_flat import Job, not_flat_pages, one_check

CHECK = sc.at("15:20")
UNPLANNED = ["options-clone:not-flat-unplanned"]


def _s(seconds: float) -> dt.timedelta:
    return dt.timedelta(seconds=seconds)


def _verdicts(
    job: Job | Rig, as_of: Callable[[dt.datetime], Any], clean: bool = True, ahead_s: float = 0.0
) -> list[dt.datetime]:
    """The gateway's answers, on a clock `ahead_s` ahead of the engine's: a fresh, empty state, and a reconcile object with
    the `as_of` given (`...`: left out). Returns when the reconcile was asked."""
    asked: list[dt.datetime] = []
    real = job.gw.account

    def account() -> it.AccountView:
        now = job.clock.t + _s(ahead_s)
        return dataclasses.replace(real(), as_of=now, positions_read_at=now)

    def reconcile() -> it.Reconcile:
        asked.append(job.clock.t)
        at = as_of(job.clock.t + _s(ahead_s))
        body: dict[str, Any] = {"clean": clean, "codes": []}
        if at is not ...:
            body["as_of"] = at.isoformat() if isinstance(at, dt.datetime) else at
        return gw(lambda r: httpx.Response(200, content=json.dumps(body).encode())).reconcile()

    job.gw.account, job.gw.reconcile = account, reconcile  # type: ignore[method-assign]
    return asked


@pytest.mark.parametrize("ahead_s", [0.0, 30.0, -30.0])
@pytest.mark.parametrize("age_s", [0.0, 10.0])
def test_guard_a_clean_verdict_inside_the_bound_is_flat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_s: float, ahead_s: float
) -> None:
    job = Job(tmp_path, monkeypatch)
    _verdicts(job, lambda now: now - _s(age_s), ahead_s=ahead_s)
    check, _ = one_check(job.run())
    assert check["flat"] is True and not_flat_pages(job) == [] and job.clock.t == CHECK


@pytest.mark.parametrize("ahead_s", [0.0, 30.0, -30.0])
@pytest.mark.parametrize("age_s", [10.000001, 3600.0])
def test_a_clean_verdict_that_stays_old_pages_once_after_60_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_s: float, ahead_s: float
) -> None:
    job = Job(tmp_path, monkeypatch)
    _verdicts(job, lambda now: now - _s(age_s), ahead_s=ahead_s)
    check, end = one_check(job.run())
    assert check["flat"] is False and check["reconcile_clean"] is True and end["flat_at_check"] is False
    assert not_flat_pages(job) == UNPLANNED and job.clock.t == CHECK + _s(60)


def test_a_fresh_verdict_at_the_second_poll_is_flat_without_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(tmp_path, monkeypatch)
    asked = _verdicts(job, lambda now: now - _s(11.0 if now <= CHECK else 1.0))
    check, _ = one_check(job.run())
    assert check["flat"] is True and not_flat_pages(job) == [] and len(asked) == 2


@pytest.mark.parametrize("at", [..., None, "", "15:20", "2026-12-02T15:20:00", 1, [], "later"])
def test_a_verdict_without_a_time_that_can_be_read_pages_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: Any
) -> None:
    """Null: the gateway's process has had no view of the broker. `later`: a time after the answer itself."""
    job = Job(tmp_path, monkeypatch)
    _verdicts(job, lambda now: now + _s(1.0) if at == "later" else at)
    check, _ = one_check(job.run())
    assert check["flat"] is False and check["account_read"] is True
    assert not_flat_pages(job) == UNPLANNED and job.clock.t == CHECK


def test_guard_an_old_verdict_that_is_not_clean_pages_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    _verdicts(job, lambda now: now - _s(11.0), clean=False)
    check, _ = one_check(job.run())
    assert check["flat"] is False and not_flat_pages(job) == UNPLANNED and job.clock.t == CHECK


@pytest.mark.parametrize(("before_s", "flat"), [(5.0, True), (5.000001, False)])
def test_the_time_between_the_two_reads_counts_in_the_verdicts_age(tmp_path: Path, before_s: float, flat: bool) -> None:
    """The reconcile read took 5 s. Its view was `before_s` older than the state's answer."""
    g = Rig(tmp_path, "15:20")
    view = g.clock.t - _s(before_s)
    _verdicts(g, lambda now: view)
    read = g.gw.reconcile

    def slow() -> it.Reconcile:
        g.clock.advance(5.0)
        return read()

    g.gw.reconcile = slow  # type: ignore[method-assign]
    g.r.verify(g.clock.t)
    (rec,) = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"]
    assert rec["flat"] is flat


def test_a_pager_that_raises_on_the_failed_check_does_not_stop_the_session_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(tmp_path, monkeypatch)
    fire = job.pages.fire

    def broken() -> it.Reconcile:
        raise ValueError("a fault no one expected")

    def no_pager(key: str, title: str, msg: str, prio: int = 4) -> None:
        if "verify-flat-error" in key:
            raise RuntimeError("the pager is gone")
        fire(key, title, msg, prio)

    monkeypatch.setattr(job.gw, "reconcile", broken)
    monkeypatch.setattr(job.pages, "fire", no_pager)
    rows = job.run()
    names = [r["event"] for r in rows]
    assert names.count("session_end") == 1 and names.index("verify_flat_error") < names.index("session_end")
    (lost,) = [r for r in rows if r["event"] == "page_error"]
    assert lost["key"] == "verify-flat-error" and "RuntimeError" in lost["error"]
    assert rows[names.index("session_end")]["flat_at_check"] is None
