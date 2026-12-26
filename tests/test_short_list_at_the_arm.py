"""Two short lists in a row book a lot as taken by hand. A try of the arm that comes back does its read in the same poll as another:
the two are one. The read of a normal arm and that of the first poll after it are two."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantdesk_options_clone.plan import OptionPlan, PlanStore
from tests.rig import Rig
from tests.test_exit_document import _go
from tests.test_lot_taken_by_hand import _by_hand, _held, _lists, _rests


def _start(tmp: Path, empty: set[int], down: bool) -> tuple[Rig, OptionPlan]:
    """An engine that starts over a trade it still holds; `empty`: the reads of the account that list none of it."""
    before = Rig(tmp / "before", "09:32").open_plan()
    PlanStore(tmp / "state" / "plans").save(before)
    g = Rig(tmp, "09:32")
    _rests(g, before)
    g.gw.positions = _held(before)
    _lists(g, before, lambda n: n in empty)
    g.gw.account_down = down
    g.r.arm()
    g.gw.account_down = False
    (p,) = g.r.plans
    assert p.state == "open" and ("gateway" in g.r.arm_failed) is down
    return g, p


def _poll_with_the_try(g: Rig) -> None:
    """Read 1, the arm's own, failed. The try does read 2, and the same poll read 3."""
    g.clock.advance(61)
    _go(g, 1)
    assert "gateway" not in g.r.arm_failed


def test_the_try_and_its_poll_are_one_read(tmp_path: Path) -> None:
    g, p = _start(tmp_path, {2, 3}, down=True)
    _poll_with_the_try(g)
    assert p.active and _by_hand(g) == [] and g.gw.sent == []
    _go(g, 3)
    assert p.active and _by_hand(g) == [] and set(g.gw.kinds()) == {"exit"}


def test_guard_the_next_poll_is_the_second(tmp_path: Path) -> None:
    g, p = _start(tmp_path, {2, 3, 4}, down=True)
    _poll_with_the_try(g)
    assert p.active
    _go(g, 1)
    assert p.state == "unresolved" and len(_by_hand(g)) == 1 and g.gw.sent == []


@pytest.mark.parametrize("full", [2, 3])
def test_guard_a_full_list_at_either_of_the_two_starts_the_count_again(tmp_path: Path, full: int) -> None:
    g, p = _start(tmp_path, {2, 3, 4} - {full}, down=True)
    _poll_with_the_try(g)
    _go(g, 1)
    assert p.active is (full == 3)


def test_guard_a_normal_arm_and_the_first_poll_are_two(tmp_path: Path) -> None:
    g, p = _start(tmp_path, {1, 2}, down=False)
    _go(g, 1)
    assert p.state == "unresolved" and len(_by_hand(g)) == 1 and g.gw.sent == []
