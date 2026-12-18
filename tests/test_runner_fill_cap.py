"""The fill-over-cap latch (#718) through a whole session on the ported suites' scripted world: a fill above the premium
cap closes the trade at once as an operational exit and keeps entries off for the rest of the day, across a restart.
The paper desk's runner suites at the base of the port held no test of this latch; it is written here beside them."""

from __future__ import annotations

from pathlib import Path

from tests.ported.world import CFG, World, at, run_until


def _over_cap(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.b.entry_fill = float(CFG["contract"]["max_ask"]) + 0.20  # the gateway reports a fill its limit should not allow
    w.m.bid_fn = lambda t: float(CFG["contract"]["max_ask"]) + 0.10  # and the contract trades there
    return w


def test_a_fill_above_the_premium_cap_is_closed_at_once_and_turns_entries_off(tmp_path: Path) -> None:
    w = _over_cap(tmp_path)
    r = w.make()
    w.m.now = at("09:25")
    assert r.arm()
    run_until(r, w.m, w.b, at("10:26", 10))
    (p,) = r.today()
    assert r.off.get("fill-over-cap") == "a fill above the premium cap"
    assert p.exit_reason == "operational"
    exits = [s for s in w.b.sent if s["kind"] != "entry"]
    assert [s["kind"] for s in exits] == ["flatten"]  # a forced exit (collared_exit), sent on the fill's own poll
    run_until(r, w.m, w.b, at("10:27"))
    assert p.state == "closed" and len(w.b.buys()) == 1


def test_the_fill_over_cap_latch_survives_a_restart(tmp_path: Path) -> None:
    w = _over_cap(tmp_path)
    r = w.make()
    w.m.now = at("09:25")
    r.arm()
    run_until(r, w.m, w.b, at("10:27"))
    again = w.make()
    assert again.arm() is False and "fill-over-cap" in again.off  # read back from today's plans (runner.arm)
