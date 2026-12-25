"""The three HTTP clients, against httpx's mock transport (no socket is opened)."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from quantdesk_core import contracts, ids
from quantdesk_core.clock import ET
from quantdesk_core.contracts import ContractError

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.apiclient import HttpApi
from quantdesk_options_clone.config import ConfigFileError, load_config, validate
from quantdesk_options_clone.marketdata import DataError, HttpMarketData
from tests import scenario as sc

NOW = dt.datetime(2026, 12, 2, 15, 30, tzinfo=dt.UTC)


def client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def entry() -> dict[str, Any]:
    return it.entry_intent(
        account_ref="live-main",
        session=sc.DAY,
        root="SPY",
        occ=sc.OCC,
        setup="retest",
        qty=1,
        limit=1.53,
        stop=1.15,
        ask=1.5,
        ttl_s=100,
        decided=NOW,
        now=NOW,
    )


def gw(handler: Any) -> it.HttpGateway:
    from pydantic import SecretStr

    return it.HttpGateway(
        "http://execution:8000",
        "/v1/intents",
        "/v1/heartbeat",
        "/v1/state/options_clone",
        "/v1/reconcile/options_clone",
        "options-clone-1",
        SecretStr("k"),
        client=client(handler),
        clock=lambda: 1_700_000_000,
        today=lambda: sc.DAY,
    )


def state_body(**kw: Any) -> dict[str, Any]:
    return {
        "as_of": NOW.isoformat(),
        "engine": "options_clone",
        "armed": True,
        "kill_state": 0,
        "entries_off_codes": [],
        "ledger_ok": True,
        "positions": [
            {
                "intent_id": entry()["intent_id"],
                "asset_class": "option",
                "symbol": "SPY",
                "occ": sc.OCC,
                "qty": 1,
                "avg_price": 1.5,
                "stop_price": 1.1,
                "protected_at_broker": True,
            }
        ],
        "reconcile": {"clean": True, "codes": [], "as_of": NOW.isoformat()},
        **kw,
    }


def test_intents_are_posted_once_signed_over_the_body_to_the_published_path_and_never_retried() -> None:
    from pydantic import SecretStr
    from quantdesk_core.publish import sign

    calls: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        raise httpx.ReadTimeout("slow")

    g = gw(h)
    with pytest.raises(it.GatewayUnknown):
        g.submit(entry())
    assert len(calls) == 1 and calls[0].method == "POST" and calls[0].url.path == "/v1/intents"
    r = calls[0]
    assert r.headers["x-qd-key-id"] == "options-clone-1"
    assert r.headers["x-qd-signature"] == sign(r.content, SecretStr("k"), int(r.headers["x-qd-timestamp"]))
    with pytest.raises(it.GatewayUnknown):
        g.submit(entry())  # the identical intent is re-signed at a later second: never a replay
    assert calls[1].headers["x-qd-timestamp"] != calls[0].headers["x-qd-timestamp"]


def test_reads_are_signed_over_the_request_line() -> None:
    from pydantic import SecretStr
    from quantdesk_core.publish import sign

    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=state_body())

    gw(h).account()
    assert seen[0].url.path == "/v1/state/options_clone"
    assert seen[0].headers["x-qd-signature"] == sign(b"GET /v1/state/options_clone", SecretStr("k"), 1_700_000_000)


def test_the_heartbeat_is_posted_and_a_missed_one_never_raises() -> None:
    ok = gw(lambda r: httpx.Response(200, json={"status": "ok", "codes": []}))
    assert ok.heartbeat() is True

    def boom(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert gw(boom).heartbeat() is False


def test_an_intent_the_contract_refuses_is_never_sent() -> None:
    bad = entry()
    bad["order"]["type"] = "market"  # an entry must be a limit or a stop-limit
    with pytest.raises(ContractError):
        gw(lambda r: httpx.Response(200, json={})).submit(bad)


def test_a_refusal_carries_its_codes_and_an_acceptance_its_words() -> None:
    e = entry()
    for status in (400, 409, 422):
        a = gw(
            lambda r, s=status: httpx.Response(s, json={"status": "refused", "codes": ["KILL_1", "QUOTE_STALE"]})
        ).submit(e)
        assert (
            a.refused and a.code == "KILL_1" and a.codes == ("KILL_1", "QUOTE_STALE") and a.intent_id == e["intent_id"]
        )
    assert (
        gw(lambda r: httpx.Response(202, json={"status": "accepted", "codes": [], "qty": 1})).submit(e).status
        == "accepted"
    )
    assert gw(lambda r: httpx.Response(200, json={"status": "duplicate", "codes": []})).submit(e).status == "duplicate"
    prot = gw(
        lambda r: httpx.Response(
            200, json={"status": "already_protected", "codes": [], "stop_price": 19.0, "state": "open"}
        )
    ).submit(e)
    assert prot.status == "already_protected" and not prot.refused
    out = gw(
        lambda r: httpx.Response(202, json={"status": "accepted", "codes": [], "flat": False, "state": "open"})
    ).submit(e)
    assert out.flat is False


def test_a_401_or_a_503_is_never_a_final_answer_and_a_passing_refusal_is_run_again() -> None:
    e = entry()
    for status, code in (
        (401, "REPLAYED"),
        (401, "UNAUTHENTICATED"),
        (503, "OUTCOME_UNKNOWN"),
        (503, "UPSTREAM_UNAVAILABLE"),
    ):
        with pytest.raises(it.GatewayUnknown):
            gw(lambda r, s=status, c=code: httpx.Response(s, json={"status": "unknown", "codes": [c]})).submit(e)
    for code, passing in (
        ("BROKER_UNREADABLE", True),
        ("EXIT_FAILED", True),
        ("LEASE_NOT_HELD", True),
        ("LEASE_EXPIRED", True),
        ("NO_TRADE", False),
        ("KILL_1", False),
    ):
        a = gw(lambda r, c=code: httpx.Response(422, json={"status": "refused", "codes": [c]})).submit(e)
        assert a.passing is passing


def test_a_404_on_a_status_is_unknown_never_absent() -> None:
    s = gw(lambda r: httpx.Response(404)).status(entry()["intent_id"])
    assert s.state == "unknown" and not s.terminal


def test_each_intent_is_read_from_its_own_record_with_the_documented_fixtures() -> None:
    """Fixtures from quantdesk-execution docs/engine-api.md: an entry lists its stop leg as oto_leg; an exit lists only its own
    legs and is working or done; a refused entry shows its answer and codes."""
    iid = entry()["intent_id"]
    doc_entry = {
        "intent_id": iid,
        "kind": "entry",
        "status": "accepted",
        "codes": [],
        "state": "open",
        "filled_qty": 1,
        "avg_entry": 1.5,
        "held": 1,
        "stop_order_id": "b-00002",
        "legs": [
            {
                "client_order_id": iid + "-e0",
                "broker_order_id": "b-00001",
                "kind": "entry",
                "state": "filled",
                "broker_status": "filled",
                "qty": 1,
                "filled_qty": 1,
                "avg_price": 1.5,
            },
            {
                "client_order_id": None,
                "broker_order_id": "b-00002",
                "kind": "protect",
                "state": "oto_leg",
                "broker_status": "new",
                "qty": 1,
                "filled_qty": 0,
                "avg_price": None,
            },
        ],
    }
    s = it.parse_status(iid, doc_entry, protected=True)
    assert s.state == "filled" and s.protection.state == "resting" and s.answer == "accepted"
    exit_doc: dict[str, Any] = {
        "intent_id": "x",
        "kind": "exit",
        "status": "accepted",
        "codes": [],
        "state": "working",
        "filled_qty": 0,
        "avg_entry": None,
        "stop_order_id": None,
        "legs": [
            {
                "client_order_id": "x-x0",
                "broker_order_id": "b-3",
                "kind": "exit",
                "state": "sent",
                "broker_status": "new",
                "qty": 1,
                "filled_qty": 0,
                "avg_price": None,
            }
        ],
    }
    # the gateway's own close: the entry reads closed, with a filled flatten leg nobody asked for and no filled stop
    flat_leg = {
        **doc_entry["legs"][0],
        "client_order_id": f"{iid}-f0",
        "kind": "flatten",
        "filled_qty": 1,
        "avg_price": 1.2,
    }
    own = it.parse_status(iid, {**doc_entry, "state": "closed", "legs": [*doc_entry["legs"], flat_leg]})
    assert own.state == "filled" and own.gateway_close == (1, 1.2) and own.protection.state == "none"
    assert s.gateway_close is None  # an open trade has none
    stopped = {**doc_entry["legs"][1], "broker_status": "filled", "filled_qty": 1, "avg_price": 1.1}
    by_stop = it.parse_status(iid, {**doc_entry, "state": "closed", "legs": [doc_entry["legs"][0], stopped]})
    assert by_stop.gateway_close is None and by_stop.protection.state == "filled"  # a stop that filled is the stop's
    own_exit = it.parse_status(iid, {**doc_entry, "state": "closed"})  # the engine's exit: its legs are not listed here
    assert own_exit.gateway_close is None
    assert it.parse_status("x", exit_doc).state == "working"
    done = {
        **exit_doc,
        "state": "done",
        "filled_qty": 1,
        "legs": [
            {**exit_doc["legs"][0], "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.4}
        ],
    }
    d = it.parse_status("x", done)
    assert d.state == "filled" and d.filled_qty == 1 and d.avg_fill_price == 1.4
    unfilled = {
        **exit_doc,
        "state": "done",
        "legs": [{**exit_doc["legs"][0], "state": "cancelled", "broker_status": "canceled"}],
    }
    assert it.parse_status("x", unfilled).state == "cancelled"
    not_out = {
        "intent_id": "x",
        "kind": "exit",
        "status": "accepted",
        "codes": [],
        "state": "accepted",
        "filled_qty": 0,
        "legs": [],
    }
    assert it.parse_status("x", not_out).state == "pending"  # accepted with flat false: not out yet, never replaced
    refused = {
        "intent_id": iid,
        "kind": "entry",
        "status": "refused",
        "codes": ["KILL_1"],
        "state": "aborted",
        "filled_qty": 0,
        "legs": [],
    }
    r = it.parse_status(iid, refused)
    assert r.state == "rejected" and r.code == "KILL_1"
    unknown = {
        "intent_id": iid,
        "kind": "entry",
        "status": "unknown",
        "codes": ["OUTCOME_UNKNOWN"],
        "state": "received",
        "filled_qty": 0,
        "legs": [],
    }
    assert it.parse_status(iid, unknown).state == "unknown"
    stop_filled = {
        **doc_entry,
        "state": "closed",
        "legs": [
            doc_entry["legs"][0],
            {**doc_entry["legs"][1], "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.1},
        ],
    }
    sf = it.parse_status(iid, stop_filled)
    assert sf.protection.state == "filled" and sf.protection.avg_fill_price == 1.1


def test_the_published_lifecycle_is_read_in_the_engines_words() -> None:
    iid = entry()["intent_id"]

    def lifecycle(state: str, filled: int = 0, legs: list[dict[str, Any]] | None = None) -> it.IntentStatus:
        body = {
            "intent_id": iid,
            "kind": "entry",
            "state": state,
            "filled_qty": filled,
            "avg_entry": 1.5 if filled else None,
            "held": filled,
            "legs": legs or [],
        }

        def h(r: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=state_body() if r.url.path.startswith("/v1/state") else body)

        return gw(h).status(iid)

    assert lifecycle("entering").state == "working"
    assert lifecycle("entering", 1).state == "partially_filled"
    s = lifecycle("open", 1)
    assert s.state == "filled" and s.avg_fill_price == 1.5 and s.protection.state == "resting"
    assert lifecycle("aborted").state == "cancelled" and lifecycle("absent").state == "unknown"
    stop = [{"kind": "protect", "state": "filled", "broker_status": "filled", "filled_qty": 1, "avg_price": 1.1}]
    closed = lifecycle("closed", 1, stop)
    assert closed.protection.state == "filled" and closed.protection.avg_fill_price == 1.1


def test_the_engine_state_is_the_account() -> None:
    a = gw(lambda r: httpx.Response(200, json=state_body(kill_state=1, entries_off_codes=["PAGE_LOST"]))).account()
    assert (
        a.held() == {sc.OCC}
        and a.armed
        and a.ok
        and a.ledger_ok
        and a.kill_state == 1
        and a.entries_off_codes == ("PAGE_LOST",)
    )
    dirty = gw(
        lambda r: httpx.Response(
            200, json=state_body(reconcile={"clean": False, "codes": ["UNKNOWN_POSITION"], "as_of": NOW.isoformat()})
        )
    ).account()
    assert not dirty.ok and dirty.unknown_positions == ("UNKNOWN_POSITION",)
    rec = gw(lambda r: httpx.Response(200, json={"clean": False, "codes": ["X"], "as_of": NOW.isoformat()})).reconcile()
    assert rec.clean is False and rec.codes == ("X",)


def test_a_state_answer_with_a_naive_time_is_refused() -> None:
    with pytest.raises(it.GatewayError):
        gw(lambda r: httpx.Response(200, json=state_body(as_of="2026-12-02T10:30:00"))).account()


@pytest.mark.parametrize("read", ["account", "status", "reconcile"])
def test_an_answer_nested_too_deeply_to_decode_is_a_gateway_error(read: str) -> None:
    deep = b'{"positions": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"
    g = gw(lambda r: httpx.Response(200, content=deep))
    with pytest.raises(it.GatewayError):
        g.status(entry()["intent_id"]) if read == "status" else getattr(g, read)()


def test_a_cancel_intent_names_its_target_and_carries_no_order() -> None:
    e = entry()
    c = it.cancel_intent(
        account_ref="live-main", session=sc.DAY, root="SPY", occ=sc.OCC, target=e["intent_id"], price_hint=1.5, now=NOW
    )
    assert c["kind"] == "cancel" and c["target_intent_id"] == e["intent_id"]
    assert not {"order", "qty", "protection"} & set(c)
    again = it.cancel_intent(
        account_ref="live-main",
        session=sc.DAY,
        root="SPY",
        occ=sc.OCC,
        target=e["intent_id"],
        price_hint=1.5,
        now=NOW + dt.timedelta(seconds=40),
        decided=NOW,
    )
    assert (
        again["intent_id"]
        == it.cancel_intent(
            account_ref="live-main",
            session=sc.DAY,
            root="SPY",
            occ=sc.OCC,
            target=e["intent_id"],
            price_hint=1.5,
            now=NOW,
            decided=NOW,
        )["intent_id"]
    )


def test_the_same_decision_has_the_same_id_and_a_different_term_a_different_one() -> None:
    a, b = entry(), entry()
    assert a["intent_id"] == b["intent_id"]
    c = it.entry_intent(
        account_ref="live-main",
        session=sc.DAY,
        root="SPY",
        occ=sc.OCC,
        setup="retest",
        qty=1,
        limit=1.54,
        stop=1.15,
        ask=1.5,
        ttl_s=100,
        decided=NOW,
        now=NOW + dt.timedelta(seconds=9),
    )
    assert c["intent_id"] != a["intent_id"]
    assert ids.verify_intent_id(a) == a["intent_id"] and ids.compare_terms(a, c) == [
        "order.limit_price",
        "risk.max_loss_usd",
    ]
    contracts.validate("intent", a)


def test_market_data_never_names_a_feed_and_refuses_an_unstamped_or_other_feed_answer() -> None:
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"bars": {"SPY": []}}, headers={"x-qd-feed": "sip"})

    md = HttpMarketData("http://md", client=client(h))
    md.minutes(["SPY"], NOW, NOW + dt.timedelta(minutes=5))
    md.daily(["SPY"], NOW, NOW)
    assert seen and all("feed" not in r.url.params for r in seen)
    for headers in ({}, {"x-qd-feed": "iex"}, {"x-qd-feed": "indicative"}):
        bad = HttpMarketData(
            "http://md", client=client(lambda r, hd=headers: httpx.Response(200, json={"bars": {}}, headers=hd))
        )
        with pytest.raises(DataError):
            bad.minutes(["SPY"], NOW, NOW)
    with pytest.raises(DataError):
        md._get("/bars", {"feed": "sip"})


def test_market_data_option_quote_halt_and_calendar_shapes() -> None:
    def h(r: httpx.Request) -> httpx.Response:
        p = r.url.path
        if p.startswith("/option/quote/"):
            return httpx.Response(
                200,
                json={"snapshots": {sc.OCC: {"latestQuote": {"bp": 1, "ap": 1.1, "t": NOW.isoformat()}}}},
                headers={"x-qd-feed": "opra"},
            )
        if p.startswith("/halt/"):
            return httpx.Response(
                200, json={"symbol": "SPY", "halted": True, "halted_at": NOW.isoformat(), "resumed_at": None}
            )
        return httpx.Response(
            200,
            json={
                "as_of": NOW.isoformat(),
                "broker_time": NOW.isoformat(),
                "start": "2026-11-01",
                "end": "2026-12-31",
                "days": [{"date": "2026-12-02", "open": "09:30", "close": "16:00"}],
            },
        )

    md = HttpMarketData("http://md", client=client(h))
    assert sc.OCC in md.quotes([sc.OCC])
    assert md.halt("SPY").halted
    cal, bt = md.calendar()
    assert cal.session_for(dt.date(2026, 12, 2)) is not None and bt.tzinfo is not None


def test_an_api_answer_nested_too_deeply_to_decode_is_no_answer() -> None:
    deep = b'{"items": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"
    api = HttpApi("http://api", client=client(lambda r: httpx.Response(200, content=deep)))
    assert api.focus() == (None, None)
    assert api.edition(sc.DAY) is None


def test_api_reads_focus_and_edition_signs_the_request_line_and_fails_to_none() -> None:
    from pydantic import SecretStr
    from quantdesk_core.publish import sign

    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if r.url.path == "/api/focus":
            return httpx.Response(
                200,
                json={"session": "2026-12-02", "items": [{"symbol": "SPY", "rank": 1, "bias": "call"}], "as_of": "x"},
            )
        return httpx.Response(500)

    api = HttpApi(
        "http://api", client=client(h), key_id="options-clone", key=SecretStr("k"), clock=lambda: 1_700_000_000
    )
    focus, ed = api.focus()
    assert ed == "2026-12-02" and focus is not None and focus["items"][0]["symbol"] == "SPY"
    r = seen[0]
    assert r.headers["x-qd-key-id"] == "options-clone" and r.headers["x-qd-timestamp"] == "1700000000"
    assert r.headers["x-qd-signature"] == sign(b"GET /api/focus", SecretStr("k"), 1_700_000_000)
    assert api.edition(sc.DAY) is None


def test_the_shipped_config_is_valid_and_a_forbidden_key_is_refused(tmp_path: Any) -> None:
    cfg = load_config(sc.ROOT / "config" / "options_clone.yaml")
    assert cfg["feeds"]["quote_max_age_s"] == 5 and cfg["feeds"]["max_skew_s"] == 2
    for path, key in (
        ("feeds", "quote_stale_flat_s"),
        ("feeds", "option"),
        ("feeds", "stock"),
        ("", "orders"),
        ("", "account"),
    ):
        bad = sc.raw()
        (bad[path] if path else bad)[key] = "x"
        with pytest.raises(ConfigFileError):
            validate(bad)
    slow = sc.raw()
    slow["feeds"]["quote_max_age_s"] = 60
    with pytest.raises(ConfigFileError):
        validate(slow)


def test_only_a_quote_market_data_calls_usable_may_be_entered() -> None:
    from quantdesk_options_clone import chain

    base = {
        "latestQuote": {"bp": 1.0, "ap": 1.04, "t": NOW.isoformat()},
        "greeks": {"delta": 0.5},
        "dailyBar": {"v": 9000},
    }
    cfg = {**sc.cfg()["contract"], "quote_max_age_s": 5}
    for flag, ok in ((True, True), (False, False), (None, False), ("yes", False)):
        snap = dict(base) if flag is None else {**base, "usable": flag}
        quotes = chain.parse_snapshots({sc.OCC: snap})
        got = chain.pick(quotes, "SPY", "call", sc.DAY, 100.0, NOW, cfg, {sc.OCC: 9e3}, set(), False)
        assert (got.quote is not None) is ok
        if not ok:
            assert got.reasons == {"quote-not-usable": 1}


def test_the_chain_marks_a_quote_unusable_when_market_data_failed_it_and_follows_pages() -> None:
    seen: list[httpx.Request] = []
    snap = {"latestQuote": {"bp": 1, "ap": 1.1, "t": NOW.isoformat()}}

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if "page_token" in r.url.params:
            return httpx.Response(
                200,
                json={"snapshots": {"SPY261202P00100000": snap}, "next_page_token": None},
                headers={"x-qd-feed": "opra"},
            )
        return httpx.Response(
            200,
            json={"snapshots": {sc.OCC: snap}, "quality_failures": {sc.OCC: ["QUOTE_STALE"]}, "next_page_token": "t2"},
            headers={"x-qd-feed": "opra"},
        )

    got = HttpMarketData("http://md", client=client(h)).chain("SPY", sc.DAY)
    assert got[sc.OCC]["usable"] is False and got["SPY261202P00100000"]["usable"] is True
    assert seen[0].url.params["expiry"] == "2026-12-02" and seen[1].url.params["page_token"] == "t2"


def test_usable_is_read_from_the_contracts_own_quote_and_only_true_counts() -> None:
    for body, want in (({"usable": True}, True), ({"usable": False}, False), ({}, False), ({"usable": "true"}, False)):
        md = HttpMarketData(
            "http://md", client=client(lambda r, b=body: httpx.Response(200, json=b, headers={"x-qd-feed": "opra"}))
        )
        assert md.usable(sc.OCC) is want


def test_contracts_ask_for_the_range_with_expiry_gte_and_expiry_lte() -> None:
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(
            200, json={"root": "SPY", "contracts": [], "open_interest": {sc.OCC: 12}, "next_page_token": None}
        )

    md = HttpMarketData("http://md", client=client(h))
    assert md.contracts("SPY", sc.DAY) == {sc.OCC: 12.0}
    md.contracts("SPY", sc.DAY, dt.date(2026, 12, 9))
    assert seen[0].url.params["expiry"] == "2026-12-02" and "expiry_lte" not in seen[0].url.params
    assert seen[1].url.params["expiry_gte"] == "2026-12-02" and seen[1].url.params["expiry_lte"] == "2026-12-09"


def test_the_calendar_is_asked_for_a_window_and_a_missing_broker_time_is_refused() -> None:
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"start": "2026-11-01", "end": "2026-12-31", "days": [], "broker_time": None})

    with pytest.raises(DataError):
        HttpMarketData("http://md", client=client(h)).calendar()
    assert {"start", "end"} <= set(seen[0].url.params)


def test_the_calendar_window_stays_inside_what_market_data_holds() -> None:
    """Market-data holds 10 days before its UTC date and answers 503 for a range reaching further back; in the New York
    evening its date is a day ahead. A start earlier than 9 days back failed every read and stopped the session job."""
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(
            200,
            json={
                "start": r.url.params["start"],
                "end": r.url.params["end"],
                "days": [],
                "broker_time": dt.datetime.now(dt.UTC).isoformat(),
            },
        )

    HttpMarketData("http://md", client=client(h)).calendar()
    today = dt.datetime.now(ET).date()
    start, end = (dt.date.fromisoformat(seen[0].url.params[k]) for k in ("start", "end"))
    assert today - dt.timedelta(days=9) <= start <= today - dt.timedelta(days=5)
    assert end >= today + dt.timedelta(days=14)


def test_the_pipeline_get_routes_the_brokers_paths_and_translates_the_contracts_answer() -> None:
    from quantdesk_options_clone.marketdata import PipelineGet

    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if r.url.path.startswith("/option/contracts/"):
            return httpx.Response(
                200,
                json={"contracts": [{"expiration_date": "2026-12-02"}], "open_interest": {}, "next_page_token": None},
            )
        return httpx.Response(200, json={"bars": {}}, headers={"x-qd-feed": "sip"})

    g = PipelineGet("http://md", client=client(h))
    r = g(
        "/v2/options/contracts",
        {"underlying_symbols": "SPY", "expiration_date_gte": "2026-12-02", "expiration_date_lte": "2026-12-09"},
    )
    assert r.json()["option_contracts"] == [{"expiration_date": "2026-12-02"}]
    assert seen[0].url.path == "/option/contracts/SPY" and seen[0].url.params["expiry_gte"] == "2026-12-02"
    g("/v2/stocks/bars", {"symbols": "SPY", "timeframe": "1Day"})
    assert seen[1].url.path == "/bars" and "feed" not in seen[1].url.params
    unstamped = PipelineGet("http://md", client=client(lambda r: httpx.Response(200, json={"bars": {}})))
    with pytest.raises(DataError):
        unstamped("/v2/stocks/bars", {"symbols": "SPY"})


def test_the_api_reads_an_edition_of_a_kind_with_a_signed_request_line() -> None:
    from pydantic import SecretStr

    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"kind": "radar", "session": "2026-12-02", "edition": {"tickers": []}})

    api = HttpApi("http://api", client=client(h), key_id="options-clone", key=SecretStr("k"))
    assert api.edition(sc.DAY, "radar") == {"tickers": []}
    assert seen[0].url.path == "/api/edition/2026-12-02" and seen[0].url.params["kind"] == "radar"


def test_the_gateways_own_expiry_flatten_reads_as_its_close() -> None:
    """The entry's record as execution gives it after its own EXPIRY_FLAT (taken from execution's rig at e6d22f5): the
    trade closed, the stop cancelled unfilled, and a filled flatten leg under the entry's id that no intent asked for."""
    iid = "qd-options_clone-20261204-a504422c520fd466"
    leg = {"qty": 1, "filled_qty": 1}
    view: dict[str, Any] = {
        "intent_id": iid,
        "kind": "entry",
        "status": "accepted",
        "codes": [],
        "state": "closed",
        "filled_qty": 1,
        "avg_entry": 2.0,
        "held": 0,
        "stop_order_id": None,
        "stop_pending": None,
        "legs": [
            {**leg, "client_order_id": f"{iid}-e0", "broker_order_id": "b-00001", "kind": "entry", "state": "filled"}
            | {"broker_status": "filled", "avg_price": 2.0},
            {
                **leg,
                "client_order_id": f"{iid}-p0",
                "broker_order_id": "b-00002",
                "kind": "protect",
                "state": "canceled",
            }
            | {"broker_status": "new", "filled_qty": 0, "avg_price": None},
            {**leg, "client_order_id": f"{iid}-f0", "broker_order_id": "b-00003", "kind": "flatten", "state": "filled"}
            | {"broker_status": "filled", "avg_price": 1.9},
        ],
    }
    s = it.parse_status(iid, view)
    assert s.state == "filled" and s.avg_fill_price == 2.0 and s.gateway_close == (1, 1.9)
    unpriced = {**view, "legs": [*view["legs"][:2], {**view["legs"][2], "avg_price": None}]}
    assert it.parse_status(iid, unpriced).gateway_close == (1, None)  # closed all the same; the price is not guessed
