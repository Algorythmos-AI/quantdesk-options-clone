"""The flat check (#717) says "flat" only on a broker positions read that is recent and later than the engine's last exit.

The gateway keeps the positions of its last good broker read and still answers while the broker cannot be read. Its state
says when that read was (`positions_read_at`; `as_of` is always the time of the answer). It polls every 2 s and calls
its own view stale after 10 s: that is the bound here. Tests named `guard_` pass without the change."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig

PAGE = "options-clone:not-flat-unplanned"


def _s(seconds: float) -> dt.timedelta:
    return dt.timedelta(seconds=seconds)


def _answers(g: Rig, ahead_s: float = 0.0, **over: Any) -> None:
    """The gateway's empty, clean state, on a clock `ahead_s` ahead of the engine's; `over` replaces keys."""

    def account() -> it.AccountView:
        body = {"as_of": (g.clock.t + _s(ahead_s)).astimezone(dt.UTC).isoformat(), "armed": True, "ledger_ok": True}
        return it.parse_state({**body, "positions": [], "reconcile": {"clean": True, "codes": []}, **over})

    def reconcile() -> it.Reconcile:  # the same gateway: the same clock
        return it.Reconcile(g.gw.ok, (), g.clock.t + _s(ahead_s))

    g.gw.account, g.gw.reconcile = account, reconcile  # type: ignore[method-assign]


def _utc(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat()


def _check(g: Rig) -> dict[str, Any]:
    sent = len(g.gw.sent)
    g.r.verify(g.clock.t)
    (rec,) = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"]
    assert g.r.flat is rec["flat"] and rec["account_read"] is True and len(g.gw.sent) == sent
    assert (PAGE in g.pages.keys()) is not rec["flat"]  # the page the check already has, and only when not flat
    return dict(rec)


@pytest.mark.parametrize("age_s", [0.0, 2.0, 10.0])
def test_guard_a_positions_read_inside_the_bound_is_flat(tmp_path: Path, age_s: float) -> None:
    g = Rig(tmp_path, "15:20")
    _answers(g, positions_read_at=_utc(g.clock.t - _s(age_s)))
    assert _check(g)["flat"] is True


@pytest.mark.parametrize("age_s", [10.000001, 11.0, 3600.0, -0.000001])  # the last: a read later than its own answer
def test_a_positions_read_outside_the_bound_is_not_proven_flat(tmp_path: Path, age_s: float) -> None:
    g = Rig(tmp_path, "15:20")
    _answers(g, positions_read_at=_utc(g.clock.t - _s(age_s)))
    assert _check(g)["flat"] is False


@pytest.mark.parametrize(
    "value", [None, "", "15:20", "2026-12-02T15:20:00", 1, True, [], {}, "9999-12-31T23:59:59-23:59"]
)
def test_a_positions_read_time_that_cannot_be_read_is_not_proven_flat(tmp_path: Path, value: Any) -> None:
    """Null: this gateway process has read no positions. The state itself stays readable: exits are managed on it."""
    g = Rig(tmp_path, "15:20")
    _answers(g, positions_read_at=value)
    assert _check(g)["flat"] is False


def test_a_gateway_that_does_not_send_the_time_is_not_proven_flat(tmp_path: Path) -> None:
    """The gateway that sends it is released before this engine: one that does not has been rolled back."""
    g = Rig(tmp_path, "15:20")
    _answers(g)
    assert _check(g)["flat"] is False


def _closed_by_an_exit(g: Rig, sent_s_ago: float) -> None:
    p = g.open_plan()
    p.state, p.exit_sent_at, g.gw.positions = "closed", (g.clock.t - _s(sent_s_ago)).isoformat(), []


@pytest.mark.parametrize("ahead_s", [0.0, 30.0, -30.0])  # the two clocks may differ: only the age crosses over
def test_a_positions_read_from_before_the_last_exit_is_not_proven_flat(tmp_path: Path, ahead_s: float) -> None:
    g = Rig(tmp_path, "15:20")
    _closed_by_an_exit(g, 4.0)
    _answers(g, ahead_s, positions_read_at=_utc(g.clock.t + _s(ahead_s - 5.0)))
    assert _check(g)["flat"] is False


@pytest.mark.parametrize("ahead_s", [0.0, 30.0, -30.0])
def test_guard_a_positions_read_from_after_the_last_exit_is_flat(tmp_path: Path, ahead_s: float) -> None:
    g = Rig(tmp_path, "15:20")
    _closed_by_an_exit(g, 4.0)
    _answers(g, ahead_s, positions_read_at=_utc(g.clock.t + _s(ahead_s - 3.0)))
    assert _check(g)["flat"] is True


@pytest.mark.parametrize("lost", [False, True])
def test_an_exit_counts_as_sent_when_its_send_ended_not_when_its_poll_began(tmp_path: Path, lost: bool) -> None:
    """The send took 5 s. The gateway read the broker 3 s into it: before it had the exit."""
    g = Rig(tmp_path, "15:20")
    p, start, submit = g.open_plan(), g.clock.t, g.gw.submit

    def slow(intent: Any) -> it.Ack:
        g.clock.advance(5.0)
        return submit(intent)

    g.gw.submit, g.gw.lose_sends = slow, lost  # type: ignore[method-assign]
    g.r.exit(p, "operational", start, 1.5)
    assert g.gw.kinds() == ["flatten"] and p.exit_sent_at == start.isoformat()
    p.state, g.gw.positions = "closed", []
    g.clock.advance(1.0)
    _answers(g, positions_read_at=_utc(start + _s(3.0)))
    assert _check(g)["flat"] is False


def test_guard_a_new_positions_read_never_hides_a_position_or_an_unclean_reconcile(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:20")
    row = {"asset_class": "option", "symbol": "SPY", "occ": sc.OCC, "qty": 1}
    _answers(g, positions=[row], positions_read_at=_utc(g.clock.t))
    assert _check(g)["flat"] is False
    g = Rig(tmp_path / "unclean", "15:20")
    _answers(g, positions_read_at=_utc(g.clock.t))
    g.gw.ok = False
    assert _check(g)["flat"] is False
