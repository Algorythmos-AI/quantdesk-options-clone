"""An old broker positions read alone does not page at once: the flat check asks again at each poll for at most 60 s, and
the first answer on a fresh read decides. A read from before the engine's last exit counts as old. Anything else that is not
flat pages at the first answer that shows it. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import session_job
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.plan import PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_session_end_flat import HELD, Job, not_flat_pages, one_check, with_open_plan

CHECK = sc.at("15:20")
UNPLANNED = ["options-clone:not-flat-unplanned"]


def _s(seconds: float) -> dt.timedelta:
    return dt.timedelta(seconds=seconds)


class Killed(BaseException):
    """The process is stopped from outside."""


def _reads(job: Job, read_at: Callable[[dt.datetime], dt.datetime | None]) -> list[dt.datetime]:
    """The gateway's last good positions read, from the time it is asked. Returns when the flat check asked."""
    asked: list[dt.datetime] = []
    real = job.gw.account

    def account() -> it.AccountView:
        if job.clock.t >= CHECK:
            asked.append(job.clock.t)
        return dataclasses.replace(real(), positions_read_at=read_at(job.clock.t))

    job.gw.account = account  # type: ignore[method-assign]
    return asked


def _old_until(fresh_from: dt.datetime) -> Callable[[dt.datetime], dt.datetime]:
    return lambda now: now if now >= fresh_from else now - _s(11.0)


def _never(now: dt.datetime) -> dt.datetime:
    return now - _s(11.0)


def test_a_fresh_read_at_the_second_poll_is_flat_without_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(tmp_path, monkeypatch)
    asked = _reads(job, _old_until(CHECK + _s(1)))
    check, end = one_check(job.run())
    assert check["flat"] is True and end["flat_at_check"] is True and not_flat_pages(job) == []
    assert len(asked) == 2 and job.clock.t < CHECK + _s(60)


def test_a_read_from_before_the_last_exit_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    p = Rig(tmp_path / "rig", "15:19").open_plan()
    p.state, p.recorded, p.exit_sent_at = "closed", True, (CHECK - _s(4)).isoformat()
    PlanStore(tmp_path / "state" / "plans").save(p)
    asked = _reads(job, lambda now: now - _s(5))
    check, _ = one_check(job.run())
    assert check["flat"] is True and not_flat_pages(job) == [] and len(asked) == 2


def test_a_trade_that_closes_in_the_poll_of_the_check_waits_for_a_fresh_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poll itself runs the check here, not the job after its loop. No plan is active after it: the wait goes on."""
    job = Job(tmp_path, monkeypatch)
    with_open_plan(job, tmp_path)

    def tick() -> None:
        if job.clock.t >= CHECK:
            last = str(job.gw.sent[-1]["intent_id"])
            job.gw.statuses[last] = it.IntentStatus(last, "filled", 1, 1.4, job.clock.t.isoformat())
            job.gw.positions = []

    monkeypatch.setattr(job, "tick", tick)
    _reads(job, _old_until(CHECK + _s(25)))
    check, end = one_check(job.run())
    assert check["flat"] is True and end["flat_at_check"] is True and not_flat_pages(job) == []
    assert CHECK + _s(25) <= job.clock.t < CHECK + _s(60)


def test_a_read_still_old_after_60_s_pages_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    asked = _reads(job, _never)
    check, end = one_check(job.run())
    assert check["flat"] is False and end["flat_at_check"] is False and not_flat_pages(job) == UNPLANNED
    assert len(asked) > 2 and job.clock.t == asked[-1] == CHECK + _s(60)


@pytest.mark.parametrize("shown", ["a-position", "unclean", "no-read-time", "unreadable"])
def test_anything_else_shown_while_waiting_pages_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    job = Job(tmp_path, monkeypatch)

    def tick() -> None:
        if job.clock.t > CHECK:
            job.gw.positions = [HELD] if shown == "a-position" else []
            job.gw.ok, job.gw.account_down = shown != "unclean", shown == "unreadable"

    monkeypatch.setattr(job, "tick", tick)
    asked = _reads(job, lambda now: None if shown == "no-read-time" and now > CHECK else _never(now))
    check, _ = one_check(job.run())
    assert check["flat"] is False and not_flat_pages(job) == UNPLANNED
    assert len(asked) == 2 and job.clock.t == asked[1]


@pytest.mark.parametrize("shown", ["a-position", "unclean", "no-read-time"])
def test_guard_anything_else_shown_at_the_first_answer_pages_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    job = Job(tmp_path, monkeypatch)
    job.gw.positions, job.gw.ok = [HELD] if shown == "a-position" else [], shown != "unclean"
    asked = _reads(job, lambda now: None if shown == "no-read-time" else _never(now))
    check, _ = one_check(job.run())
    assert check["flat"] is False and not_flat_pages(job) == UNPLANNED and asked == [CHECK] and job.clock.t == CHECK


@pytest.mark.parametrize("fresh", [True, False])
def test_a_restart_while_waiting_does_not_start_the_60_s_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh: bool
) -> None:
    job = Job(tmp_path, monkeypatch)
    monkeypatch.setattr(
        session_job, "Journal", lambda path: Journal(path, now=job.clock)
    )  # its times are the session's

    def killed() -> None:
        if job.clock.t >= CHECK + _s(30):
            raise Killed

    monkeypatch.setattr(job, "tick", killed)
    _reads(job, _old_until(CHECK + _s(45)) if fresh else _never)
    with pytest.raises(Killed):
        job.run()
    assert not_flat_pages(job) == []
    monkeypatch.setattr(job, "tick", lambda: None)
    rows: list[dict[str, Any]] = job.run()
    check, _ = one_check(rows)
    assert check["flat"] is fresh and not_flat_pages(job) == ([] if fresh else UNPLANNED)
    assert job.clock.t < CHECK + _s(60) if fresh else job.clock.t == CHECK + _s(60)
