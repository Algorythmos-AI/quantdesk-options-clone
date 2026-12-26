"""A positions read from before the last post of an exit does not prove the account flat, also when that post was the same exit
sent again and the engine has been restarted since."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_flat_check_read_age import _answers, _check, _s, _utc
from tests.test_flat_check_wait import Killed

CHECK = sc.at("15:20")


def _sent_again(tmp: Path, lost: bool = False, took_s: float = 0.0) -> tuple[Rig, dt.datetime]:
    """A flatten of 15:17 whose outcome stayed unknown, sent again at 15:19:55, and the engine restarted at 15:20 with the
    plan on the disk. Returns the new process and when the second send began."""
    old = Rig(tmp / "old", "15:17")
    p, submit = old.open_plan(), old.gw.submit
    old.gw.lose_sends = True
    old.r.exit(p, "operational", old.clock.t, 1.5)
    first = p.exit_sent_at
    old.clock.t = again = CHECK - _s(5)
    old.gw.lose_sends = lost

    def slow(intent: object) -> it.Ack:
        old.clock.advance(took_s)
        return submit(intent)  # type: ignore[arg-type]

    setattr(old.gw, "submit", slow)
    old.r.exit(p, "operational", old.clock.t, 1.5)
    assert len(old.gw.sent) == 2 and old.gw.sent[0] == old.gw.sent[1] and p.exit_sent_at == first
    p.state = "closed"  # read from its own record after that
    old.r.store.save(p)
    new = Rig(tmp / "new", "15:20")
    new.r.plans = PlanStore(tmp / "old" / "state" / "plans").load_all()
    return new, again


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("took_s", [0.0, 5.0])
def test_a_read_from_before_an_exit_was_sent_again_proves_nothing_after_a_restart(
    tmp_path: Path, lost: bool, took_s: float
) -> None:
    g, again = _sent_again(tmp_path, lost, took_s)
    _answers(g, positions_read_at=_utc(again + _s(took_s - 0.1)))
    assert _check(g)["flat"] is False


def test_guard_a_read_from_after_it_is_flat(tmp_path: Path) -> None:
    g, again = _sent_again(tmp_path, took_s=5.0)
    _answers(g, positions_read_at=_utc(again + _s(5.0)))
    assert _check(g)["flat"] is True


def test_an_engine_killed_while_it_sends_again_knows_that_it_did(tmp_path: Path) -> None:
    g = Rig(tmp_path, "15:17")
    p = g.open_plan()
    g.gw.lose_sends = True
    g.r.exit(p, "operational", g.clock.t, 1.5)
    g.clock.t = CHECK - _s(5)

    def killed(_intent: object) -> it.Ack:
        raise Killed

    setattr(g.gw, "submit", killed)
    with pytest.raises(Killed):
        g.r.exit(p, "operational", g.clock.t, 1.5)
    (q,) = PlanStore(tmp_path / "state" / "plans").load_all()
    assert dt.datetime.fromisoformat(q.exit_posted_at) == CHECK - _s(5)
    assert dt.datetime.fromisoformat(q.exit_sent_at) == sc.at("15:17", 2)  # what the resend and stuck timers count from


def test_a_disk_that_takes_no_write_holds_back_no_exit_that_is_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = Rig(tmp_path, "15:17")
    p = g.open_plan()
    g.gw.lose_sends = True
    g.r.exit(p, "operational", g.clock.t, 1.5)
    g.gw.lose_sends = False

    def full(_p: OptionPlan) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(g.r.store, "save", full)
    g.clock.advance(10)
    g.r.exit(p, "operational", g.clock.t, 1.5)
    assert len(g.gw.sent) == 2 and dt.datetime.fromisoformat(p.exit_posted_at) == g.clock.t


def test_guard_a_plan_file_from_before_this_field_is_read(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    g.r.store.save(p)
    f = g.r.store.path(p.trade_id)
    f.write_text("\n".join(x for x in f.read_text().splitlines() if "exit_posted_at" not in x))
    (q,) = g.r.store.load_all()
    assert q == p
