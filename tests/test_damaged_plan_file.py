"""One plan file that cannot be read takes no other plan with it: every trade that can be read is managed and closed, while
new entries stay off, one page goes out, and the damaged file is left as it is."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import scenario as sc
from tests.rig import Rig

GOOD = '{"trade_id": "2026-11-02-O-1"'
DAMAGED = {
    "empty": b"",
    "cut": GOOD.encode(),
    "list": b"[]",
    "text": b'"x"',
    "fields": GOOD.encode() + b"}",
    "bytes": b"\xff\xfe\x00",
    "deep": b"[" * 100_000,
}


def _rig(tmp: Path, damage: bytes, name: str = "plan_2026-11-02-O-1.json") -> tuple[Rig, Path]:
    g = Rig(tmp)
    g.r.store.save(g.open_plan())
    bad = g.r.store.root / name
    bad.write_bytes(damage)
    n = Rig(tmp)
    n.gw = n.r.gateway = n.r.book.g = g.gw
    return n, bad


def _plan(**changes: object) -> bytes:
    g_plan = json.loads(PLAN)
    return json.dumps({**g_plan, **changes}).encode()


PLAN = json.dumps(
    {
        "trade_id": "2026-11-02-O-1",
        "date": "2026-11-02",
        "root": "SPY",
        "symbol": sc.OCC,
        "side": "call",
        "setup": "retest",
        "level": "PDH",
        "level_price": 99.5,
        "invalidation": 95.0,
        "next_level": None,
        "limit": 1.5,
        "quoted_ask": 1.5,
        "quote_age_s": 1.0,
        "signal_bar": "10:30",
        "state": "cancelled",
        "recorded": True,
    }
)


@pytest.mark.parametrize("how", DAMAGED)
@pytest.mark.parametrize(
    "name", ["plan_2026-11-02-O-1.json", "plan_2026-12-02-O-9.json"]
)  # before and after the good one
def test_the_open_trade_is_loaded_and_closed(tmp_path: Path, how: str, name: str) -> None:
    g, bad = _rig(tmp_path, DAMAGED[how], name)
    assert g.r.arm() is False
    assert [p.state for p in g.r.plans] == ["open"]
    assert "gateway" not in g.r.off and "plans" in g.r.off and g.r.context().entries_off
    assert len([k for k in g.pages.keys() if "plans-unreadable" in k]) == 1
    g.clock.t = sc.at("15:12")
    g.sync()
    g.quote(1.0)
    g.r.step()
    assert "flatten" in g.gw.kinds() and bad.read_bytes() == DAMAGED[how]
    assert "plans" in g.r.off  # until the next start with a good file


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "opne"},
        {"trade_id": "2026-12-02-O-1"},
        {"own_qty": "1"},
        {"exit_ids": None},
        {"date": "x"},
        {"notes": {}},
    ],
)
def test_a_file_that_reads_but_is_no_plan_is_damaged_too(tmp_path: Path, changes: dict[str, object]) -> None:
    """Taken as a plan, a wrong state would hide a trade, and a wrong type would stop every poll."""
    g, _ = _rig(tmp_path, _plan(**changes))
    g.r.arm()
    assert [p.trade_id for p in g.r.plans] == ["2026-12-02-O-1"] and g.r.plans[0].state == "open"
    assert "plans" in g.r.off


def test_guard_a_good_folder_turns_nothing_off(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, _plan())
    g.r.arm()
    assert len(g.r.plans) == 2 and "plans" not in g.r.off
    assert not [k for k in g.pages.keys() if "plans-unreadable" in k]


def test_the_page_names_no_file(tmp_path: Path) -> None:
    g, bad = _rig(tmp_path, b"")
    g.r.arm()
    ((_, title, msg, prio),) = [x for x in g.pages.texts if "plans-unreadable" in x[0]]
    assert bad.name not in title + msg and prio == 5
