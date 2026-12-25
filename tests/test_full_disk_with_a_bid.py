"""A disk that takes no write never holds back an exit of a trade that has a bid. The save of the bid's marks (the best and the worst
bid, the breakeven mark) may fail: they stay in memory, the poll goes on with the exit rules, and the save is tried again at the next
poll."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_exit_document import _file
from tests.test_t3_m3_blind_exit import _healthy, _poll


class Disk:
    """The plan files' disk: full from the save after the next `room` ones, until `full` is False again. `once`: how many of
    the next saves fail on a disk that is not full."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.full, self.room, self.failed, self.once = False, 0, 0, 0
        real = PlanStore.save

        def save(store: PlanStore, p: OptionPlan) -> None:
            if (self.full and self.room <= 0) or self.once > 0:
                self.once -= 1
                self.failed += 1
                raise OSError(28, "No space left on device")
            self.room -= 1
            real(store, p)

        mp.setattr(PlanStore, "save", save)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


def _go(g: Rig, bid: float | None, polls: int = 1) -> int:
    """How many of the polls failed."""
    failed = 0
    for _ in range(polls):
        g.data.quote_snaps = {}
        if bid is not None:
            g.quote(bid, age_s=-9)
        try:
            _poll(g)
        except OSError:
            failed += 1
    return failed


def _errors(g: Rig) -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == "manage_error"]


def _pages(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "trade-error" in k]


def _to(g: Rig, hhmm: str) -> None:
    g.clock.t = sc.at(hhmm) - dt.timedelta(seconds=10)


def _case(g: Rig, p: OptionPlan, why: str) -> float:
    """Put the trade one poll before the exit `why`, and give the bid of that poll."""
    if why in ("flatten", "flatten-under-a-kill"):
        _to(g, "15:10")
        g.gw.kill_state = 1 if why.endswith("kill") else 0
        return 1.6
    if why == "time":
        assert p.filled_at is not None
        g.clock.t = dt.datetime.fromisoformat(p.filled_at) + dt.timedelta(minutes=5)
        return 1.5
    if why == "day-loss":
        g.r.lim = dataclasses.replace(g.r.lim, day_loss_latch=20.0)
        return 1.3
    return {"premium": 1.0, "target": 2.4}[why]


WHY = ["premium", "target", "time", "day-loss", "flatten", "flatten-under-a-kill"]


def _terms(doc: dict[str, Any]) -> tuple[Any, ...]:
    return doc["kind"], doc["reason_code"], doc["qty"], doc["order"]


@pytest.mark.parametrize("why", WHY)
def test_every_exit_with_a_bid_goes_out_on_a_full_disk(tmp_path: Path, disk: Disk, why: str) -> None:
    """Decided in the poll that is due, on the terms of a good disk; sent once its own save has failed, always under one id."""
    good, q = _healthy(tmp_path / "good")
    _go(good, _case(good, q, why))
    (want,) = good.gw.sent
    g, p = _healthy(tmp_path / "full")
    bid = _case(g, p, why)
    disk.full = True
    assert _go(g, bid) == 1
    assert (p.state, p.exit_reason) == ("exiting", q.exit_reason) and g.gw.sent == []
    _go(g, bid, 2)
    assert [_terms(d) for d in g.gw.sent] == [_terms(want)]
    _go(g, bid, 9)
    assert len({d["intent_id"] for d in g.gw.sent}) == 1 == len(p.exit_ids) and len(_pages(g)) == 1


def test_the_gateways_own_close_on_a_kill_is_read_on_a_full_disk(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, gateway_close=(1, 1.2))
    g.gw.positions, g.gw.kill_state = [], 1
    disk.full = True
    _go(g, 1.6, 3)
    assert p.state == "closed" and p.exit_fill == 1.2 and g.gw.sent == []


def test_the_breakeven_move_counts_though_it_could_not_be_saved(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    disk.full = True
    assert _go(g, 1.9) == 1
    assert p.breakeven and p.best_bid == 1.9 and p.state == "open"
    _go(g, 1.45, 3)
    assert p.exit_reason == "breakeven" and p.worst_bid == 1.45
    assert g.gw.kinds() == ["exit"] and len(p.exit_ids) == 1
    assert len([r for r in ledger.read(g.journal.path) if r["event"] == "breakeven"]) == 1


def test_a_poll_whose_save_fails_counts_as_failed_and_pages_once(tmp_path: Path, disk: Disk) -> None:
    g, p = _healthy(tmp_path)
    disk.full = True
    assert _go(g, 1.6, 4) == 4
    assert p.state == "open" and g.gw.sent == [] and len(_errors(g)) == 4 and len(_pages(g)) == 1
    assert _errors(g)[0]["trade_id"] == p.trade_id and "OSError" in _errors(g)[0]["error"]


@pytest.mark.parametrize("then", [1.6, None])
def test_the_next_poll_saves_what_was_kept_in_memory(tmp_path: Path, disk: Disk, then: float | None) -> None:
    """Also when that poll has no bid, and a halt holds its exit back."""
    g, p = _healthy(tmp_path)
    disk.full = True
    _go(g, 1.9)
    assert _file(g, p)["best_bid"] != 1.9 and not _file(g, p)["breakeven"]
    disk.full = False
    g.data.halts[p.root] = HaltState(True, g.clock.t)
    assert _go(g, then) == 0
    kept = _file(g, p)
    assert kept["best_bid"] == 1.9 and kept["breakeven"] is True and kept["state"] == p.state
    assert g.r.unsaved == set()


@pytest.mark.parametrize("full", range(6))
def test_a_disk_that_comes_back_in_the_middle_leaves_one_exit(tmp_path: Path, disk: Disk, full: int) -> None:
    g, p = _healthy(tmp_path)
    disk.full = True
    _go(g, 1.0, full)
    disk.full = False
    assert _go(g, 1.0, 3) == 0
    assert g.gw.sent and {d["intent_id"] for d in g.gw.sent} == set(p.exit_ids) and len(p.exit_ids) == 1
    kept = _file(g, p)
    assert kept["exit_ids"] == p.exit_ids and kept["worst_bid"] == 1.0 and kept["exit_reason"] == "premium"


def _again(tmp: Path, g: Rig) -> tuple[Rig, OptionPlan]:
    """A new engine over the same folder and the same order service."""
    new = Rig(tmp, "11:05")
    new.clock.t = g.clock.t
    new.gw = g.gw
    new.r.gateway = new.r.book.g = g.gw
    with contextlib.suppress(OSError):
        new.r.arm()
    (p,) = new.r.plans
    return new, p


def test_a_restart_on_a_full_disk_goes_on_from_the_last_saved_marks(tmp_path: Path, disk: Disk) -> None:
    """The breakeven mark and the best bid that were only in memory are lost: the trade is back on its first stop, and every exit
    goes out as before."""
    g, p = _healthy(tmp_path)
    disk.full = True
    _go(g, 1.9)
    assert p.breakeven
    g2, q = _again(tmp_path, g)
    assert q.state == "open" and not q.breakeven and q.best_bid == _file(g, p)["best_bid"] != 1.9
    _go(g2, 1.45, 3)
    assert q.state == "open" and g.gw.sent == []  # at breakeven it would be out
    _go(g2, 1.0, 3)
    assert q.exit_reason == "premium" and g.gw.kinds() == ["exit"] and len(q.exit_ids) == 1


def test_a_restart_on_a_full_disk_sets_the_breakeven_mark_again_when_the_bid_is_back(
    tmp_path: Path, disk: Disk
) -> None:
    g, _ = _healthy(tmp_path)
    disk.full = True
    _go(g, 1.9)
    g2, q = _again(tmp_path, g)
    _go(g2, 1.9)
    assert q.breakeven
    _go(g2, 1.45, 3)
    assert q.exit_reason == "breakeven" and g.gw.kinds() == ["exit"]


@pytest.mark.parametrize("stop", ["missing", "given_up"])
@pytest.mark.parametrize("at", ["11:00", "15:10"])
def test_a_trade_whose_stop_cannot_be_rested_is_closed_on_a_full_disk(
    tmp_path: Path, disk: Disk, stop: str, at: str
) -> None:
    """It has no stop at the broker: its exit is all it has. A stop the order service has given up is not waited for."""
    g, p = _healthy(tmp_path)
    _to(g, at)
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView(stop))
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, False, p.entry_id)]
    disk.full = True
    _go(g, 1.6, 4 if stop == "given_up" else 12)
    assert p.exit_reason == ("flatten" if at == "15:10" and stop == "missing" else "protect-failed")
    assert set(g.gw.kinds()) == {"flatten"} and len({d["intent_id"] for d in g.gw.sent}) == 1 == len(p.exit_ids)
