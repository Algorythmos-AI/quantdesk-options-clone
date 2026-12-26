"""A loss limit that was reached holds although the disk cannot write its latch: entries are off from that poll on, the poll goes on
to the flat check, and the latch is written, as of the first reaching, as soon as the disk takes it."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone.limits import Latches
from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests import scenario as sc
from tests.rig import Rig
from tests.test_full_disk_with_a_bid import _go, _to
from tests.test_t3_m3_blind_exit import _healthy

KINDS = {"day": "day_loss_latch", "week": "week_loss_latch", "drawdown": "drawdown_latch"}
LOW, BACK = 1.25, 1.6  # the open trade's bid: more than 20 dollars down, and up again


class LatchDisk:
    """The latches' disk, and with `plans` that of the plan files: it takes no write while `full`."""

    full = plans = False


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> LatchDisk:
    d, trip, save = LatchDisk(), Latches.trip, PlanStore.save

    def no_trip(self: Latches, kind: str, key: str, reason: str, at: dt.datetime) -> None:
        if d.full:
            raise OSError(28, "No space left on device")
        trip(self, kind, key, reason, at)

    def no_save(self: PlanStore, p: OptionPlan) -> None:
        if d.full and d.plans:
            raise OSError(28, "No space left on device")
        save(self, p)

    monkeypatch.setattr(Latches, "trip", no_trip)
    monkeypatch.setattr(PlanStore, "save", no_save)
    return d


def _limits(g: Rig, **at: Any) -> None:
    g.r.lim = g.r.book.lim = dataclasses.replace(g.r.lim, **at)


def _files(g: Rig) -> dict[str, Any]:
    root = g.r.latches.root
    return {f.name: json.loads(f.read_text()) for f in sorted(root.iterdir())} if root.exists() else {}


def _rows(g: Rig, event: str = "latched") -> list[dict[str, Any]]:
    return [dict(r) for r in ledger.read(g.journal.path) if r["event"] == event]


def _pages(g: Rig, key: str = "latched") -> int:
    return len([k for k in g.pages.keys() if key in k])


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("plans", [False, True])
def test_a_limit_reached_on_a_full_disk_holds_and_is_written_when_the_disk_is_back(
    tmp_path: Path, disk: LatchDisk, monkeypatch: pytest.MonkeyPatch, kind: str, plans: bool
) -> None:
    g, _ = _healthy(tmp_path)
    looked: list[Any] = []
    monkeypatch.setattr(g.r, "look_for_entries", lambda *a: looked.append(a))
    _limits(g, **{KINDS[kind]: 20.0})
    disk.full, disk.plans = True, plans
    assert _go(g, LOW) == 1
    reached = g.clock.t
    assert g.r.off["latch"] == f"{kind} latch" and g.r.context().latched == kind == g.r.latches.active(g.day)
    assert [r["kind"] for r in _rows(g)] == [kind] and _pages(g) == 1
    assert _go(g, BACK, 3) == 3  # the loss is gone, the limit was reached all the same
    assert _files(g) == {} and looked == [] and g.r.context().latched == kind
    disk.full = False
    assert _go(g, BACK, 2) == 0
    written = _files(g)
    assert list(written) == [kind] and dt.datetime.fromisoformat(written[kind]["at"]) == reached
    assert Latches(g.r.latches.root).active(g.day) == kind and "latch" in g.r.off
    assert len(_rows(g)) == 1 and _pages(g) == 1
    disk.full, disk.plans = True, False
    assert _go(g, BACK) == 0  # it is written once


@pytest.mark.parametrize("full", [1, 2, 3, 5])
@pytest.mark.parametrize(
    "bids",
    [
        [1.25, 1.05, 0.85, 1.6, 1.6, 1.6],  # the day's, then the week's, then the drawdown's
        [1.05, 1.6, 0.85, 1.6, 1.6, 1.6],  # the first two in one poll
        [0.85, 1.25, 1.05, 1.6, 1.6, 1.6],  # all in one: the drawdown stands for them
        [1.25, 1.6, 1.25, 1.05, 1.6, 1.6],  # the day's again: its first time stays
    ],
)
def test_the_files_are_those_of_a_good_disk(tmp_path: Path, disk: LatchDisk, bids: list[float], full: int) -> None:
    out = []
    for name in ("good", "full"):
        g, _ = _healthy(tmp_path / name)
        _limits(g, day_loss_latch=20.0, week_loss_latch=40.0, drawdown_latch=60.0)
        for n, bid in enumerate(bids):
            disk.full = name == "full" and n < full
            _go(g, bid)
        out.append((_files(g), g.r.off["latch"], [r["kind"] for r in _rows(g)], _pages(g)))
    assert out[0] == out[1] and out[0][0]


@pytest.mark.parametrize("kind", KINDS)
def test_the_poll_goes_on_to_the_flat_check_and_the_page_to_close_by_hand(
    tmp_path: Path, disk: LatchDisk, kind: str
) -> None:
    g, _ = _healthy(tmp_path)
    _to(g, "15:20")
    _limits(g, **{KINDS[kind]: 20.0})
    disk.full = True
    assert _go(g, LOW) == 1
    assert g.clock.t == sc.at("15:20") and len(_rows(g, "verify_flat")) == 1 and _pages(g, "not-flat") == 1
    _to(g, "15:25")
    assert _go(g, LOW) == 1
    assert _pages(g, "flatten-required") == 1 and len(_rows(g, "verify_flat")) == 1


def test_a_poll_without_the_account_writes_it_too(tmp_path: Path, disk: LatchDisk) -> None:
    g, _ = _healthy(tmp_path)
    _limits(g, week_loss_latch=20.0)
    disk.full = True
    _go(g, LOW)
    disk.full, g.gw.account_down = False, True
    _go(g, BACK)
    assert list(_files(g)) == ["week"]


def test_guard_a_latch_file_that_cannot_be_read_counts_as_before(tmp_path: Path, disk: LatchDisk) -> None:
    g, _ = _healthy(tmp_path)
    g.r.latches.root.mkdir(parents=True)
    (g.r.latches.root / "week").write_text("not json")
    assert _go(g, BACK) == 0
    assert g.r.off["latch"] == "week (unreadable latch file) latch"


def test_the_first_time_stands_beside_a_latch_file_that_cannot_be_read(tmp_path: Path, disk: LatchDisk) -> None:
    g, _ = _healthy(tmp_path)
    root = g.r.latches.root
    root.mkdir(parents=True)
    (root / "drawdown").write_text("not json")
    _limits(g, week_loss_latch=20.0)
    disk.full = True
    _go(g, LOW)
    reached = g.clock.t
    _go(g, LOW, 2)
    disk.full = False
    _go(g, BACK)
    assert dt.datetime.fromisoformat(json.loads((root / "week").read_text())["at"]) == reached
