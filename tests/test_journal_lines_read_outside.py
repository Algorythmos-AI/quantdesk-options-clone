"""The host's own alarm reads these journal lines: `armed`, `no_session`, `verify_flat`, `session_end` and the `page` line of
unreadable plan files. Their names, keys and meanings are held here: `verify_flat` is written once, with the final
verdict, and `session_end` after it."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import session_job
from quantdesk_options_clone.journal import Journal
from tests import doubles as d
from tests import scenario as sc
from tests.test_session_end_flat import HALF_DAY, HELD, Job, one_check, with_open_plan

VERIFY = {"flat", "own_open", "held", "unplanned", "account_read", "reconcile_clean"}
END = {"trades", "day", "open", "flat_at_check"}


def _job(tmp: Path, mp: pytest.MonkeyPatch, hhmm: str = "15:19", day: dt.date = d.DAY) -> Job:
    job = Job(tmp, mp, hhmm, day)
    mp.setattr(session_job, "Journal", lambda path: Journal(path, now=job.clock))  # its times are the session's
    return job


def _signed_off(rows: list[dict[str, Any]], day: dt.date) -> tuple[dict[str, Any], dict[str, Any]]:
    """The day's `verify_flat` and `session_end`, whole and in order, the second the day's last word on the first."""
    check, end = one_check(rows)
    assert set(check) >= VERIFY and set(end) >= END
    assert type(check["flat"]) is bool and end["flat_at_check"] is check["flat"]
    assert type(check["own_open"]) is list and type(end["open"]) is list and type(check["unplanned"]) is int
    (armed,) = [r for r in rows if r["event"] == "armed"]
    assert armed["session"] == day.isoformat() and type(armed["half_day"]) is bool
    assert [r["event"] for r in rows if r["event"] == "no_session"] == []
    for r in (check, end):  # after 12:20 New York, on the day itself in UTC
        at = dt.datetime.fromisoformat(r["ts"]).astimezone(dt.UTC)
        assert at.date() == day and at.hour >= 16
    return check, end


@pytest.mark.parametrize(("day", "check_at"), [(d.DAY, "15:20"), (HALF_DAY, "12:20")])
def test_guard_a_full_day_without_a_trade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: dt.date, check_at: str
) -> None:
    job = _job(tmp_path, monkeypatch, "09:24", day)
    check, end = _signed_off(job.run(), day)
    assert check["flat"] is True and check["account_read"] is True and check["reconcile_clean"] is True
    assert check["own_open"] == [] and check["unplanned"] == 0 and end["open"] == []
    assert job.clock.t < sc.at(check_at, day=day) + dt.timedelta(seconds=15)


def test_guard_a_check_that_waited_for_a_fresh_read_writes_its_line_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job(tmp_path, monkeypatch)
    real = job.gw.account

    def old() -> it.AccountView:
        return dataclasses.replace(real(), positions_read_at=job.clock.t - dt.timedelta(seconds=11))

    job.gw.account = old  # type: ignore[method-assign]
    check, end = _signed_off(job.run(), d.DAY)
    assert check["flat"] is False and end["open"] == [] and job.clock.t == sc.at("15:21")


def test_guard_a_position_no_plan_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = _job(tmp_path, monkeypatch)
    job.gw.positions = [HELD]
    check, end = _signed_off(job.run(), d.DAY)
    assert check["flat"] is False and check["own_open"] == [] and check["unplanned"] == 1 and end["open"] == []


def test_guard_the_engines_own_trade_still_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its line is the check's, not the end's: the account was read, agreed with the broker and held only this."""
    job = _job(tmp_path, monkeypatch)
    trade = with_open_plan(job, tmp_path)
    check, end = _signed_off(job.run(), d.DAY)
    assert check["flat"] is False and check["own_open"] == [sc.OCC] and check["unplanned"] == 0
    assert check["account_read"] is True and check["reconcile_clean"] is True and end["open"] == [trade]


def test_guard_plan_files_that_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = _job(tmp_path, monkeypatch)
    plans = tmp_path / "state" / "plans"
    plans.mkdir(parents=True)
    (plans / "plan_x.json").write_text("{")
    rows = job.run()
    assert [r["key"] for r in rows if r["event"] == "page" and r["key"] == "plans-unreadable"] == ["plans-unreadable"]


def test_guard_a_day_without_a_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    day = dt.date(2026, 12, 5)  # a Saturday
    job = _job(tmp_path, monkeypatch, "09:24")
    job.day = day
    job.clock.t = sc.at("09:24", day=day)
    config = sc.ROOT / "config"
    assert session_job.run(config / "options_clone.yaml", config / "risk.yaml", tmp_path, config, day=day) == 0
    rows = [r for r in job.journal.path.read_text().splitlines() if '"no_session"' in r]
    assert len(rows) == 1 and f'"session":"{day.isoformat()}"' in rows[0]
