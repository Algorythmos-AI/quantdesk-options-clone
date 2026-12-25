"""An answer that cannot be read is a fault the poll knows, never another exception out of it: a flatten still goes out.

A contract's name counts only when it reads as one, a number too large for a float is no price, an answer nested too deeply
is no answer, and an intent record or a reconcile answer of the wrong shape is a GatewayError."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import marketdata as md
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig
from tests.test_clients import client, entry, gw
from tests.test_t3_m3_blind_exit import HEALTHY, _healthy, _poll
from tests.test_t3_m3_rulings import ROW, State, _as_sent, _state_body

HUGE = 10**400  # JSON carries it as a whole number; no float holds it
DEEP = b'{"snapshots": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"


# ---- 1: a contract's name is one that reads as a contract -----------------------------------------------------------------
@pytest.mark.parametrize("occ", ["SPY", sc.OCC + " ", " " + sc.OCC, sc.OCC + "\n", sc.OCC.lower(), sc.OCC[:-1], "x"])
def test_an_option_row_whose_name_is_no_contract_makes_the_state_unreadable(tmp_path: Path, occ: str) -> None:
    """Read as a name, it hides the contract the plan holds: the trade would be booked as sold by hand."""
    with pytest.raises(it.GatewayError):
        it.parse_state(_as_sent(_state_body(positions=[{**ROW, "occ": occ}])))
    g, p = _healthy(tmp_path)
    state = State(g, HEALTHY)
    state.rows = lambda rows: [{**rows[0], "occ": occ}]
    g.quote(1.0, age_s=-9)  # under the stop
    _poll(g)
    assert g.r.gateway_faults == 1 and g.gw.sent == [] and p.state == "open"
    state.rows = lambda rows: rows
    g.quote(1.0, age_s=-9)
    _poll(g)
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "premium"


def _held(**row: Any) -> it.HeldPosition:
    (p,) = it.parse_state(_as_sent(_state_body(positions=[{**ROW, "symbol": "SPY", **row}]))).positions
    return p


@pytest.mark.parametrize("occ", ["", " ", 0, False, [], {}])
def test_guard_only_a_null_occ_lets_a_stock_row_go_by_its_symbol(occ: Any) -> None:
    assert _held(asset_class="stock", occ=None).symbol == "SPY"
    with pytest.raises(it.GatewayError):
        _held(asset_class="stock", occ=occ)


def test_guard_a_stock_row_that_has_an_occ_goes_by_it() -> None:
    assert _held(asset_class="stock", occ=sc.OCC).symbol == sc.OCC


@pytest.mark.parametrize("asset_class", [None, "", "equity", "STOCK", 1])
def test_guard_only_a_stock_row_goes_by_its_symbol(asset_class: Any) -> None:
    for symbol in ("SPY", sc.OCC):  # not even by one that reads as a contract
        with pytest.raises(it.GatewayError):
            _held(asset_class=asset_class, symbol=symbol, occ=None)


def test_guard_a_row_that_does_not_say_it_is_protected_is_not() -> None:
    """Taken as protected, a missing stop would never be sent again."""
    row = {k: v for k, v in ROW.items() if k != "protected_at_broker"}
    (p,) = it.parse_state(_as_sent(_state_body(positions=[row]))).positions
    assert p.protected is False and _held().protected is True


# ---- 2 and 3: a number no float holds, an answer nested too deeply: the flatten goes out ------------------------------------
def _served(content: bytes) -> md.HttpMarketData:
    feed = {md.FEED_HEADER: sorted(md.ALLOWED_FEEDS)[0]}
    return md.HttpMarketData(
        "http://md", client=client(lambda r: httpx.Response(200, content=content, headers=feed)), sleep=lambda s: None
    )


def _huge_quote(g: Rig, key: str) -> None:
    snap = d.snapshot(HEALTHY, HEALTHY + 0.04, g.clock.t)
    snap["latestQuote"][key] = HUGE
    g.data.quotes = _served(json.dumps({"snapshots": {sc.OCC: snap}}).encode()).quotes  # type: ignore[method-assign]


def _huge_bar(g: Rig) -> None:
    rows = g.minute_rows

    def minute_rows(to_hhmm: str, price: float = 100.0) -> None:
        rows(to_hhmm, price)
        g.data.minutes_rows["SPY"][-1]["c"] = HUGE

    g.minute_rows = minute_rows  # type: ignore[method-assign]


def _deep_quote(g: Rig) -> None:
    g.data.quotes = _served(DEEP).quotes  # type: ignore[method-assign]


BAD_DATA: dict[str, Callable[[Rig], None]] = {
    "a-huge-bid": lambda g: _huge_quote(g, "bp"),
    "a-huge-ask": lambda g: _huge_quote(g, "ap"),
    "a-huge-bar": _huge_bar,
    "a-deep-quote-answer": _deep_quote,
}


@pytest.mark.parametrize("bad", list(BAD_DATA))
def test_market_data_that_cannot_be_read_does_not_hold_back_the_flatten(tmp_path: Path, bad: str) -> None:
    g, p = _healthy(tmp_path)
    g.clock.t = sc.at("15:10")
    BAD_DATA[bad](g)
    _poll(g)
    assert g.gw.kinds() == ["flatten"] and p.exit_reason == "flatten"


def test_a_market_data_answer_nested_too_deeply_is_a_data_error() -> None:
    with pytest.raises(md.DataError):
        _served(DEEP).quotes([sc.OCC])


# ---- 4: an intent record and a reconcile answer -----------------------------------------------------------------------------
LEG: dict[str, Any] = {"kind": "exit", "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.5}
RECORD: dict[str, Any] = {
    "kind": "entry",
    "state": "closed",
    "status": "accepted",
    "codes": [],
    "legs": [LEG],
    "filled_qty": 1,
    "avg_entry": 1.5,
}
GARBAGE: dict[str, Any] = {
    "null": None,
    "true": True,
    "one": 1,
    "minus-one": -1,
    "fraction": 1.5,
    "infinite": float("inf"),
    "not-a-number": float("nan"),
    "huge": HUGE,
    "empty": "",
    "text": "x",
    "list": [],
    "list-of-null": [None],
    "object": {},
}


def _status(body: Any) -> it.IntentStatus:
    return gw(lambda r: httpx.Response(200, content=json.dumps(body).encode())).status(entry()["intent_id"])


def _reconcile(body: Any) -> it.Reconcile:
    return gw(lambda r: httpx.Response(200, content=json.dumps(body).encode())).reconcile()


@pytest.mark.parametrize("key", ["codes", "legs"])
@pytest.mark.parametrize("value", [None, True, 1, "x", {}])
def test_an_intent_record_whose_lists_are_no_lists_is_a_gateway_error(key: str, value: Any) -> None:
    with pytest.raises(it.GatewayError):
        _status({**RECORD, key: value})


@pytest.mark.parametrize("value", [None, True, 1, "x", {}])
def test_a_reconcile_answer_whose_codes_are_no_list_is_a_gateway_error(value: Any) -> None:
    with pytest.raises(it.GatewayError):
        _reconcile({"clean": True, "codes": value})


@pytest.mark.parametrize("kind", ["entry", "exit"])
@pytest.mark.parametrize("bad", list(GARBAGE))
def test_garbage_in_an_intent_record_raises_nothing_but_a_gateway_error(kind: str, bad: str) -> None:
    whole = {**RECORD, "kind": kind}
    bodies = [{**whole, k: GARBAGE[bad]} for k in RECORD]
    bodies += [{**whole, "legs": [{**LEG, k: GARBAGE[bad]}]} for k in LEG]
    for body in bodies:
        try:
            _status(body)
        except it.GatewayError:
            pass


def test_text_nested_too_deeply_to_print_raises_nothing_but_a_gateway_error() -> None:
    """The decoder may take a nesting that turning it into text does not."""
    for n in range(500, 12_000, 500):
        deep = "[" * n + "]" * n
        state = json.dumps(_state_body(as_of="@")).replace('"@"', deep)
        record = json.dumps({**RECORD, "state": "@"}).replace('"@"', deep)
        for text, read in ((state, "account"), (record, "status")):
            g = gw(lambda r, text=text: httpx.Response(200, content=text.encode()))
            try:
                g.status(entry()["intent_id"]) if read == "status" else g.account()
            except it.GatewayError:
                pass


def test_guard_what_the_gateway_sends_is_read_as_before() -> None:
    s = _status(RECORD)
    assert (s.state, s.filled_qty, s.gateway_close) == ("filled", 1, (1, 1.5))
    assert _reconcile({"clean": False, "codes": ["A"]}) == it.Reconcile(False, ("A",))
    assert _reconcile({"clean": True}) == it.Reconcile(True, ())


# ---- 5: the answer to an intent that was sent ---------------------------------------------------------------------------------
NOT_CODES: dict[str, Any] = {"null": None, "text": "x", "number": 1, "a-number-in-it": ["A", 1]}
ENDS = {200: "duplicate", 202: "accepted", 422: "refused HTTP_422", 401: "unknown", 503: "unknown"}


def _submitted(http: int, content: bytes) -> str:
    try:
        a = gw(lambda r: httpx.Response(http, content=content)).submit(entry())
    except it.GatewayUnknown:
        return "unknown"
    return f"{a.status} {a.code}".strip() + (f" {a.codes}" if a.codes else "")


@pytest.mark.parametrize("http", list(ENDS))
@pytest.mark.parametrize("bad", list(NOT_CODES))
def test_an_answer_whose_codes_are_no_list_of_text_ends_by_its_http_code(bad: str, http: int) -> None:
    """As an answer that is no JSON at all does."""
    body = json.dumps({"codes": NOT_CODES[bad]}).encode()
    assert _submitted(http, body) == _submitted(http, b"<html>") == ENDS[http]


@pytest.mark.parametrize("http", list(ENDS))
def test_no_answer_to_a_sent_intent_raises_anything_but_an_unknown_outcome(http: int) -> None:
    bodies = [
        json.dumps({"status": "accepted", "codes": [], k: v}) for k in ("status", "flat") for v in GARBAGE.values()
    ]
    bodies += ['{"status": ' + "[" * n + "]" * n + "}" for n in range(500, 12_000, 500)]
    for body in bodies:
        assert _submitted(http, body.encode()).split()[0] in ("unknown", "refused") or http in (200, 202)


@pytest.mark.parametrize("http", list(ENDS))
def test_a_flatten_whose_answer_has_no_codes_goes_out_once_and_the_poll_goes_on(tmp_path: Path, http: int) -> None:
    """Polls on after the flatten: every post of it is the same intent, as after an answer that is no JSON."""

    def posted(name: str, content: bytes) -> list[str]:
        g, p = _healthy(tmp_path / name)
        g.clock.t = sc.at("15:10")
        ids: list[str] = []

        def answer(r: httpx.Request) -> httpx.Response:
            doc = json.loads(r.content)
            assert doc["kind"] == "flatten"
            ids.append(doc["intent_id"])
            return httpx.Response(http, content=content)

        g.gw.submit = gw(answer).submit  # type: ignore[method-assign]
        for _ in range(3):
            g.quote(HEALTHY)
            _poll(g, 5)
        assert p.state == "exiting" and p.exit_ids == ids[:1]
        return ids

    ids = posted("codes", b'{"status": "accepted", "codes": null}')
    assert len(set(ids)) == 1 and len(ids) == len(posted("html", b"<html>"))
