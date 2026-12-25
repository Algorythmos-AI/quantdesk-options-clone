"""What the decision log keeps of a signal refused as `quote-not-usable`: market-data's quality codes for that quote as
received, the quote's age when the engine decided, and, at the last look, whether the name was halted.

The reason stays `quote-not-usable` and no decision moves: these fields are for whoever reads the log afterwards, so a
quote refused only for its age can be told from a crossed, locked or halted one. Both places that write the reason are
read here through market-data's own answers (httpx's mock transport, no socket): the chain's `quality_failures` for the
contract nearest the stock, and the contract's own `/option/quote` read once just before an entry.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_options_clone import chain, decide
from quantdesk_options_clone.marketdata import HttpMarketData
from tests import scenario as sc
from tests.rig import Rig

NOW = sc.at("10:30", 5)
STALE = "QUOTE_STALE"  # market-data's quality code for an option quote older than its limit
OPRA = {"x-qd-feed": "opra"}
ABSENT: Any = object()


def market_data(body: Any, seen: list[httpx.Request] | None = None, status: int = 200) -> HttpMarketData:
    def answer(r: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(r)
        return httpx.Response(status, json=body, headers=OPRA)

    return HttpMarketData("http://md", client=httpx.Client(transport=httpx.MockTransport(answer)), sleep=lambda s: None)


# ---- the chain: the contract nearest the stock, refused before its age is looked at ---------------------------------


def chain_quotes(failures: Any, *, age_s: float = 7.5, greeks: bool = True) -> list[chain.Quote]:
    """One contract of the day as market-data's chain serves it, `failures` as its `quality_failures` (ABSENT: none
    sent), read the way the runner reads it: the client, the parser and the model."""
    t = (NOW - dt.timedelta(seconds=age_s)).astimezone(dt.UTC).isoformat()
    snap: dict[str, Any] = {"latestQuote": {"bp": 1.46, "ap": 1.5, "t": t}, "dailyBar": {"v": 9000}}
    if greeks:
        snap |= {"greeks": {"delta": 0.5}, "impliedVolatility": 0.5}
    body: dict[str, Any] = {"snapshots": {sc.OCC: snap}, "next_page_token": None}
    if failures is not ABSENT:
        body["quality_failures"] = failures
    return chain.with_model(chain.parse_snapshots(market_data(body).chain("SPY", sc.DAY)), 100.0, NOW)


def decided(mp: pytest.MonkeyPatch, quotes: list[chain.Quote]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The decision line of a bar with one signal and these quotes, and that signal as logged."""
    mp.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
    rec = decide.decide_bar(dataclasses.replace(sc.inputs(NOW), quotes=quotes)).rec
    (sig,) = rec["signals"]
    return rec, sig


def test_a_stale_quote_market_data_failed_is_logged_with_its_code_and_its_age(monkeypatch: pytest.MonkeyPatch) -> None:
    rec, sig = decided(monkeypatch, chain_quotes({sc.OCC: [STALE]}))
    assert (rec["action"], sig["reason"], sig["failed"]) == ("signal-refused", "quote-not-usable", ["contract"])
    assert sig["contract_miss"] == {
        "reason": "quote-not-usable",
        "expiry": sc.DAY.isoformat(),
        "modelled": False,
        "delta": 0.5,
        "codes": [STALE],
        "age_s": 7.5,
        "candidates": 1,
    }
    # `why` keeps the age beside the count as it does for `stale-quote`, never the codes: `why.codes` is the `off` gate's
    assert sig["why"] == {"age_s": 7.5, "candidates": 1}


def test_the_codes_survive_a_quote_whose_greeks_are_modelled_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed sends no greeks for a contract expiring the same day, so its quote is rebuilt with modelled ones: the
    codes must come through that too, or the commonest refusal would be logged without them."""
    quotes = chain_quotes({sc.OCC: [STALE]}, greeks=False)
    assert [q.modelled for q in quotes] == [True]
    _, sig = decided(monkeypatch, quotes)
    miss = sig["contract_miss"]
    assert (miss["reason"], miss["modelled"], miss["codes"], miss["age_s"]) == ("quote-not-usable", True, [STALE], 7.5)


@pytest.mark.parametrize(
    ("received", "logged"),
    [
        pytest.param([STALE], [STALE], id="stale alone"),
        pytest.param([STALE, "QUOTE_LOCKED"], [STALE, "QUOTE_LOCKED"], id="stale and locked: both, in its order"),
        pytest.param(["QUOTE_NO_SIZE", STALE], ["QUOTE_NO_SIZE", STALE], id="never sorted"),
        pytest.param([STALE, STALE], [STALE, STALE], id="never deduplicated"),
        pytest.param(["QUOTE_LOCKED"], ["QUOTE_LOCKED"], id="locked"),
        pytest.param([STALE, 7], None, id="a code that is not text: none is kept, never the stale one alone"),
        pytest.param([STALE, None], None, id="a null beside the stale code: none is kept"),
        pytest.param(STALE, None, id="not a list: none is kept"),
        pytest.param({"codes": [STALE]}, None, id="an object: none is kept"),
    ],
)
def test_the_codes_are_logged_as_market_data_sent_them_or_not_at_all(
    monkeypatch: pytest.MonkeyPatch, received: Any, logged: list[str] | None
) -> None:
    rec, sig = decided(monkeypatch, chain_quotes({sc.OCC: received}))
    assert (rec["action"], sig["reason"]) == ("signal-refused", "quote-not-usable")
    assert sig["contract_miss"]["codes"] == logged and sig["contract_miss"]["age_s"] == 7.5


def test_the_age_is_the_quotes_own_at_the_decision_and_is_not_rounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever reads the log compares the age with a limit: 60.04 s must not be written as 60.0."""
    _, sig = decided(monkeypatch, chain_quotes({sc.OCC: [STALE]}, age_s=60.04))
    assert sig["contract_miss"]["age_s"] == 60.04


def test_a_quote_with_no_word_from_market_data_is_logged_with_no_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A snapshot that never passed through market-data's quality check (no `usable`, no codes) is refused as before;
    its codes are null, which says "none received", not "checked and clean"."""
    snap = {
        "latestQuote": {"bp": 1.46, "ap": 1.5, "t": (NOW - dt.timedelta(seconds=2)).isoformat()},
        "greeks": {"delta": 0.5},
        "impliedVolatility": 0.5,
        "dailyBar": {"v": 9000},
    }
    _, sig = decided(monkeypatch, chain.with_model(chain.parse_snapshots({sc.OCC: snap}), 100.0, NOW))
    miss = sig["contract_miss"]
    assert (sig["reason"], miss["codes"], miss["age_s"]) == ("quote-not-usable", None, 2.0)


@pytest.mark.parametrize(
    ("failures", "action"),
    [
        pytest.param(ABSENT, "entered", id="no quality_failures sent"),
        pytest.param({}, "entered", id="none failed"),
        pytest.param({sc.OCC: []}, "entered", id="named with no code"),
        pytest.param({"SPY261202P00100000": [STALE]}, "entered", id="another contract failed"),
        pytest.param({sc.OCC: [STALE]}, "signal-refused", id="stale"),
        pytest.param({sc.OCC: ["QUOTE_LOCKED"]}, "signal-refused", id="locked"),
        pytest.param({sc.OCC: STALE}, "signal-refused", id="failed, its codes unreadable"),
    ],
)
def test_no_decision_moves_with_the_codes(monkeypatch: pytest.MonkeyPatch, failures: Any, action: str) -> None:
    """The same quotes are taken and refused as before the codes were kept: a fresh quote (1 s old) is entered unless
    market-data failed it, whatever it failed it for, and the reason of a refusal is the one word."""
    rec, sig = decided(monkeypatch, chain_quotes(failures, age_s=1.0))
    assert rec["action"] == action
    assert sig["reason"] == (None if action == "entered" else "quote-not-usable")
    assert ("contract_miss" in sig) is (action != "entered")


def test_a_quote_too_old_on_this_clock_that_market_data_passed_keeps_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sig = decided(monkeypatch, chain_quotes({}, age_s=7.5))
    assert sig["reason"] == "stale-quote" and sig["contract_miss"]["age_s"] == 7.5
    assert "codes" not in sig["contract_miss"]


# ---- the last look: the chosen contract's own quote, read once just before the entry --------------------------------

TRADING = {"state": "trading", "market_wide": {"halted": False, "level": None, "at": None}}


def quote_answer(codes: Any = ABSENT, old_s: float = 45.0, halt: Any = ABSENT, **over: Any) -> dict[str, Any]:
    """market-data's `/option/quote/{occ}` body for a quote stamped `old_s` before the look that it does not call
    usable; `over` replaces fields of the answer."""
    at = (sc.at("10:30", 2) - dt.timedelta(seconds=old_s)).astimezone(dt.UTC).isoformat()
    body: dict[str, Any] = {"symbol": sc.OCC, "bp": 1.46, "ap": 1.5, "t": at, "ts": at, "usable": False}
    if codes is not ABSENT:
        body["quality"] = {"ok": not codes, "codes": codes}
    if halt is not ABSENT:
        body["halt"] = halt
    return {**body, **over}


def last_look(tmp: Path, mp: pytest.MonkeyPatch, body: Any, status: int = 200) -> tuple[Rig, dict[str, Any], int]:
    """A signal every gate passed, sent to the entry with market-data answering `body` at the last look: the rig, the
    decision line and how many times market-data was asked."""
    g = Rig(tmp, "10:30")
    seen: list[httpx.Request] = []
    g.r.data = market_data(body, seen, status)
    mp.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
    out = decide.decide_bar(sc.inputs(sc.at("10:30", 2)))
    assert out.entered is not None
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], g.clock.t, sc.tape(), out.rec)
    assert all(r.url.path == f"/option/quote/{sc.OCC}" for r in seen)
    return g, out.rec, len(seen)


def test_a_stale_quote_at_the_last_look_is_logged_with_its_code_its_age_and_no_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g, rec, asked = last_look(tmp_path, monkeypatch, quote_answer([STALE], 45.0, TRADING))
    (sig,) = rec["signals"]
    assert g.gw.sent == [] and g.r.plans == [] and asked == 1  # refused as before, on the one read
    assert (rec["action"], sig["reason"], sig["failed"], sig["why"]) == (
        "entry-refused",
        "quote-not-usable",
        ["contract"],
        {},
    )
    assert sig["contract_miss"] == {"reason": "quote-not-usable", "codes": [STALE], "age_s": 45.0, "halted": False}


def test_the_last_looks_age_is_taken_on_the_clock_after_market_data_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poll's own time is from before the read: a quote is aged by the clock once its answer is in, so a slow
    read does not make the quote look younger than it was when the entry was refused."""
    g = Rig(tmp_path, "10:30")

    def answer(r: httpx.Request) -> httpx.Response:
        g.clock.advance(3)  # the read took three seconds
        return httpx.Response(200, json=quote_answer([STALE], 45.0, TRADING), headers=OPRA)

    g.r.data = HttpMarketData("http://md", client=httpx.Client(transport=httpx.MockTransport(answer)))
    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [sc.signal()]))
    polled = sc.at("10:30", 2)
    out = decide.decide_bar(sc.inputs(polled))
    assert out.entered is not None
    g.r.send_entry(out.entered, "SPY", g.r.names["SPY"], polled, sc.tape(), out.rec)
    assert out.rec["signals"][0]["contract_miss"]["age_s"] == 48.0


HALTED = {"state": "halted", "market_wide": {"halted": False}}


@pytest.mark.parametrize(
    ("halt", "halted"),
    [
        pytest.param(TRADING, False, id="trading, no market-wide halt"),
        pytest.param(HALTED, True, id="halted"),
        pytest.param({"state": "unknown", "market_wide": {"halted": False}}, True, id="unknown is not trading"),
        pytest.param({"state": "trading", "market_wide": {"halted": True}}, True, id="a market-wide halt"),
        pytest.param({"state": "halted", "market_wide": {"halted": True}}, True, id="both"),
        pytest.param({"state": "halted"}, True, id="halted, the market-wide block missing"),
        pytest.param({"state": "trading"}, None, id="trading, the market-wide block missing: not told"),
        pytest.param({"state": "trading", "market_wide": {"halted": None}}, None, id="market-wide null: not told"),
        pytest.param({"state": "trading", "market_wide": {"halted": "false"}}, None, id="market-wide text: not told"),
        pytest.param({"state": None, "market_wide": {"halted": False}}, None, id="no state: not told"),
        pytest.param({}, None, id="an empty halt block: not told"),
        pytest.param("trading", None, id="a halt block that is not an object: not told"),
        pytest.param(ABSENT, None, id="no halt block: not told"),
    ],
)
def test_a_halt_at_the_last_look_is_said_apart_from_the_codes_and_never_false_unless_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, halt: Any, halted: bool | None
) -> None:
    """A quote goes stale while its name is halted, so the stale code alone must never read as "its age only": the
    halt is its own field, false only when market-data says the name is trading and no market-wide halt is on."""
    _, rec, _ = last_look(tmp_path, monkeypatch, quote_answer([STALE], 45.0, halt))
    miss = rec["signals"][0]["contract_miss"]
    assert miss["halted"] is halted and miss["codes"] == [STALE] and miss["age_s"] == 45.0


def test_a_halted_name_with_a_clean_quote_is_logged_halted_with_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rec, _ = last_look(tmp_path, monkeypatch, quote_answer([], 1.0, HALTED))
    assert rec["signals"][0]["contract_miss"] == {
        "reason": "quote-not-usable",
        "codes": [],
        "age_s": 1.0,
        "halted": True,
    }


@pytest.mark.parametrize(
    ("codes", "logged"),
    [
        pytest.param([STALE, "QUOTE_CROSSED"], [STALE, "QUOTE_CROSSED"], id="stale and crossed: both"),
        pytest.param(["STREAM_GAP", STALE], ["STREAM_GAP", STALE], id="its order kept"),
        pytest.param(["QUOTE_LOCKED"], ["QUOTE_LOCKED"], id="locked"),
        pytest.param([STALE, 5], None, id="a code that is not text: none is kept"),
        pytest.param(STALE, None, id="not a list: none is kept"),
        pytest.param(None, None, id="null"),
        pytest.param(ABSENT, None, id="no quality block"),
    ],
)
def test_the_last_looks_codes_are_logged_as_market_data_sent_them_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codes: Any, logged: list[str] | None
) -> None:
    _, rec, _ = last_look(tmp_path, monkeypatch, quote_answer(codes, 45.0, TRADING))
    assert rec["signals"][0]["contract_miss"]["codes"] == logged


@pytest.mark.parametrize(
    ("over", "age"),
    [
        pytest.param({}, 45.0, id="its time"),
        pytest.param({"t": None, "ts": None}, None, id="no time"),
        pytest.param({"t": "yesterday"}, None, id="a time that cannot be read"),
        pytest.param({"t": "2026-12-02T15:29:17"}, None, id="a time with no offset"),
        pytest.param({"age_s": 3.0}, 45.0, id="measured on this clock, not copied from the answer"),
    ],
)
def test_the_last_looks_age_is_that_quotes_own_on_this_clock_or_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any], age: float | None
) -> None:
    _, rec, _ = last_look(tmp_path, monkeypatch, quote_answer([STALE], 45.0, TRADING, **over))
    assert rec["signals"][0]["contract_miss"]["age_s"] == age


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param({"error": "down"}, 503, id="market-data does not answer"),
        pytest.param([], 200, id="an answer that is not an object"),
        pytest.param({"usable": False}, 200, id="the word alone"),
    ],
)
def test_a_last_look_that_tells_nothing_is_logged_with_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Any, status: int
) -> None:
    g, rec, _ = last_look(tmp_path, monkeypatch, body, status)
    (sig,) = rec["signals"]
    assert g.gw.sent == [] and (rec["action"], sig["reason"]) == ("entry-refused", "quote-not-usable")
    assert sig["contract_miss"] == {"reason": "quote-not-usable", "codes": None, "age_s": None, "halted": None}


def test_a_usable_quote_at_the_last_look_is_entered_on_the_one_read_and_logs_no_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {**quote_answer([], 1.0, TRADING), "usable": True}
    g, rec, asked = last_look(tmp_path, monkeypatch, body)
    assert g.gw.kinds() == ["entry"] and asked == 1
    assert rec["action"] == "entered" and "contract_miss" not in rec["signals"][0]


@pytest.mark.parametrize("flag", ["true", 1, None, ABSENT])
def test_only_the_word_true_is_usable_at_the_last_look_whatever_else_the_answer_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: Any
) -> None:
    """A clean quality block and a trading name do not stand in for the word: the decision reads `usable` alone."""
    body = {k: v for k, v in quote_answer([], 1.0, TRADING).items() if k != "usable"}
    if flag is not ABSENT:
        body["usable"] = flag
    g, rec, _ = last_look(tmp_path, monkeypatch, body)
    assert g.gw.sent == [] and rec["action"] == "entry-refused"
    assert rec["signals"][0]["contract_miss"] == {
        "reason": "quote-not-usable",
        "codes": [],
        "age_s": 1.0,
        "halted": False,
    }
