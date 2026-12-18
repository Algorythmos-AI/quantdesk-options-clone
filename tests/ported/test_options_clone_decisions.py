# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_decisions.py; changes: the scripted world of tests/ported/world.py, the entries-off file for the kill file, the gateway's refusal for the broker's, the quote age key renamed, record ids removed, the dashboard test not carried
"""The options clone's decision log says why a signal was refused and whether its contract's greeks were modelled
(logging only: no gate, threshold or exit changes). Same scripted market and paper gateway as the session tests."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

from quantdesk_options_clone import chain, decide
from quantdesk_options_clone.marketdata import DataError
from tests.ported.world import CFG, DAY, LIM, OI_CFG, YYMMDD, World, at, run_until


def signal_row(w: World) -> dict[str, Any]:
    (row,) = [d for d in w.decisions() if d.get("signals")]
    return row


def session(w: World, cfg: dict[str, Any] = CFG) -> Any:
    r = w.make(cfg)
    w.m.now = at("09:25")
    r.arm()
    return r


def entries_off(w: World) -> None:
    """Item 7: the engine's own switch, the local `entries_off` file, stands where the paper desk's KILL file stood."""
    w.state.mkdir(parents=True, exist_ok=True)
    (w.state / "entries_off").write_text("x")


def test_a_signal_refused_by_the_entries_off_file_names_it_and_its_contract_expiry_and_modelled_flag(world):
    entries_off(world)
    r = session(world)
    run_until(r, world.m, world.b, at("10:27"))
    row = signal_row(world)
    (s,) = row["signals"]
    assert row["action"] == "signal-refused"
    # arm also turns entries off for the file (runner.arm), so the general off-switch refuses after it
    assert s["reason"] == "entries-off-file" and s["failed"] == ["entries-off-file", "off"] and s["why"] == {}
    assert s["contract"] == {"expiry": DAY.isoformat(), "modelled": False, "delta": pytest.approx(0.5, abs=0.2)}


def test_a_contract_with_no_feed_greeks_is_logged_as_modelled_when_entered(world):
    world.m.feed_greeks = False
    r = session(world)
    run_until(r, world.m, world.b, at("10:26", 10))
    row = signal_row(world)
    (s,) = row["signals"]
    assert row["action"] == "entered" and s["reason"] is None and s["failed"] == []
    assert s["contract"]["modelled"] is True and s["contract"]["expiry"] == DAY.isoformat()


def test_a_contract_refusal_names_the_nearest_contracts_reason_and_numbers(world):
    world.m.oi = 10
    r = session(world, OI_CFG)
    run_until(r, world.m, world.b, at("10:27"))
    (s,) = signal_row(world)["signals"]
    assert s["reason"] == "open-interest-below-floor" and s["failed"] == ["contract"]
    assert s["why"]["open_interest"] == 10 and s["why"]["min"] == float(OI_CFG["contract"]["min_open_interest"])
    assert s["why"]["candidates"] > 1
    assert s["contract"]["expiry"] == DAY.isoformat() and s["contract"]["modelled"] is False
    assert s["contract_miss"]["reason"] == "open-interest-below-floor" and s["contract_miss"]["open_interest"] == 10


def test_a_contract_miss_is_kept_when_an_earlier_gate_refused_first(world):
    entries_off(world)
    world.m.oi = 10
    r = session(world, OI_CFG)
    run_until(r, world.m, world.b, at("10:27"))
    (s,) = signal_row(world)["signals"]
    assert s["reason"] == "entries-off-file" and s["failed"] == ["entries-off-file", "off", "contract"]
    assert s["why"] == {}
    miss = s["contract_miss"]
    assert miss["reason"] == "open-interest-below-floor" and miss["expiry"] == DAY.isoformat()
    assert miss["open_interest"] == 10 and miss["min"] == float(OI_CFG["contract"]["min_open_interest"])
    assert miss["candidates"] > 1


def test_no_contract_miss_is_logged_when_a_contract_passed(world):
    entries_off(world)
    r = session(world)
    run_until(r, world.m, world.b, at("10:27"))
    (s,) = signal_row(world)["signals"]
    assert s["failed"] == ["entries-off-file", "off"] and "contract_miss" not in s


def test_a_guard_refusal_is_logged_as_entry_refused_with_the_guards_code(world):
    r = world.make()
    r.book.lim = dataclasses.replace(LIM, max_entries_per_day=0)
    world.m.now = at("09:25")
    r.arm()
    run_until(r, world.m, world.b, at("10:26", 10))
    (p,) = r.today()
    assert p.state == "rejected" and world.b.sent == []
    row = signal_row(world)
    (s,) = row["signals"]
    assert row["action"] == "entry-refused"
    assert s["reason"] == "guard-max-entries" and s["failed"] == ["guard"] and s["why"] == {"entries": 0, "max": 0}
    assert s["contract"]["expiry"] == DAY.isoformat() and s["contract"]["modelled"] is False


def test_a_gateway_refusal_is_logged_as_entry_refused_with_its_code(world):
    """Item 11: what the paper desk's broker refused, the gateway refuses here, and its code is the reason."""
    world.b.refuse = "OUTSIDE_BUDGET"
    r = session(world)
    run_until(r, world.m, world.b, at("10:26", 10))
    row = signal_row(world)
    (s,) = row["signals"]
    assert row["action"] == "entry-refused" and s["reason"] == "OUTSIDE_BUDGET" and s["failed"] == ["gateway"]


def test_pick_reports_the_nearest_refused_contract_and_its_delta_against_the_floor():
    now = dt.datetime.combine(DAY, dt.time(10, 0), dt.UTC)
    c = {**CFG["contract"], "quote_max_age_s": 5}
    # blocking_quote_check: a quote market-data does not call usable is refused before its delta is looked at
    q = [
        chain.Quote(
            chain.Contract(f"SPY{YYMMDD}C{k * 1000:08d}", "SPY", DAY, "call", float(k)),
            0.10,
            0.11,
            now,
            0.05,
            0.2,
            1e5,
            True,
            True,
        )
        for k in (590, 600)
    ]
    got = chain.pick(q, "SPY", "call", DAY, 580.0, now, c, {}, set(), late=False)
    assert got.quote is None and got.reasons == {"delta-below-floor": 2}
    assert got.miss == {
        "reason": "delta-below-floor",
        "expiry": DAY.isoformat(),
        "modelled": True,
        "delta": 0.05,
        "floor": float(c["min_delta"]),
    }


def test_a_fault_in_the_decision_log_never_costs_the_entry(world, monkeypatch):
    r = session(world)

    def broken(*a):
        raise KeyError("x")

    monkeypatch.setattr(decide, "refusal", broken)
    run_until(r, world.m, world.b, at("10:26", 10))
    (p,) = r.today()
    assert p.state == "open"
    (s,) = signal_row(world)["signals"]
    assert "reason" not in s and s["log_fault"] == "KeyError"


def test_a_signal_refused_because_the_chain_could_not_be_read_blames_the_chain_not_reach(world):
    """No chain, so no volatility, so the reach gate cannot pass: the reason is the chain (logging only, the same
    refusal as before)."""
    r = session(world)

    def chain_down(root, expiry):
        raise DataError("chain unavailable")

    world.m.chain = chain_down
    run_until(r, world.m, world.b, at("10:27"))
    row = signal_row(world)
    (s,) = row["signals"]
    assert row["action"] == "signal-refused" and r.today() == []
    assert s["reason"] == "chain-unavailable" and "reach" in s["failed"] and "contract" in s["failed"]
    assert s["why"]["remaining_move"] is None
