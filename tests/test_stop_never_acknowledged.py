"""A stop sent again whose post was never acknowledged, and that the order service does not find. On its own day the trade waits, for
the stop may have sold the lot. From the next session on, with the entry's record good, two short lists of positions in a row book
the lot as taken by hand: such a stop must not keep a trade open on every later day. Tests named `guard_` pass without the change."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig
from tests.test_t3_m3_blind_exit import _healthy, _poll

NEXT = dt.date(2026, 12, 3)


def _entry(p: OptionPlan) -> it.IntentStatus:
    return it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("none"))


def _polls(g: Rig, n: int, bid: float | None = 1.6) -> None:
    for _ in range(n):
        g.data.quote_snaps = {}
        if bid is not None:
            g.quote(bid, age_s=-9)
        _poll(g)


def _by_hand(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "by-hand" in k]


def _lost(tmp: Path, how: str = "lost") -> OptionPlan:
    """The first day: the stop is sent again and `how` its post went; then the lot is gone from the account."""
    g, p = _healthy(tmp)
    assert isinstance(p, OptionPlan)
    g.r.store.save(p)
    g.gw.statuses[p.entry_id] = _entry(p)
    g.gw.lose_sends, g.gw.refuse = how == "lost", "ENGINE_KEY_INVALID" if how == "refused" else ""
    submit = g.gw.submit
    if how == "killed":  # in the middle of the post; the stop before this one was acknowledged
        p.protect_acked = True

        def dies(doc: Any) -> it.Ack:
            submit(doc)
            raise RuntimeError("stopped here")

        setattr(g.gw, "submit", dies)
        with pytest.raises(RuntimeError, match="stopped here"):
            _polls(g, 1)
        setattr(g.gw, "submit", submit)
    else:
        _polls(g, 1)
    assert g.gw.kinds() == ["protect"] and p.protect_id
    g.gw.lose_sends, g.gw.refuse = False, ""
    g.gw.positions = []
    _polls(g, 12, 1.0)
    assert p.state == "open" and g.gw.kinds() == ["protect"] and _by_hand(g) == []  # on its own day it waits
    return p


def _next_day(tmp: Path, p: OptionPlan) -> Rig:
    g = Rig(tmp, "09:20", NEXT)
    g.gw.positions = []
    g.gw.statuses[p.entry_id] = _entry(p)
    return g


def _run(g: Rig, polls: int) -> OptionPlan:
    g.r.arm()
    g.clock.t = sc.at("09:40", day=NEXT)
    _polls(g, polls, None)
    q: OptionPlan = g.r.plans[0]
    return q


@pytest.mark.parametrize("how", ["lost", "refused", "killed"])
def test_it_is_booked_as_taken_by_hand_in_the_next_session(tmp_path: Path, how: str) -> None:
    g = _next_day(tmp_path, _lost(tmp_path, how))
    q = _run(g, 6)
    assert q.state == "unresolved" and q.recorded and len(_by_hand(g)) == 1 and g.gw.sent == []
    assert not [k for k in g.pages.keys() if "protect-failed" in k]


def test_guard_one_short_list_of_the_next_session_does_not_do(tmp_path: Path) -> None:
    g = _next_day(tmp_path, _lost(tmp_path))
    real, start = g.gw.account, g.clock.t

    def account() -> it.AccountView:  # the broker was read once, at the arm
        return dataclasses.replace(real(), positions_read_at=start)

    setattr(g.gw, "account", account)
    assert _run(g, 6).state in ("open", "exiting") and _by_hand(g) == [] and g.gw.sent == []


@pytest.mark.parametrize("record", ["entry-500", "entry-404", "stop-500", "stop-acknowledged"])
def test_guard_it_goes_on_waiting_when_more_than_that_is_not_known(tmp_path: Path, record: str) -> None:
    p = _lost(tmp_path, "acknowledged" if record == "stop-acknowledged" else "lost")
    g = _next_day(tmp_path, p)
    real = g.gw.status

    def status(intent: str) -> it.IntentStatus:
        if intent == (p.entry_id if record.startswith("entry") else p.protect_id):
            if record.endswith("500"):
                raise it.GatewayError("status read: http 500")
            return it.IntentStatus(intent, "unknown")
        return real(intent)

    setattr(g.gw, "status", status)
    q = _run(g, 12)
    assert q.state in ("open", "exiting") and _by_hand(g) == [] and g.gw.sent == []


def test_guard_a_stop_that_turns_up_and_sold_the_lot_books_it(tmp_path: Path) -> None:
    p = _lost(tmp_path)
    g = _next_day(tmp_path, p)
    done: Any = it.IntentStatus(p.protect_id, "filled", 1, 1.05)
    g.gw.statuses[p.protect_id] = done
    q = _run(g, 2)
    assert (q.state, q.exit_fill) == ("closed", 1.05) and _by_hand(g) == []


def test_guard_while_the_lot_is_held_the_next_session_sends_its_stop_again(tmp_path: Path) -> None:
    p = _lost(tmp_path)
    g = _next_day(tmp_path, p)
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, False, p.entry_id)]
    p.unprotected_since = ""
    g.r.store.save(p)
    g.r.arm()
    assert g.gw.kinds() == ["protect"] and g.r.plans[0].active
