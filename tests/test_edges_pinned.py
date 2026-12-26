"""Three lines that no other test held: the stamp of an exit is on disk before it is posted; a re-sent stop whose record says
nothing counts as working; and any error at one flatten of the flat check skips no other flatten."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig
from tests.test_flat_check_expiry_flatten import SYMBOLS
from tests.test_t3_m3_blind_exit import HEALTHY, _healthy, _poll

DUE = sc.at("15:10")


def _on_disk(g: Rig, p: OptionPlan) -> OptionPlan:
    (kept,) = [x for x in g.r.store.load_all() if x.trade_id == p.trade_id]
    return kept


@pytest.mark.parametrize("kind", ["exit", "flatten"])
def test_the_time_of_an_exit_is_on_disk_before_it_is_posted(tmp_path: Path, kind: str) -> None:
    """The engine may be killed while the order service has the exit: the flat check after a restart needs that time."""
    g, p = _healthy(tmp_path)
    seen: list[tuple[str, str]] = []
    submit = g.gw.submit

    def killed_here(intent: Any) -> it.Ack:
        seen.append((intent["kind"], _on_disk(g, p).exit_posted_at))
        return submit(intent)

    setattr(g.gw, "submit", killed_here)
    if kind == "flatten":
        g.clock.t = DUE - dt.timedelta(seconds=10)
    g.quote(HEALTHY if kind == "flatten" else 1.0, age_s=-9)
    _poll(g)
    assert seen == [(kind, g.clock.t.isoformat())]
    g.quote(1.0, age_s=-9)
    _poll(g)  # the order service does not know it: the same exit again, with its own time
    assert seen[1:] == [(kind, g.clock.t.isoformat())]


def test_a_sent_stop_whose_record_says_nothing_is_not_sent_again(tmp_path: Path) -> None:
    g, p = _healthy(tmp_path)
    p.protect_id, p.protect_sent = p.entry_id[:-1] + "f", 1
    p.protect_sent_at = (g.clock.t - dt.timedelta(minutes=10)).isoformat()
    g.gw.statuses[p.entry_id] = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("none"))
    real = g.gw.status

    def status(intent: str) -> it.IntentStatus:
        if intent == p.protect_id:
            raise it.RecordUnreadable(None)
        return real(intent)

    setattr(g.gw, "status", status)
    for _ in range(9):
        g.quote(HEALTHY, age_s=-9)
        _poll(g)
    assert g.gw.sent == [] and p.state == "open" and p.protect_sent == 1


@pytest.mark.parametrize("fault", [ValueError("x"), OSError("disk"), KeyError("y")], ids=lambda e: type(e).__name__)
def test_any_error_at_one_flatten_of_the_check_skips_no_other(tmp_path: Path, fault: Exception) -> None:
    g = Rig(tmp_path, "15:20")
    plans = [g.open_plan(symbol, n=n + 1) for n, symbol in enumerate(SYMBOLS)]
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id) for p in plans]
    submit = g.gw.submit

    def broken(intent: Any) -> it.Ack:
        if intent["occ"] == SYMBOLS[0]:
            raise fault
        return submit(intent)

    setattr(g.gw, "submit", broken)
    with pytest.raises(type(fault)):
        g.r.verify(g.clock.t)
    assert [d["occ"] for d in g.gw.sent] == [SYMBOLS[1]]
