"""The flat check with trades still open on their expiry day: its page goes out before any flatten, each trade gets its own
flatten whatever happened to the page or to the trade before it, and the first error is raised once all of them were tried.
The gateway error here is a failed read of an earlier exit's record. Tests named `guard_` pass without the change."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig

PAGE = "options-clone:not-flat"
SYMBOLS = (sc.OCC, sc.OCC.replace("C", "P"))


def _two(tmp: Path, failing: tuple[int, ...], page_fails: bool = False) -> tuple[Rig, list[str]]:
    """Two open trades at 15:20; the record of the earlier exit of those in `failing` cannot be had. Returns what was done, in
    order: each page of the check, each flatten posted (`sent-0`), each record asked for in vain (`asked-0`)."""
    g, done = Rig(tmp, "15:20"), list[str]()
    plans = [g.open_plan(symbol, n=n + 1) for n, symbol in enumerate(SYMBOLS)]
    g.gw.positions = [it.HeldPosition(p.symbol, 1, "option", None, True, True, p.entry_id) for p in plans]
    exits = {}
    for n in failing:
        p = plans[n]
        p.state, p.exit_reason, p.exit_ids = "exiting", "premium", [p.entry_id[:-1] + "ef"[n]]
        exits[p.exit_ids[0]] = n
    status, submit, fire = g.gw.status, g.gw.submit, g.pages.fire

    def failing_status(intent: str) -> it.IntentStatus:
        if intent in exits:
            done.append(f"asked-{exits[intent]}")
            raise it.GatewayError(f"status read: trade {exits[intent]}")
        return status(intent)

    def noted_submit(intent: Any) -> it.Ack:
        done.append(f"sent-{SYMBOLS.index(intent['occ'])}")
        return submit(intent)

    def noted_fire(key: str, title: str, msg: str, prio: int = 4) -> None:
        if "not-flat" in key:
            done.append("page")
            if page_fails:
                raise RuntimeError("the pager is gone")
        fire(key, title, msg, prio)

    setattr(g.gw, "status", failing_status)
    setattr(g.gw, "submit", noted_submit)
    setattr(g.pages, "fire", noted_fire)
    return g, done


def _line(g: Rig) -> dict[str, Any]:
    (rec,) = [x for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"]
    return dict(rec)


def test_the_page_goes_out_before_the_flattens(tmp_path: Path) -> None:
    g, done = _two(tmp_path, ())
    g.r.verify(g.clock.t)
    assert done == ["page", "sent-0", "sent-1"] and g.gw.kinds() == ["flatten", "flatten"]
    assert _line(g)["own_open"] == sorted(SYMBOLS)


@pytest.mark.parametrize(
    ("failing", "tried"),
    [((0,), ["asked-0", "sent-1"]), ((1,), ["sent-0", "asked-1"]), ((0, 1), ["asked-0", "asked-1"])],
)
@pytest.mark.parametrize("page_fails", [False, True])
def test_an_error_at_one_trade_or_at_the_page_skips_no_other(
    tmp_path: Path, failing: tuple[int, ...], tried: list[str], page_fails: bool
) -> None:
    g, done = _two(tmp_path, failing, page_fails)
    first = "the pager is gone" if page_fails else f"trade {failing[0]}"
    with pytest.raises(RuntimeError, match=first):  # a GatewayError is one too
        g.r.verify(g.clock.t)
    assert done == ["page", *tried]
    rec = _line(g)
    assert rec["flat"] is False and rec["own_open"] == sorted(SYMBOLS) and g.r.flat is False


def test_a_page_that_fails_holds_back_no_flatten(tmp_path: Path) -> None:
    g, done = _two(tmp_path, (), page_fails=True)
    with pytest.raises(RuntimeError, match="the pager is gone"):
        g.r.verify(g.clock.t)
    assert done == ["page", "sent-0", "sent-1"]


def test_the_poll_of_the_check_fails_as_before_and_the_page_is_out(tmp_path: Path) -> None:
    """The session job journals and counts the poll's error. The next poll does not check, or page, again."""
    g, done = _two(tmp_path, (0, 1))
    g.minute_rows("15:20")
    for symbol in SYMBOLS:
        g.quote(1.6, symbol=symbol)
    with pytest.raises(it.GatewayError, match="trade 0"):
        g.r.step()
    assert g.pages.keys().count(PAGE) == 1 and _line(g)["flat"] is False
    g.clock.advance(10)
    g.sync()
    g.r.step()
    assert done.count("page") == 1 and _line(g)["flat"] is False


def test_guard_the_check_after_the_loop_pages_and_sends_nothing(tmp_path: Path) -> None:
    g, done = _two(tmp_path, ())
    g.r.verify(g.clock.t, ended=True)
    assert done == ["page"] and g.gw.sent == []
