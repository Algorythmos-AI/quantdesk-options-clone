"""An exit that has ended and whose record has only `codes` damaged: its legs say how it ended, and that is gone by. With anything
else damaged, or an exit that has not ended, it is waited for: no second exit goes out on a guess. Tests named `guard_` pass
without the change."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests.rig import Rig
from tests.scenario import ROOT
from tests.test_t3_m3_blind_exit import _healthy, _poll
from tests.test_unreadable_record import _pages, _record

LEG: dict[str, Any] = {"kind": "exit", "state": "canceled", "broker_status": "canceled", "filled_qty": 0}
SOLD: dict[str, Any] = {**LEG, "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 0.95}
DONE: dict[str, Any] = {"kind": "exit", "status": "accepted", "state": "done", "avg_entry": None, "filled_qty": 0}
CODES: list[Any] = ["x", None, {}, True]


def _sent(tmp: Path) -> tuple[Rig, OptionPlan]:
    g, p = _healthy(tmp)
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["exit"]
    return g, p


def _later(g: Rig, polls: int = 12) -> None:
    for _ in range(polls):
        g.quote(1.0, age_s=-9)
        _poll(g)


@pytest.mark.parametrize(
    ("name", "state", "sold"),
    [("filled", "filled", 1), ("sell_refused_by_broker", "cancelled", 0), ("timed_out_reprotected", "cancelled", 0)],
)
def test_the_answers_recorded_of_the_order_service_say_how_it_ended(name: str, state: str, sold: int) -> None:
    body = json.loads((ROOT / "tests" / "fixtures" / "execution" / f"intent_exit_{name}.json").read_text())
    with pytest.raises(it.RecordUnreadable) as e:
        it.parse_status("x", {**body.get("body", body), "codes": "x"})
    assert e.value.ended and e.value.known is not None
    assert (e.value.known.state, e.value.known.filled_qty) == (state, sold)


@pytest.mark.parametrize("codes", CODES, ids=str)
def test_one_that_sold_closes_the_trade(tmp_path: Path, codes: Any) -> None:
    g, p = _sent(tmp_path)
    _record(g, p.exit_ids[-1], **{**DONE, "codes": codes, "legs": [SOLD]})
    g.gw.positions = []
    _later(g, 1)
    assert (p.state, p.exit_fill, p.own_qty) == ("closed", 0.95, 0) and g.gw.kinds() == ["exit"]
    assert len(_pages(g)) == 1


@pytest.mark.parametrize("codes", CODES, ids=str)
def test_one_that_sold_nothing_is_followed_by_the_next(tmp_path: Path, codes: Any) -> None:
    """No sooner than `exit_resend_s` after it, as after any exit that ended."""
    g, p = _sent(tmp_path)
    first = p.exit_ids[-1]
    _record(g, first, **{**DONE, "codes": codes, "legs": [LEG]})
    wait = dt.timedelta(seconds=float(g.r.cfg["exits"]["exit_resend_s"]))
    began = g.clock.t
    while len(p.exit_ids) == 1 and g.clock.t - began < 3 * wait:
        _later(g, 1)
    assert g.gw.kinds() == ["exit", "exit"] and p.exit_ids[0] == first != p.exit_ids[1]
    assert g.clock.t - began >= wait - dt.timedelta(seconds=10) and g.gw.sent[-1]["qty"] == 1


@pytest.mark.parametrize(
    "over",
    [
        {"legs": None},
        {"legs": {}},
        {"legs": []},
        {"legs": ["x"]},
        {"legs": [LEG, "x"]},
        {"legs": [{**LEG, "filled_qty": "x"}]},
        {"legs": [{**LEG, "filled_qty": None}]},
        {"legs": [{k: v for k, v in LEG.items() if k != "filled_qty"}]},
        {"legs": [{**SOLD, "filled_qty": 0}]},
        {"legs": [{**SOLD, "avg_price": "x"}]},
        {"legs": [{**SOLD, "avg_price": "x"}], "codes": []},
        {"legs": [{**SOLD, "avg_price": None}]},
        {"legs": [{**SOLD, "avg_price": float("nan")}]},
        {"legs": [{**SOLD, "avg_price": 0}]},
        {"legs": [LEG, {**SOLD, "avg_price": "x"}]},
        {"legs": [{**LEG, "state": "new", "broker_status": "new"}]},
        {"legs": [LEG], "state": "working"},
        {"legs": [LEG], "state": "unknown"},
        {"legs": [LEG], "status": "refused"},
        {"legs": [LEG], "filled_qty": "x"},
    ],
    ids=str,
)
def test_anything_less_is_waited_for(tmp_path: Path, over: dict[str, Any]) -> None:
    g, p = _sent(tmp_path)
    _record(g, p.exit_ids[-1], **{**DONE, "codes": "x", **over})
    _later(g)
    assert g.gw.kinds() == ["exit"] and p.state == "exiting" and len(_pages(g)) == 1


def test_guard_a_record_without_legs_is_waited_for(tmp_path: Path) -> None:
    g, p = _sent(tmp_path)
    _record(g, p.exit_ids[-1], **{**DONE, "codes": "x"}, legs="x")
    _later(g)
    assert g.gw.kinds() == ["exit"] and p.state == "exiting"
