"""The three HTTP clients, against httpx's mock transport (no socket is opened)."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from quantdesk_core import contracts, ids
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


def test_intents_are_posted_once_to_the_configured_path_and_never_retried() -> None:
    calls: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        raise httpx.ReadTimeout("slow")

    g = it.HttpGateway("http://execution:8080", "/intents", "/reconcile", client=client(h))
    with pytest.raises(it.GatewayUnknown):
        g.submit(entry())
    assert len(calls) == 1 and calls[0].method == "POST" and calls[0].url.path == "/intents"


def test_an_intent_the_contract_refuses_is_never_sent() -> None:
    bad = entry()
    bad["order"]["type"] = "market"  # an entry must be a limit or a stop-limit
    g = it.HttpGateway("http://x", "/intents", "/reconcile", client=client(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ContractError):
        g.submit(bad)


def test_a_refusal_carries_its_code_and_an_acceptance_its_id() -> None:
    e = entry()
    g = it.HttpGateway(
        "http://x",
        "/intents",
        "/reconcile",
        client=client(lambda r: httpx.Response(409, json={"code": "DUPLICATE_TERMS"})),
    )
    a = g.submit(e)
    assert a.refused and a.code == "DUPLICATE_TERMS" and a.intent_id == e["intent_id"]
    g2 = it.HttpGateway(
        "http://x", "/intents", "/reconcile", client=client(lambda r: httpx.Response(202, json={"status": "accepted"}))
    )
    assert not g2.submit(e).refused


def test_a_404_on_a_status_is_unknown_never_absent() -> None:
    g = it.HttpGateway("http://x", "/intents", "/reconcile", client=client(lambda r: httpx.Response(404)))
    s = g.status(entry()["intent_id"])
    assert s.state == "unknown" and not s.terminal


def test_status_and_reconcile_answers_are_parsed() -> None:
    iid = entry()["intent_id"]

    def h(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/reconcile"):
            return httpx.Response(
                200,
                json={
                    "as_of": NOW.isoformat(),
                    "armed": True,
                    "ok": True,
                    "ledger_ok": True,
                    "positions": [{"symbol": sc.OCC, "qty": 1, "asset_class": "option", "mark": 1.4, "ours": True}],
                    "unknown_positions": [],
                },
            )
        return httpx.Response(
            200,
            json={
                "state": "filled",
                "filled_qty": 1,
                "avg_fill_price": 1.5,
                "filled_at": NOW.isoformat(),
                "protection": {"state": "resting"},
            },
        )

    g = it.HttpGateway("http://x", "/intents", "/reconcile", client=client(h))
    s = g.status(iid)
    assert s.state == "filled" and s.protection.state == "resting" and s.avg_fill_price == 1.5
    a = g.account()
    assert a.held() == {sc.OCC} and a.marks() == {sc.OCC: 1.4} and a.armed


def test_a_reconcile_answer_with_a_naive_time_is_refused() -> None:
    g = it.HttpGateway(
        "http://x",
        "/intents",
        "/reconcile",
        client=client(
            lambda r: httpx.Response(
                200,
                json={"as_of": "2026-12-02T10:30:00", "armed": True, "ok": True, "ledger_ok": True, "positions": []},
            )
        ),
    )
    with pytest.raises(it.GatewayError):
        g.account()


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
        bad = sc.cfg()
        (bad[path] if path else bad)[key] = "x"
        with pytest.raises(ConfigFileError):
            validate(bad)
    slow = sc.cfg()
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
