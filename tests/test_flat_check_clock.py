"""The 60 s for which the flat check asks again are 60 s whatever the wall clock does meanwhile."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantdesk_options_clone import session_job
from quantdesk_options_clone.journal import Journal
from tests import scenario as sc
from tests.rig import Rig
from tests.test_flat_check_read_age import _s
from tests.test_flat_check_wait import Killed, _never, _reads
from tests.test_session_end_flat import Job, not_flat_pages, one_check

CHECK = sc.at("15:20")
UNPLANNED = ["options-clone:not-flat-unplanned"]


@pytest.mark.parametrize("step_s", [-1800.0, -30.0, 30.0, 1800.0])
def test_the_wait_is_60_s_when_the_wall_clock_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step_s: float
) -> None:
    job = Job(tmp_path, monkeypatch)
    began = job.clock.steady()
    stepped: list[float] = []

    def tick() -> None:
        if job.clock.t > CHECK and not stepped:
            job.clock.step(step_s)
            job.gw.now = job.clock.t  # one host: the order service's clock is set with it
            stepped.append(step_s)

    monkeypatch.setattr(job, "tick", tick)
    _reads(job, _never)
    check, _ = one_check(job.run())
    assert stepped and check["flat"] is False and not_flat_pages(job) == UNPLANNED
    assert job.clock.steady() - began == pytest.approx(60.0 + 60.0)  # from 15:19 to the check, and the wait


@pytest.mark.parametrize(("step_s", "waited_s"), [(-1800.0, 30.0 + 60.0), (0.0, 60.0), (1800.0, 30.0)])
def test_a_restart_after_a_clock_step_waits_60_s_more_at_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step_s: float, waited_s: float
) -> None:
    """The first moment is the journal's, on the wall clock: only this one difference is taken from it."""
    job = Job(tmp_path, monkeypatch)
    monkeypatch.setattr(session_job, "Journal", lambda path: Journal(path, now=job.clock))

    def killed() -> None:
        if job.clock.t >= CHECK + _s(30):
            raise Killed

    monkeypatch.setattr(job, "tick", killed)
    _reads(job, _never)
    with pytest.raises(Killed):
        job.run()
    job.clock.step(step_s)
    monkeypatch.setattr(job, "tick", lambda: None)
    at_restart = job.clock.steady()
    if step_s < 0:  # the session runs again up to its flat check
        at_restart += (CHECK - job.clock.t).total_seconds()
    check, _ = one_check(job.run())
    assert check["flat"] is False and not_flat_pages(job) == UNPLANNED
    assert job.clock.steady() - at_restart + 30.0 == pytest.approx(waited_s)


def test_a_restart_on_a_clock_before_the_first_moment_waits_60_s_and_no_longer(tmp_path: Path) -> None:
    for hhmm in ("15:25", "15:21"):  # the journal of the first process says 15:25
        g = Rig(tmp_path, hhmm)
        assert g.r.flat_wait_left(g.clock.t) == _s(60)
