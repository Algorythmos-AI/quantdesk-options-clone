# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_session.py; changes: driven through market-data and gateway doubles (tests/ported/world.py), intents not orders, registered differences cited where a test adapts, record ids removed, dashboard and feed-guard tests not carried
"""The options clone's runner through whole sessions on a test clock, a scripted market and a paper gateway. Nothing here
reaches a network. Where this engine differs on purpose from the paper desk, the test holds the registered behaviour
(docs/differences.md, by code) and says so."""

from __future__ import annotations

import datetime as dt
import math
import re
import sys

import pytest

from quantdesk_options_clone import clone_names as cn
from quantdesk_options_clone import intents as it
from quantdesk_options_clone import levels as lv
from quantdesk_options_clone import session as sess
from quantdesk_options_clone.intraday import daily_raw
from quantdesk_options_clone.marketdata import DataError
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.runner import Name
from quantdesk_options_clone.setups import Mark
from tests.ported.world import (
    CFG,
    DAY,
    DESK,
    NEXT,
    NO_STANDING,
    OI_CFG,
    OPEN,
    PREV,
    SAME_DAY,
    YYMMDD,
    L,
    at,
    daily_rows,
    entered,
    events,
    run_until,
)

FRI = DAY + dt.timedelta(days=2)  # 2026-12-04, the week's Friday expiry


def page_name(key: str) -> str:
    """A page key's name, whichever form the runner gives it: `options-clone:<name>`, with or without a
    `:<session date>` suffix, or `options-clone-<name>-<session date>...`."""
    return re.sub(r"[-:]\d{4}-\d{2}-\d{2}.*$", "", re.sub(r"^options-clone[:-]", "", key))


# ---------------------------------------------------------------- the trade
def test_the_retest_is_entered_on_the_bar_that_completes_it_and_nowhere_else(world):
    r, p = entered(world)
    b = world["b"]
    # the ask (1.40) plus 2 % is 1.428, off the gateway's grid: the limit is the highest grid price within it (item 15)
    assert p.fill == pytest.approx(1.40) and p.limit == pytest.approx(1.40) and p.quoted_ask == pytest.approx(1.40)
    assert p.signal_bar == "10:26" and p.invalidation < L < p.next_level == NEXT
    # option_resting_stop: the stop rides on the entry intent and rests at the broker once it fills
    assert p.stop_price == pytest.approx(1.05) and b.resting(p.symbol)
    buys = b.buys()
    assert len(buys) == 1 and buys[0]["qty"] == 1 and buys[0]["protection"]["stop_price"] == pytest.approx(1.05)
    decisions = world.decisions()
    assert decisions[-1]["action"] == "entered" and decisions[-1]["bar"] == "10:26"
    assert all(d["action"] != "entered" for d in decisions[:-1])
    assert all(v["ok"] for v in decisions[-1]["signals"][0]["gates"].values())


def test_the_software_target_takes_profit_and_the_trade_is_booked_once(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 2.15
    run_until(r, world["m"], world["b"], at("10:27"))
    # collared_exit: the exit is a limit 3 % under the bid, filled at the bid
    assert p.state == "closed" and p.exit_reason == "target" and p.exit_fill == 2.15
    assert world["b"].pos[p.symbol] == 0
    (x,) = [s for s in world["b"].sent if s["kind"] == "exit"]
    assert x["order"]["type"] == "limit" and x["order"]["limit_price"] == pytest.approx(2.09)
    closed = events(world.rows, "trade_closed")
    assert len(closed) == 1 and closed[0]["pnl"] == pytest.approx(74.94) and closed[0]["counts"]


def test_the_premium_stop_at_minus_25_percent(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 1.04
    run_until(r, world["m"], world["b"], at("10:27"))
    assert p.state == "closed" and p.exit_reason in ("premium", "broker-stop") and p.exit_fill == 1.04
    assert world["b"].pos[p.symbol] == 0


def test_the_time_stop_five_minutes_in(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 1.39
    # The broker filled at 10:26:00, but the gateway's intent record carries no fill time (intents.parse_status passes
    # none), so the engine dates the fill when it reads it, at the next poll (10:26:10): the five minutes run from there.
    run_until(r, world["m"], world["b"], at("10:31", 0))
    assert p.filled_at == at("10:26", 10).isoformat() and p.state == "open"
    run_until(r, world["m"], world["b"], at("10:31", 10))
    assert p.state == "exiting" and p.exit_reason == "time"  # sent at 10:31:10
    # collared_exit: an exit is read by its own id, so the fill is booked at the next poll (intent_book.exit_now)
    run_until(r, world["m"], world["b"], at("10:31", 20))
    assert p.state == "closed" and p.exit_reason == "time"


def test_a_close_through_the_invalidation_ends_the_trade(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 1.30
    world["m"].after = 580.0
    run_until(r, world["m"], world["b"], at("10:29"))
    assert p.state == "closed" and p.exit_reason == "chart"


def test_breakeven_after_plus_25_percent(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 1.80
    run_until(r, world["m"], world["b"], at("10:27"))
    assert p.breakeven and p.state == "open"
    world["m"].bid_fn = lambda t: 1.40
    run_until(r, world["m"], world["b"], at("10:27", 30))
    assert p.state == "closed" and p.exit_reason == "breakeven"


def test_a_same_day_contract_is_flat_by_14_45_with_the_do_not_exercise_flag(world):
    """flat_deadline: on a contract's last trading day the flatten is at 14:45, not 15:10, and carries DNE_EXPIRY
    (runner.flatten_for, decide.flatten_at). The paper desk's same-day contract went to 15:10."""
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 1.45
    run_until(r, world["m"], world["b"], at("14:44", 10), step_s=60)
    assert p.state == "open" and world["m"].now < at("14:45")
    run_until(r, world["m"], world["b"], at("14:45", 10))
    assert p.state == "closed" and p.exit_reason == "flatten"
    (f,) = [s for s in world["b"].sent if s["kind"] == "flatten"]
    assert f["reason_code"] == "DNE_EXPIRY" and f["order"]["type"] == "limit"
    run_until(r, world["m"], world["b"], at("15:20", 10), step_s=60)
    (v,) = events(world.rows, "verify_flat")
    assert v["flat"] and r.done()


def test_blind_exit_when_neither_quote_nor_mark_moves(world):
    r, p = entered(world)
    world["m"].quote_age_s = 300
    world["m"].bid_fn = lambda t: 1.41
    run_until(r, world["m"], world["b"], at("10:29", 30))
    assert p.state == "closed" and p.exit_reason == "blind"
    (x,) = [s for s in world["b"].sent if s["kind"] == "exit"]
    assert x["reason_code"] == "EXIT_BLIND" and x["order"]["type"] == "limit"  # collared_exit: never a market order


# ---------------------------------------------------------------- what keeps an entry out
def test_no_entry_while_the_entries_off_file_is_there(world):
    """Item 7: the root KILL file is gone; the engine's own switch is the local `entries_off` file."""
    world["state"].mkdir(parents=True, exist_ok=True)
    (world["state"] / "entries_off").write_text("x")
    r = world["make"]()
    world["m"].now = at("09:25")
    r.arm()
    run_until(r, world["m"], world["b"], at("10:27"))
    assert r.today() == [] and world["b"].sent == []
    last = world.decisions()[-1]
    assert last["action"] == "signal-refused" and last["signals"][0]["gates"]["entries-off-file"]["ok"] is False


def test_no_entry_while_the_gateway_reports_a_kill_state(world):
    """Item 7: the kill states are execution's; one in force keeps entries off without a latch (runner.read_account)."""
    world["b"].kill_state = 1
    r = world["make"]()
    world["m"].now = at("09:25")
    r.arm()
    run_until(r, world["m"], world["b"], at("10:27"))
    assert r.today() == [] and world["b"].sent == []
    last = world.decisions()[-1]
    assert last["action"] == "signal-refused" and last["signals"][0]["gates"]["off"]["ok"] is False


def test_no_entry_under_a_latch(world):
    r = world["make"]()
    r.latches.trip("day", DAY.isoformat(), "test", at("09:00"))
    world["m"].now = at("09:25")
    r.arm()
    run_until(r, world["m"], world["b"], at("10:27"))
    assert r.today() == [] and world["b"].sent == []


def test_no_entry_without_enough_open_interest(world):
    world["m"].oi = 10
    r = world["make"](OI_CFG)
    world["m"].now = at("09:25")
    r.arm()
    run_until(r, world["m"], world["b"], at("10:27"))
    assert r.today() == [] and world["b"].sent == []


# ---------------------------------------------------------------- restart, the account
def test_a_restart_mid_trade_resumes_and_never_enters_again(world):
    r, p = entered(world)
    again = world["make"]()
    again.arm()
    (q,) = again.today()
    assert q.trade_id == p.trade_id and q.state == "open"
    run_until(again, world["m"], world["b"], at("10:27"))
    assert len(world["b"].buys()) == 1


def test_a_restart_on_the_signal_bar_after_the_trade_closed_does_not_reenter(world):
    r, p = entered(world)
    world["m"].bid_fn = lambda t: 2.15
    run_until(r, world["m"], world["b"], at("10:26", 40))
    assert p.state == "closed"
    again = world["make"]()
    again.arm()
    world["m"].bid_fn = lambda t: 1.40
    again.step()
    assert len(world["b"].buys()) == 1


def test_a_position_no_plan_knows_turns_entries_off(world):
    """unknown_position_refusal: the account is the engine's alone; anything the gateway calls unknown at arm turns
    entries off and pages (the paper desk's shared-account hand positions are not carried)."""
    stray = f"SPY{YYMMDD}C00579000"
    world["b"].other = [it.HeldPosition(stray, 1, "option", 1.0, False)]
    world["b"].unknown = [stray]
    r = world["make"]()
    world["m"].now = at("09:25")
    assert r.arm() is False and "options-clone:flatten-required" in world.pages
    run_until(r, world["m"], world["b"], at("10:27"))
    assert world["b"].sent == []


def test_unreadable_plans_never_read_as_flat_while_the_account_holds_a_position(world):
    """A damaged plan file leaves the clone with no plans; the flat check reads the account too (item 8)."""
    held = f"SPY{YYMMDD}C00579000"
    world["b"].other = [it.HeldPosition(held, 1, "option", 1.0, False)]
    plans = world["state"] / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / f"plan_{DAY.isoformat()}-O-1.json").write_text("{not json")
    r = world["make"]()
    world["m"].now = at("09:25")
    assert r.arm() is False and "options-clone:plans-unreadable" in world.pages
    run_until(r, world["m"], world["b"], at("15:20", 10), step_s=60)
    v = events(world.rows, "verify_flat")[0]
    assert v["flat"] is False and v["unplanned"] == 1 and v["account_read"] is True
    assert "options-clone:not-flat-unplanned" in world.pages


def test_a_broken_evidence_chain_turns_entries_off_and_exits_stay_managed(world):
    """Item 6: the chain-broken flag file is gone; the gateway's ledger verification turns entries off."""
    world["b"].ledger_ok = False
    r = world["make"]()
    world["m"].now = at("09:25")
    assert r.arm() is False and "evidence-chain" in r.off
    run_until(r, world["m"], world["b"], at("10:27"))
    assert not world["b"].buys()


# ---------------------------------------------------------------- arm, from daily bars
def test_arm_marks_levels_from_daily_bars_and_drops_a_name_without_a_same_day_expiry(world):
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {"SPY": rows, "QQQ": rows}
    m.contracts = lambda root, expiry, last=None: {} if root == "QQQ" else {f"SPY{YYMMDD}C00580000": 5000.0}
    r = world["make"](SAME_DAY, scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert set(r.names) == {"SPY"}
    (n,) = events(world.rows, "names")
    assert n["source"] == "fallback" and n["dropped"] == {"QQQ": "no same-day expiry"}
    assert {"PDH", "PDL", "PWH", "PWL"} <= {mk.name for mk in r.names["SPY"].marks}
    assert all(math.isfinite(mk.price) for mk in r.names["SPY"].marks)


def _focus(*syms: str) -> dict:
    return {"items": [{"symbol": s, "rank": i + 1, "bias": "range"} for i, s in enumerate(syms)]}


def test_focus_names_without_a_same_day_expiry_are_topped_up_with_spy_and_qqq(world):
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0} if root in ("SPY", "QQQ") else {}
    m.focus_doc, m.focus_session = _focus("AMZN", "TSLA", "META", "SPY"), DAY.isoformat()
    r = world["make"]({**SAME_DAY, "names": {**SAME_DAY["names"], "standing": []}}, scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == ["QQQ", "SPY"] and r.names_source == "focus+top-up"
    (n,) = events(world.rows, "names")
    assert n["topped_up"] == ["QQQ"] and set(n["dropped"]) == {"AMZN", "TSLA", "META"}


def test_no_top_up_when_enough_focus_names_trade(world):
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0}
    m.focus_doc, m.focus_session = _focus("AMZN", "META"), DAY.isoformat()
    r = world["make"](NO_STANDING, scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == ["AMZN", "META"] and r.names_source == "focus"


def test_qqq_is_traded_every_session_beside_the_focus_names(world):
    """QQQ is added after whatever the focus supplies, counted as standing rather than as a top-up."""
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0}
    m.focus_doc, m.focus_session = _focus("AMZN", "META"), DAY.isoformat()
    assert CFG["names"]["standing"] == ["QQQ"]
    r = world["make"](scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == ["AMZN", "META", "QQQ"] and r.names_source == "focus"
    (n,) = events(world.rows, "names")
    assert n["standing"] == ["QQQ"] and n["topped_up"] == []


def test_a_standing_name_never_displaces_a_focus_name_and_is_never_doubled(world):
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0}
    six = ("AMZN", "META", "TSLA", "NVDA", "AMD", "QQQ")  # QQQ already a focus name
    m.focus_doc, m.focus_session = _focus(*six), DAY.isoformat()
    r = world["make"](scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == sorted(six)
    (n,) = events(world.rows, "names")
    assert n["standing"] == []  # it came in as a focus name
    full = ("AMZN", "META", "TSLA", "NVDA", "AMD", "AAPL")  # max_names focus names: QQQ is added beyond them
    m.focus_doc = _focus(*full)
    r = world["make"](scripted_names=False)
    r.arm()
    assert sorted(r.names) == sorted((*full, "QQQ"))


def test_a_standing_name_without_an_expiry_is_dropped_like_any_other(world):
    rows = daily_rows(PREV)
    m = world["m"]
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {} if root == "QQQ" else {f"{root}{YYMMDD}C00580000": 5000.0}
    m.focus_doc, m.focus_session = _focus("AMZN", "META"), DAY.isoformat()
    r = world["make"](scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == ["AMZN", "META"]
    (n,) = events(world.rows, "names")
    assert "QQQ" in n["dropped"] and n["standing"] == []


def _arm_with_edition(world, edition):
    m = world["m"]
    rows = daily_rows(PREV)
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0}
    m.edition_doc = edition
    r = world["make"](scripted_names=False)
    m.now = at("09:25")
    r.arm()
    return r, events(world.rows, "names")[-1]


def test_the_clone_marks_the_editions_levels_and_journals_a_disagreement(world):
    own = lv.levels_for(lv.load_ibkr(daily_raw(daily_rows(PREV))).bars, DAY.isoformat())
    levels = [
        {"name": x.name, "price": x.price + (0.40 if x.name == "PDH" else 0.0), "tf": x.tf, "weight": x.weight}
        for x in own["levels"]
    ]
    ed = {"session": DAY.isoformat(), "tickers": [{"symbol": "SPY", "levels": levels, "zones": []}]}
    r, n = _arm_with_edition(world, ed)
    assert n["level_source"] == {"SPY": "edition", "QQQ": "tape"}
    assert len(n["level_diffs"]["SPY"]) == 1 and n["level_diffs"]["SPY"][0].startswith("PDH")
    pdh = next(mk for mk in r.names["SPY"].marks if mk.name == "PDH")
    assert pdh.price == pytest.approx(next(x.price for x in own["levels"] if x.name == "PDH") + 0.40)


def test_an_edition_for_another_session_is_not_used(world):
    ed = {"session": PREV, "tickers": [{"symbol": "SPY", "levels": [{"name": "PDH", "price": 1.0}], "zones": []}]}
    r, n = _arm_with_edition(world, ed)
    assert set(n["level_source"].values()) == {"tape"} and n["level_diffs"] == {}


def test_a_same_day_contract_with_no_greeks_from_the_feed_is_still_traded(world):
    """The feed sends no delta or implied volatility for contracts expiring that day: the clone works them out from the
    quote's mid instead of refusing every contract."""
    world["m"].feed_greeks = False
    r = world["make"]()
    world["m"].now = at("09:25")
    assert r.arm()
    run_until(r, world["m"], world["b"], at("10:26", 10))
    (p,) = r.today()
    assert p.state == "open" and p.side == "call"
    gates = world.decisions()[-1]["signals"][0]["gates"]
    assert gates["contract"]["ok"] and gates["reach"]["ok"]


def test_focus_names_without_a_same_day_expiry_trade_their_friday_one(world):
    """AMZN, TSLA and META list no contract expiring today but do list Friday's; SPY lists today's. All four are traded,
    each on its nearest expiry; nothing is topped up and nothing is dropped. (The paper desk's case was a Tuesday; the
    script's day here is a Wednesday.)"""
    m = world["m"]
    rows = daily_rows(PREV)
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    asked: list[tuple[str, dt.date, dt.date | None]] = []

    def contracts(root, expiry, last=None):
        asked.append((root, expiry, last))
        if root in ("SPY", "QQQ"):
            return {f"{root}{YYMMDD}C00580000": 5000.0} if last is None else {f"{root}261203C00580000": 5000.0}
        if last is None:
            return {}
        return {
            f"{root}261204C00220000": 4000.0,  # Friday: the nearest
            f"{root}261204P00220000": 3000.0,
            f"{root}261211C00220000": 9000.0,  # a later Friday, outside nothing but not the nearest
        }

    m.contracts = contracts
    m.focus_doc, m.focus_session = _focus("AMZN", "TSLA", "META", "SPY"), DAY.isoformat()
    m.now = at("09:25")
    r = world["make"](NO_STANDING, scripted_names=False)
    r.prepare()
    assert sorted(r.names) == ["AMZN", "META", "SPY", "TSLA"] and r.names_source == "focus"
    assert {k: n.expiry for k, n in r.names.items()} == {"AMZN": FRI, "TSLA": FRI, "META": FRI, "SPY": DAY}
    assert r.names["AMZN"].oi == {"AMZN261204C00220000": 4000.0, "AMZN261204P00220000": 3000.0}
    assert r.names["SPY"].oi == {f"SPY{YYMMDD}C00580000": 5000.0}  # the same-day name keeps today's expiry
    assert ("SPY", DAY, None) in asked and not any(a[0] == "SPY" and a[2] for a in asked)
    assert ("AMZN", dt.date(2026, 12, 3), dt.date(2026, 12, 9)) in asked  # tomorrow to seven days out
    (n,) = events(world.rows, "names")
    assert n["policy"] == "nearest" and n["dropped"] == {} and n["topped_up"] == []
    assert n["expiries"] == {
        "AMZN": FRI.isoformat(),
        "TSLA": FRI.isoformat(),
        "META": FRI.isoformat(),
        "SPY": DAY.isoformat(),
    }


def test_a_name_with_no_expiry_inside_the_window_is_still_dropped_and_topped_up(world):
    m = world["m"]
    rows = daily_rows(PREV)
    m.daily = lambda symbols, start, end: {s: rows for s in symbols}
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0} if root in ("SPY", "QQQ") else {}
    m.focus_doc, m.focus_session = (
        {"items": [{"symbol": "AMZN", "rank": 1}, {"symbol": "SPY", "rank": 2}]},
        DAY.isoformat(),
    )
    r = world["make"](NO_STANDING, scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert sorted(r.names) == ["QQQ", "SPY"] and r.names_source == "focus+top-up"
    (n,) = events(world.rows, "names")
    assert n["dropped"] == {"AMZN": "no expiry within 7 days"}
    assert n["expiries"] == {"SPY": DAY.isoformat(), "QQQ": DAY.isoformat()}


def test_an_unknown_expiry_policy_is_refused(world):
    with pytest.raises(ValueError, match="names.expiry"):
        world["make"]({**CFG, "names": {**CFG["names"], "expiry": "weekly"}})


def test_a_name_on_its_friday_expiry_buys_that_expiry_and_is_flat_by_15_10(world):
    """The whole trade on a contract with days left: the chain is read for the name's expiry, only that expiry's
    contracts can be bought, and the flatten is the ordinary day's 15:10 with no do-not-exercise flag."""
    m = world["m"]
    m.exp = "261204"
    r = world["make"](scripted_names=False)
    r.prepare = lambda: r.names.update(
        SPY=Name("SPY", [Mark("PDL", 576.0), Mark("PDH", L), Mark("PWH", NEXT)], m.contracts("SPY", FRI), FRI)
    )
    m.now = at("09:25")
    assert r.arm()
    run_until(r, m, world["b"], at("10:26", 10))
    (p,) = r.today()
    assert p.state == "open" and p.symbol == "SPY261204C00581000" and set(m.chain_calls) == {FRI}
    assert world.decisions()[-1]["signals"][0]["gates"]["contract"]["ok"]
    m.bid_fn = lambda t: 1.45
    run_until(r, m, world["b"], at("15:09", 10), step_s=60)
    assert p.state == "open"
    run_until(r, m, world["b"], at("15:10", 10))
    assert p.state == "closed" and p.exit_reason == "flatten"
    (f,) = [s for s in world["b"].sent if s["kind"] == "flatten"]
    assert f["reason_code"] == "FLATTEN"
    (row,) = events(world.rows, "trade_closed")
    assert row["symbol"] == "SPY261204C00581000"


def test_gateway_unreachable_at_arm_writes_its_log_line_before_the_page(world, capsys):
    """The page names the failure's class only; the log has said so before the page goes, and neither carries a
    symbol, a price or a host. Item 11: the gateway, not a broker, is what arm reaches."""
    r = world["make"]()
    world["m"].now = at("09:25")
    seen: list[tuple[str, str, str]] = []

    def down():
        raise it.GatewayError("gateway answered 503 for https://execution.example/v1/state SPY 123.45")

    def fire(key, title, msg, prio=4):
        seen.append((key, msg, capsys.readouterr().out))  # what the log holds at the moment of the page

    world["b"].account_fn = down
    r.pager.fire = fire
    assert r.arm() is False
    assert not seen  # tried again until 09:58 before any page
    run_until(r, world["m"], world["b"], at("09:58", 30))
    ((key, msg, log_then),) = [s for s in seen if page_name(s[0]) == "arm-gateway"]
    assert '"event": "gateway_unreachable_at_arm"' in log_then and '"error": "GatewayError"' in log_then
    assert "GatewayError" in msg and "503" not in msg and "SPY" not in msg and "https" not in msg
    # The paper desk's log carried the failure's text. Here the log line carries the error's class only (runner
    # connect_at_arm), so no symbol, price or host reaches it: AGENTS.md rule 10 covers pages, and item 12 lists this
    # as unregistered for logs.
    assert "503" not in log_then and "https" not in log_then and "SPY" not in log_then


class _Broken:
    def write(self, *a):
        raise BrokenPipeError(32, "EPIPE")

    def flush(self):
        raise ValueError("closed")


@pytest.mark.xfail(
    strict=True,
    raises=BrokenPipeError,
    reason="suspected port gap: runner.connect_at_arm prints its log line unguarded, so a broken log stream raises "
    "out of arm. The session job catches it and manages exits but sets off['arm'] for the day: if the gateway is back "
    "at the 09:26 retry, entries stay off all day with no page (only an arm_error journal line); if it stays down, the "
    "arm-gateway page goes at 09:26 instead of after retries until 09:58. The paper desk's runner retried and paged.",
)
def test_a_broken_log_stream_at_arm_still_sends_the_page(world, monkeypatch):
    """A log stream that is closed or broken is no reason for arm to stop: the failure is still retried and paged. The
    engine writes its log lines to stdout (the journal already ignores a broken stream there)."""
    r = world["make"]()
    world["m"].now = at("09:25")
    sent = []

    def down():
        raise it.GatewayError("down")

    world["b"].account_fn = down
    r.pager.fire = lambda key, title, msg, prio=4: sent.append(key)
    monkeypatch.setattr(sys, "stdout", _Broken())
    assert r.arm() is False
    run_until(r, world["m"], world["b"], at("09:58", 30))
    assert any(page_name(k) == "arm-gateway" for k in sent)


# ---------------------------------------------------------------- a market-data read that fails
def test_market_data_unreachable_at_arm_turns_entries_off_and_is_paged_once_at_the_deadline(world):
    """prepare's failed read leaves the levels off, tried again until 09:58, then paged and off for the day. (The
    paper desk's parametrised twin, a request refused for naming no feed, is market-data's guard now: item 14.)"""
    world["m"].down = True
    r = world["make"](scripted_names=False)
    world["m"].now = at("09:25")
    assert r.arm() is False
    assert r.off == {"levels": "levels unavailable"} and r.names == {}
    assert world.pages == [] and [x["event"] for x in world.rows] == ["armed"]
    assert world.rows[0]["off"] == ["levels"]
    run_until(r, world["m"], world["b"], at("10:40"))  # through the signal at 10:26: no entry
    assert r.today() == [] and world["b"].sent == []
    assert world.pages.count("options-clone:levels") == 1
    gave = events(world.rows, "arm_retry")
    assert len(gave) == 1 and gave[0]["gave_up"] and gave[0]["still"] == ["levels"] and gave[0]["tries"] >= 30
    (pg,) = events(world.rows, "page")
    assert pg["key"] == "levels" and pg["title"] == "Options clone: no levels today"


def test_market_data_unreachable_with_a_trade_open_still_manages_the_exit(world):
    """Mid-trade, the tape and the quote cannot be read, so the exit rules still run and the trade is closed. The paper
    desk fell back to the broker's mark and closed it as a stalled feed; execution's account carries no mark
    (intents.parse_state), so here no price is left at all and the trade goes out blind, on the last price it saw, with
    the wider collar (collared_exit)."""
    r, p = entered(world)
    before = len(world.rows)
    world["m"].bid_fn = lambda t: 1.45
    run_until(r, world["m"], world["b"], at("10:26", 30))
    world["m"].down = True
    run_until(r, world["m"], world["b"], at("10:40"))
    assert p.state == "closed" and p.exit_reason == "blind"
    (x,) = [s for s in world["b"].sent if s["kind"] == "exit"]
    assert x["reason_code"] == "EXIT_BLIND" and x["order"]["limit_price"] == pytest.approx(1.30)  # 1.45 less 10 %
    assert world["b"].pos[p.symbol] == 0
    assert len(world["b"].buys()) == 1  # no entry after it
    after = [x["event"] for x in world.rows[before:]]
    assert "trade_closed" in after and "manage_fault" not in after
    assert page_name(world["pager"].fired[-1][0]) == "exit"


# ---------------------------------------------------------------- the pre-market range
def _premarket_rows() -> list[dict]:
    def row(hhmm: str, h: float, low: float) -> dict:
        return {
            "t": at(hhmm).astimezone(dt.UTC).isoformat().replace("+00:00", "Z"),
            "o": low,
            "h": h,
            "l": low,
            "c": h,
            "v": 100,
        }

    return [row("04:10", 579.5, 577.25), row("07:42", 579.0, 576.4), row("09:29", 583.75, 579.0)]


def test_the_premarket_range_is_read_again_after_the_open_and_is_final(world):
    """Arm sees only part of the 04:00 to 09:30 range. One read after the open replaces the two pre-market marks with the
    whole range's; every other mark stays as it was, and there is no second read."""
    m, calls = world["m"], []
    rth = m.minutes

    def minutes(symbols, start, end):
        if start.astimezone(NEW_YORK).time() == dt.time(4, 0):
            calls.append((start, end))
            return {s: _premarket_rows() for s in symbols}
        return rth(symbols, start, end)

    m.minutes = minutes
    r = world["make"]()
    m.now = at("09:25")
    assert r.arm()
    r.names["SPY"].marks += [Mark("PMKH", 579.9), Mark("PMKL", 578.8)]  # what the 09:25 read had seen
    run_until(r, m, world["b"], at("09:30"))
    assert not r.pm_final and not calls  # not before the open's own wait
    run_until(r, m, world["b"], at("09:31"))
    marks = {x.name: x.price for x in r.names["SPY"].marks}
    assert r.pm_final and len(calls) == 1 and calls[0] == (at("04:00"), OPEN)
    assert marks["PMKH"] == 583.75 and marks["PMKL"] == 576.4 and marks["PDH"] == L and marks["PDL"] == 576.0
    assert [x.price for x in r.names["SPY"].marks] == sorted(x.price for x in r.names["SPY"].marks)
    (line,) = events(world.rows, "premarket")
    assert line["window"] == "04:00-09:30" and line["high_low"] == {"SPY": [583.75, 576.4]}
    assert line["minutes"] == {"SPY": 3}
    run_until(r, m, world["b"], at("09:40"))
    assert len(calls) == 1 and len(events(world.rows, "premarket")) == 1


def test_a_name_with_no_premarket_bar_loses_both_marks_and_the_journal_says_so(world):
    r = world["make"]()  # the scripted market has no bar before the open
    world["m"].now = at("09:25")
    assert r.arm()
    r.names["SPY"].marks += [Mark("PMKH", 579.9), Mark("PMKL", 578.8)]
    run_until(r, world["m"], world["b"], at("09:31"))
    assert r.pm_final and {x.name for x in r.names["SPY"].marks} == {"PDL", "PDH", "PWH"}
    (line,) = events(world.rows, "premarket")
    assert line["high_low"] == {"SPY": None} and line["minutes"] == {"SPY": 0}


def test_no_entry_is_looked_for_until_the_premarket_range_has_been_read(world):
    """While the full pre-market read keeps failing, every poll tries it again, the 10:26 retest is not taken and a
    single page says why. The first read that works lets entries be looked for again."""
    m, down = world["m"], [True]
    rth = m.minutes

    def minutes(symbols, start, end):
        if start.astimezone(NEW_YORK).time() == dt.time(4, 0):
            if down[0]:
                raise DataError("unavailable")
            return {s: _premarket_rows() for s in symbols}
        return rth(symbols, start, end)

    m.minutes = minutes
    r = world["make"]()
    m.now = at("09:25")
    assert r.arm()
    run_until(r, m, world["b"], at("10:30"))
    assert not r.pm_final and not r.today()
    assert len(events(world.rows, "premarket_unavailable")) == 1
    assert world.pages.count("options-clone:premarket-unavailable") == 1
    assert not world["b"].buys()
    down[0] = False
    run_until(r, m, world["b"], at("10:31"))
    assert r.pm_final and len(events(world.rows, "premarket")) == 1


def test_a_settle_delay_holds_back_only_the_newest_minute(world):
    """`feeds.bar_settle_s` delays the use of each minute bar by that many seconds after the minute closes; the committed
    0 delays none."""
    m = world["m"]
    r = world["make"]()
    m.now = at("09:25")
    assert r.arm()
    m.now = at("09:40", 5)
    r.cfg = {**r.cfg, "feeds": {**r.cfg["feeds"], "bar_settle_s": 0}}
    all_bars = r.read_tape(m.now)[0]
    r.cfg = {**r.cfg, "feeds": {**r.cfg["feeds"], "bar_settle_s": 10}}
    held = r.read_tape(m.now)[0]
    assert all_bars["SPY"][-1].end == at("09:40") and held["SPY"][-1].end == at("09:38")


# ---------------------------------------------------------------- the desk's names
def test_a_focus_name_the_desk_does_not_hold_is_never_fetched_planned_or_traded(world):
    """Only the desk's names are traded: a focus name outside the desk list is removed before the cap, its bars are never
    asked for, and the names line lists it under `off_desk`."""
    rows = daily_rows(PREV)
    m = world["m"]
    asked: list[str] = []

    def daily(symbols, start, end):
        asked.extend(symbols)
        return {s: rows for s in symbols}

    m.daily = daily
    m.contracts = lambda root, expiry, last=None: {f"{root}{YYMMDD}C00580000": 5000.0}
    m.focus_doc, m.focus_session = _focus("XYZ", "SPY", "NEWCO"), DAY.isoformat()
    r = world["make"]({**SAME_DAY, "names": {**SAME_DAY["names"], "standing": []}}, scripted_names=False)
    m.now = at("09:25")
    r.arm()
    assert "XYZ" not in r.names and "NEWCO" not in r.names and "SPY" in r.names
    assert "XYZ" not in asked and "NEWCO" not in asked
    (n,) = events(world.rows, "names")
    assert n["off_desk"] == ["XYZ", "NEWCO"] and r.names_source.startswith("focus")


def test_a_focus_of_desk_names_only_is_taken_as_before(tmp_path):
    focus = {"items": [{"symbol": s, "rank": i + 1} for i, s in enumerate(("AMZN", "tsla", "XYZ"))]}
    desk = cn.desk_names({"names": ["SPY", "QQQ", "AMZN", "TSLA"]})
    kept, out = cn.on_desk(focus, desk)
    assert out == ["XYZ"] and sess.names(kept, "D", "D", ["SPY", "QQQ"], 6) == (["AMZN", "TSLA"], "focus")
    only_desk = {"items": focus["items"][:2]}
    assert cn.on_desk(only_desk, desk) == (only_desk, [])  # nothing to leave out: the block as it was
    assert sess.names(cn.on_desk({"items": [{"symbol": "XYZ", "rank": 1}]}, desk)[0], "D", "D", ["SPY", "QQQ"], 6) == (
        ["SPY", "QQQ"],
        "fallback",
    )
    assert cn.on_desk(None, desk) == (None, [])
    assert cn.desk_names({"names": "SPY"}) == [] and cn.desk_names(None) == []
    assert "XYZ" not in DESK and "AMZN" in DESK
    assert cn.read_desk(tmp_path / "missing.yaml") == []  # an unreadable desk takes no focus name
