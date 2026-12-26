"""The edges of the flat check that no other test holds: which moment a read is set against, which exit counts, what its journal
line says of each read, how long the last wait is; and an answer to a sent intent of which only the HTTP code counts."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig
from tests.test_clients import entry, gw
from tests.test_flat_check_read_age import _s
from tests.test_flat_check_wait import _never, _reads
from tests.test_session_end_flat import Job, not_flat_pages, one_check

CHECK = sc.at("15:20")


def _state(g: Rig, read_age_s: float = 0.0, took_s: float = 0.0) -> None:
    """An empty state whose positions were read `read_age_s` before the answer, which came at the end of `took_s`."""

    def account() -> it.AccountView:
        g.clock.advance(took_s)
        now = g.clock.t
        return it.AccountView(now, True, True, True, (), (), positions_read_at=now - _s(read_age_s))

    setattr(g.gw, "account", account)


def _verdict(g: Rig, before_state_s: float = 0.0, took_s: float = 0.0, step_s: float = 0.0) -> None:
    """A clean verdict on a view of the broker `before_state_s` older than the state's answer, given at the end of `took_s`."""

    def reconcile() -> it.Reconcile:
        view = g.clock.t - _s(before_state_s)
        g.clock.advance(took_s)
        g.clock.step(step_s)
        return it.Reconcile(True, (), view)

    setattr(g.gw, "reconcile", reconcile)


def _exit_sent(g: Rig, before_s: float) -> None:
    p = g.open_plan()
    p.state, p.exit_sent_at, g.gw.positions = "closed", (g.clock.t - _s(before_s)).isoformat(), []


def _line(g: Rig) -> dict[str, Any]:
    g.r.verify(g.clock.t)
    (rec,) = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"]
    return dict(rec)


def test_a_read_of_the_very_moment_of_the_last_exit_counts(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    _exit_sent(g, 4.0)
    _state(g, read_age_s=4.0)
    _verdict(g)
    assert _line(g)["flat"] is True


def test_a_slow_state_answer_does_not_make_its_positions_read_later_than_the_exit(tmp_path: Path) -> None:
    """Exit, 1 s later the question, 5 s later the answer, of a read 2 s before it: it may have been given at once."""
    g = Rig(tmp_path, "15:20")
    _exit_sent(g, 1.0)
    _state(g, read_age_s=2.0, took_s=5.0)
    _verdict(g)
    rec = _line(g)
    assert rec["flat"] is False and rec["positions_read_proven"] is False


def test_a_wall_clock_set_back_between_the_two_reads_does_not_put_the_verdict_after_its_answer(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    _state(g)
    _verdict(g, step_s=-5.0)
    assert _line(g)["flat"] is True


def test_the_verdict_is_set_against_the_exit_at_the_moment_it_was_given(tmp_path: Path) -> None:
    """The exit 3 s before the state was read; the verdict 5 s after it, on a view 1 s older than the state: 2 s after the exit."""
    g = Rig(tmp_path, "15:20")
    _exit_sent(g, 3.0)
    _state(g)
    _verdict(g, before_state_s=1.0, took_s=5.0)
    rec = _line(g)
    assert rec["flat"] is True and rec["reconcile_read_proven"] is True


@pytest.mark.parametrize(("positions_s", "verdict_s"), [(0.0, 11.0), (11.0, 0.0), (0.0, 0.0), (11.0, 11.0)])
def test_the_journal_line_says_which_of_the_two_reads_was_proven(
    tmp_path: Path, positions_s: float, verdict_s: float
) -> None:
    g = Rig(tmp_path, "15:20")
    _state(g, read_age_s=positions_s)
    _verdict(g, before_state_s=verdict_s)
    rec = _line(g)
    assert (rec["positions_read_proven"], rec["reconcile_read_proven"]) == (positions_s == 0.0, verdict_s == 0.0)
    assert rec["flat"] is (positions_s == verdict_s == 0.0)


def test_an_exit_that_is_no_flatten_counts_from_the_end_of_its_send(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    p, start, submit = g.open_plan(), g.clock.t, g.gw.submit

    def slow(intent: Any) -> it.Ack:
        g.clock.advance(5.0)
        return submit(intent)

    setattr(g.gw, "submit", slow)
    g.r.exit(p, "premium", start, 1.5)
    assert g.gw.kinds() == ["exit"]
    p.state, g.gw.positions = "closed", []
    _state(g, read_age_s=2.0)  # 3 s into the send
    _verdict(g)
    assert _line(g)["flat"] is False


def test_the_last_wait_ends_at_the_60_s_not_a_whole_poll_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each state read takes 7 s, so the polls do not fall on the 60 s."""
    job = Job(tmp_path, monkeypatch)
    _reads(job, _never)
    old = job.gw.account
    slept: list[tuple[float, float]] = []

    def account() -> it.AccountView:
        if job.clock.t >= CHECK:
            job.clock.advance(7.0)
        return dataclasses.replace(old(), as_of=job.clock.t)

    def tick() -> None:
        assert job.runner is not None
        if job.runner.flat_wait_ends is not None:
            slept.append((job.clock.steady(), job.runner.flat_wait_ends))

    monkeypatch.setattr(job.gw, "account", account)
    monkeypatch.setattr(job, "tick", tick)
    check, _ = one_check(job.run())
    assert check["flat"] is False and len(not_flat_pages(job)) == 1
    woke, ends = slept[-1]
    assert len(slept) > 1 and woke == pytest.approx(ends)


@pytest.mark.parametrize(("http", "word"), [(200, "duplicate"), (202, "accepted")])
def test_nothing_else_of_an_answer_whose_codes_cannot_be_read_counts(http: int, word: str) -> None:
    body = json.dumps({"codes": "x", "status": "already_protected", "flat": False}).encode()
    ack = gw(lambda r: httpx.Response(http, content=body)).submit(entry())
    assert (ack.status, ack.codes, ack.flat) == (word, (), None)
