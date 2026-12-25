"""A value of a wrong type inside a plan file that is valid JSON is a damaged file, for that plan only: the other trade is
closed on time, one page goes out, and new entries stay off."""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import edges as e
from tests.rig import Rig

OTHER = "QQQ261204C00100000"
TYPES = {f.name: str(f.type) for f in fields(OptionPlan)}
TIMES = {n for n in TYPES if n.endswith("_at")} | {"unprotected_since"}
WRONG: list[Any] = [None, "x", -1, 1.5, True, [], {}, 1e400, 10**400, [1], {"x": 1}]


def _right(name: str, v: Any) -> bool:
    """Whether `v` is a value of the field's own type (a time that is not one is not)."""
    t = TYPES[name]
    if v is None:
        return "None" in t
    if name in TIMES or name in ("date", "trade_id", "state"):
        return False
    if t.startswith("str"):
        return isinstance(v, str)
    if t.startswith("bool"):
        return isinstance(v, bool)
    if t.startswith("int"):
        return type(v) is int and 0 <= v < 1_000_000
    if t.startswith("float"):
        return type(v) in (int, float) and abs(v) < 1e300
    return (
        (t.startswith("list") and v == [])
        or (t.startswith("dict") and v == {})
        or (t == "dict[str, int]" and v == {"x": 1})
    )


def _rig(tmp: Path, name: str, v: Any, state: str) -> tuple[Rig, str]:
    g = Rig(tmp, "15:11")
    a, b = g.open_plan(symbol=e.OCC_LATER, n=1), g.open_plan(symbol=OTHER, n=2)
    if state == "closed":
        a.state, a.exit_fill, a.exit_at, a.own_qty = "closed", 1.0, g.clock.t.isoformat(), 0
    g.r.store.save(a)
    g.r.store.save(b)
    f = g.r.store.path(a.trade_id)
    f.write_text(json.dumps({**json.loads(f.read_text()), name: v}))
    n = Rig(tmp, "15:11")
    n.gw.statuses = g.gw.statuses
    n.gw.positions = [
        it.HeldPosition(x.symbol, 1, "option", None, True, True, x.entry_id) for x in (a, b) if x.state == "open"
    ]
    n.minute_rows("15:11")
    return n, f.name


@pytest.mark.parametrize("state", ["open", "closed"])
@pytest.mark.parametrize("name", TYPES)
def test_it_is_that_plans_damage_and_no_other_trades(tmp_path: Path, name: str, state: str) -> None:
    for k, v in enumerate(WRONG):
        if _right(name, v):
            continue
        g, file = _rig(tmp_path / str(k), name, v, state)
        g.r.arm()
        g.r.step()
        assert g.r.store.damaged == [file], (name, v)
        assert [d["occ"] for d in g.gw.sent if d["kind"] == "flatten"] == [OTHER], (name, v)
        assert len([x for x in g.pages.keys() if "plans-unreadable" in x]) == 1 and "plans" in g.r.off


@pytest.mark.parametrize(
    "name, v",
    [
        ("notes", [["2026-12-02T11:00:00-05:00"]]),
        ("notes", [["x", "y"]]),
        ("notes", [[1, "lot-taken-by-hand"]]),
        ("filled_at", "2026-12-02T11:00:00"),
        ("exit_credits", {"x": "1"}),
        ("sent_docs", {"x": []}),
        ("exit_ids", [None]),
        ("signal_bar", "x"),
        ("symbol", "SPY"),
        ("entry_id", "x"),
    ],
)
def test_nor_does_a_damage_deeper_in_a_value_touch_the_other_trade(tmp_path: Path, name: str, v: Any) -> None:
    g, file = _rig(tmp_path, name, v, "open")
    g.r.arm()
    g.r.step()
    assert g.r.store.damaged == [file]
    assert [d["occ"] for d in g.gw.sent if d["kind"] == "flatten"] == [OTHER]


def test_guard_every_value_the_engine_writes_is_read_back(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "quoted_ask", 2, "open")  # a whole number is a price too
    g.r.arm()
    g.r.step()
    assert g.r.store.damaged == [] and len([d for d in g.gw.sent if d["kind"] == "flatten"]) == 2
    kept = [p.trade_id for p in g.r.store.load_all()]
    assert g.r.store.damaged == [] and len(kept) == 2


def test_guard_a_file_of_an_earlier_version_without_the_newer_fields_is_read(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "notes", [], "open")
    (f, *_) = sorted(g.r.store.root.glob("plan_*.json"))
    raw = json.loads(f.read_text())
    for name in ("exit_credits", "exit_settled", "exit_unsent", "exit_posted_at", "held_back"):
        raw.pop(name)
    f.write_text(json.dumps(raw))
    assert len(g.r.store.load_all()) == 2 and g.r.store.damaged == []
