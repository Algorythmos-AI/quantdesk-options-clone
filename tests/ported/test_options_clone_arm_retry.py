# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_arm_retry.py; changes: the gateway part of arm replaces the broker part, the scripted world of tests/ported/world.py, record ids removed, the options-level test not carried
"""Retrying what failed at arm. Whichever part failed (reaching the gateway, or reading the levels) is tried once a
minute up to 09:58 while open trades keep being managed; plans are loaded once only. If it has not come back by then, a
single page goes out and no entry is taken that day. Runs in the session tests' scripted world."""

from __future__ import annotations

from typing import Any

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.marketdata import DataError
from quantdesk_options_clone.runner import Runner
from tests.ported.world import World, at, events, run_until


def failing_reconcile(r: Runner, w: World, until: str | None) -> list[str]:
    """The gateway part of arm (`connect_at_arm`: the account, then each loaded plan resolved by id) failing."""
    real = r.book.reconcile_plans
    calls: list[str] = []

    def reconcile(plans):
        calls.append(w.m.now.strftime("%H:%M:%S"))
        if until is None or w.m.now < at(until):
            raise it.GatewayError("gateway answered 503")
        return real(plans)

    r.book.reconcile_plans = reconcile
    return calls


def failing_levels(r: Runner, w: World, until: str | None) -> list[str]:
    """The world's prepare, failing the way the real one does (no names, `levels` off and kept for the retry)."""
    real = r.prepare
    calls: list[str] = []

    def prepare():
        calls.append(w.m.now.strftime("%H:%M:%S"))
        if until is None or w.m.now < at(until):
            r.off["levels"] = "levels unavailable"
            r.arm_failed["levels"] = DataError("bars unavailable")
            return
        real()

    r.prepare = prepare
    return calls


def failure_pages(w: World) -> list[str]:
    return [k for k in w.pages if not k.startswith("options-clone:entry-")]


def test_a_gateway_that_comes_back_before_0958_arms_the_day_and_it_trades(world):
    w = world
    r = w.make()
    calls = failing_reconcile(r, w, "09:40")
    w.m.now = at("09:25")
    assert r.arm() is False and r.off == {"gateway": "gateway unreachable at arm"} and not r.names
    assert not events(w.rows, "armed")
    run_until(r, w.m, w.b, at("10:27"))
    (back,) = events(w.rows, "arm_retry")
    assert back["recovered"] == ["gateway"] and back["still"] == [] and back["off"] == [] and back["names"] == ["SPY"]
    assert back["tries"] == len(calls) and 15 <= back["tries"] <= 17  # once a minute, 09:25 to 09:40
    (armed,) = events(w.rows, "armed")
    assert armed["off"] == [] and armed["names"] == ["SPY"]
    assert failure_pages(w) == []  # no failure page
    (p,) = r.today()
    assert p.signal_bar == "10:26" and p.state == "open"


def test_levels_that_come_back_before_0958_turn_entries_back_on(world):
    w = world
    r = w.make()
    calls = failing_levels(r, w, "09:33")
    w.m.now = at("09:25")
    assert r.arm() is False and r.off == {"levels": "levels unavailable"}
    run_until(r, w.m, w.b, at("10:27"))
    (back,) = events(w.rows, "arm_retry")
    assert back["recovered"] == ["levels"] and back["off"] == [] and len(calls) == back["tries"]
    assert len(events(w.rows, "armed")) == 1  # the arm line is not written twice
    (p,) = r.today()
    assert p.signal_bar == "10:26"


def test_still_failing_at_0958_pages_once_and_stops_trying(world):
    w = world
    r = w.make()
    calls = failing_reconcile(r, w, None)
    w.m.now = at("09:25")
    assert r.arm() is False
    run_until(r, w.m, w.b, at("09:57", 50))
    assert "options-clone:arm-gateway" not in w.pages
    run_until(r, w.m, w.b, at("10:40"))
    assert w.pages.count("options-clone:arm-gateway") == 1
    (gave,) = events(w.rows, "arm_retry")
    assert gave["gave_up"] and gave["still"] == ["gateway"] and gave["tries"] == len(calls)
    assert max(calls) < "09:59"  # no try after the deadline
    assert r.off == {"gateway": "gateway unreachable at arm"} and r.today() == []


def test_a_retry_never_reads_the_plans_again(world):
    w = world
    r = w.make()
    failing_reconcile(r, w, "09:30")
    loads: list[int] = []
    real_load = r.store.load_all
    r.store.load_all = lambda: loads.append(1) or real_load()
    w.m.now = at("09:25")
    r.arm()
    run_until(r, w.m, w.b, at("09:45"))
    assert loads == [1] and len(events(w.rows, "arm_retry")) == 1


def test_the_gateway_back_but_levels_failing_then_back_is_two_recoveries(world):
    w = world
    r = w.make()
    failing_reconcile(r, w, "09:30")
    failing_levels(r, w, "09:40")
    w.m.now = at("09:25")
    r.arm()
    run_until(r, w.m, w.b, at("09:50"))
    got = events(w.rows, "arm_retry")
    assert [(x["recovered"], x["still"]) for x in got] == [(["gateway"], ["levels"]), (["levels"], [])]
    assert r.off == {} and r.names


def test_an_unexpected_error_in_a_retry_gives_up_without_costing_the_poll(world):
    w = world
    r = w.make()
    failing_reconcile(r, w, None)
    w.m.now = at("09:25")
    r.arm()

    def boom():
        raise RuntimeError("bug")

    r.connect_at_arm = boom
    run_until(r, w.m, w.b, at("09:30"))  # step() never raised
    (fault,) = events(w.rows, "arm_retry_fault")
    assert fault["error"] == "RuntimeError"
    assert r.arm_gave_up and "options-clone:arm-gateway" in w.pages
    assert r.off == {"gateway": "gateway unreachable at arm"}  # entries stay off


def test_an_arm_after_0958_that_fails_pages_at_once_and_never_retries(world):
    w = world
    r = w.make()
    calls = failing_reconcile(r, w, "10:31")
    w.m.now = at("10:30")  # a restart after the deadline
    assert r.arm() is False and r.arm_gave_up
    assert w.pages == ["options-clone:arm-gateway"]
    run_until(r, w.m, w.b, at("10:40"))
    assert calls == ["10:30:00"] and r.off == {"gateway": "gateway unreachable at arm"}


def test_with_the_whole_gateway_down_the_0958_page_still_goes_out(world):
    """step's own "three polls in a row" page fires first; the give-up page must not be swallowed by it."""
    w = world
    r = w.make()
    failing_reconcile(r, w, None)

    def down() -> Any:
        if w.m.now < at("10:05"):
            raise it.GatewayError("down")

    w.b.account_fn = down
    w.m.now = at("09:25")
    assert r.arm() is False
    run_until(r, w.m, w.b, at("09:59"))
    assert "options-clone:gateway" in w.pages and "options-clone:arm-gateway" in w.pages
    (gave,) = events(w.rows, "arm_retry")
    assert gave["gave_up"]
