"""The contract filters at their edges (`chain.pick` on the shipped `contract` rules): the delta floors and the minute
the late one starts, the ask cap, both spread caps, both volume floors, the quote's age and a quote stamped ahead of the
clock. The numbers are written here as config/options_clone.yaml has them, so a changed value fails a test."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import chain
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc
from tests.rig import Rig

NOW = sc.at("11:00")
PASSES = "passes"


def _pick(**kw: Any) -> str:
    """The one contract's fate: "passes", or the reason it was refused."""
    c = e.pick(NOW, **kw)
    if c.quote is not None:
        assert c.reasons == {}
        return PASSES
    ((why, n),) = c.reasons.items()
    assert n == 1 and c.miss is not None and c.miss["reason"] == why
    return why


# ---- contract.min_delta (0.35) and contract.min_delta_late (0.40) ---------------------------------------------------------
@pytest.mark.parametrize(
    ("delta", "outcome"),
    [
        (0.30, "delta-below-floor"),
        (0.34, "delta-below-floor"),
        (0.35, PASSES),
        (0.36, PASSES),
        (0.38, PASSES),
    ],
)
def test_a_delta_under_0_35_is_refused_and_0_35_itself_passes(delta: float, outcome: str) -> None:
    assert _pick(delta=delta) == outcome
    if outcome != PASSES:
        assert e.pick(NOW, delta=delta).miss == {
            "reason": "delta-below-floor",
            "expiry": d.DAY.isoformat(),
            "modelled": False,
            "delta": delta,
            "floor": 0.35,
        }


@pytest.mark.parametrize(
    ("delta", "outcome"),
    [
        (0.37, "delta-below-floor"),
        (0.39, "delta-below-floor"),
        (0.40, PASSES),
        (0.41, PASSES),
        (0.45, PASSES),
    ],
)
def test_late_in_the_day_a_delta_under_0_40_is_refused_and_0_40_itself_passes(delta: float, outcome: str) -> None:
    assert _pick(delta=delta, late=True) == outcome


def test_the_floor_is_on_the_size_of_the_delta_so_a_put_is_judged_alike() -> None:
    cfg = sc.cfg()
    cc = {**cfg["contract"], "quote_max_age_s": cfg["feeds"]["quote_max_age_s"]}
    occ = f"SPY{d.DAY:%y%m%d}P00100000"
    for delta, passes in ((-0.34, False), (-0.35, True), (-0.36, True)):
        snap = {occ: e.snap(NOW, delta=delta)}
        got = chain.pick(chain.parse_snapshots(snap), "SPY", "put", d.DAY, 100.0, NOW, cc, {occ: 5000.0}, set(), False)
        assert (got.quote is not None) is passes


# ---- contract.late_from (13:30) ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("when", "entered"),
    [
        ("13:00:00", True),
        ("13:29:00", True),
        ("13:29:59", True),
        ("13:30:00", False),  # the late floor is in force from 13:30:00
        ("13:30:01", False),
        ("14:00:00", False),
    ],
)
def test_a_delta_between_the_two_floors_is_taken_until_13_30_and_refused_from_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, entered: bool
) -> None:
    g = Rig(tmp_path, "11:00")
    g.clock.t = e.hms(when)
    e.ready(g, delta=0.37)  # over 0.35, under 0.40
    rec = e.look(g, monkeypatch)
    if entered:
        assert e.line_reason(rec) is None and len(e.entries_sent(g)) == 1
    else:
        assert e.line_reason(rec) == "delta-below-floor" and e.entries_sent(g) == []
        assert rec is not None and rec["signals"][0]["why"]["floor"] == 0.40


# ---- contract.max_ask (15.00) --------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("ask", "outcome"),
    [
        (10.01, PASSES),
        (12.00, PASSES),
        (14.99, PASSES),
        (15.00, PASSES),
        (15.01, "premium-over-cap"),
        (20.00, "premium-over-cap"),
    ],
)
def test_an_ask_over_15_00_is_refused_and_15_00_itself_passes(ask: float, outcome: str) -> None:
    assert _pick(bid=round(ask - 0.10, 2), ask=ask) == outcome


# ---- contract.max_spread_pct_of_mid (8) ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("bid", "ask", "outcome"),
    [
        (12.00, 12.50, PASSES),  # 4.1% of the mid
        (12.00, 12.99, PASSES),  # 7.9%
        (12.00, 13.00, PASSES),  # 8% exactly: 1.00 on a mid of 12.50
        (12.00, 13.01, "spread-too-wide"),  # 8.1%
        (12.00, 14.00, "spread-too-wide"),  # 15.4%
    ],
)
def test_a_spread_over_8_percent_of_the_mid_is_refused_and_8_percent_itself_passes(
    bid: float, ask: float, outcome: str
) -> None:
    assert (ask - bid) / ((ask + bid) / 2) * 100 == pytest.approx(8.0, abs=7.5)
    assert _pick(bid=bid, ask=ask) == outcome


# ---- contract.max_spread (5.00) ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("bid", "outcome"),
    [
        (12.49, PASSES),  # 2.51 wide
        (10.01, PASSES),  # 4.99
        (10.00, PASSES),  # 5.00 exactly
        (9.99, "spread-too-wide"),  # 5.01
        (5.00, "spread-too-wide"),  # 10.00
    ],
)
def test_a_spread_over_5_00_is_refused_and_5_00_itself_passes(bid: float, outcome: str) -> None:
    """The dollar cap on its own, against a 15.00 ask. A spread that wide is far over 8% of the mid, so the percent cap
    is lifted in this test's copy of the rules; the next test shows the two as shipped."""
    assert _pick(bid=bid, ask=15.00, contract={"max_spread_pct_of_mid": 1000}) == outcome
    if outcome != PASSES:
        miss = e.pick(NOW, bid=bid, ask=15.00, contract={"max_spread_pct_of_mid": 1000}).miss
        assert miss is not None and miss["max"] == 5.00


def test_as_shipped_the_percent_cap_refuses_long_before_the_dollar_cap_can() -> None:
    """Under the 15.00 ask cap, the widest spread the 8% cap lets through is about 1.15: the 5.00 cap never decides, and
    a change to it changes no decision while the other two stand."""
    assert _pick(bid=13.85, ask=15.00) == PASSES  # 1.15 wide, 7.97% of the mid
    assert _pick(bid=13.84, ask=15.00) == "spread-too-wide"  # 1.16 wide, 8.04%
    miss = e.pick(NOW, bid=13.84, ask=15.00).miss
    assert miss is not None and miss["spread"] == 1.16 and miss["spread"] < miss["max"] == 5.00


# ---- contract.min_volume_index (5000) and contract.min_volume (500) -------------------------------------------------------
@pytest.mark.parametrize(
    ("volume", "outcome"),
    [
        (2500, "volume-below-floor"),
        (4999, "volume-below-floor"),
        (5000, PASSES),
        (5001, PASSES),
        (9999, PASSES),
    ],
)
@pytest.mark.parametrize("root", ["SPY", "QQQ"])
def test_an_index_names_contract_needs_a_days_volume_of_5000(root: str, volume: int, outcome: str) -> None:
    assert _pick(root=root, volume=volume) == outcome


@pytest.mark.parametrize(
    ("volume", "outcome"),
    [
        (250, "volume-below-floor"),
        (499, "volume-below-floor"),
        (500, PASSES),
        (501, PASSES),
        (999, PASSES),
        (4999, PASSES),  # the index floor is not a single name's
    ],
)
def test_a_single_names_contract_needs_a_days_volume_of_500(volume: int, outcome: str) -> None:
    assert _pick(root="AAPL", volume=volume) == outcome


# ---- feeds.quote_max_age_s (5) and the quote stamped ahead of the clock (2 s, in code) ------------------------------------
@pytest.mark.parametrize(
    ("age_s", "outcome"),
    [(0.0, PASSES), (3.0, PASSES), (4.9, PASSES), (5.0, PASSES), (5.1, "stale-quote"), (8.0, "stale-quote")],
)
def test_a_quote_older_than_5_seconds_is_no_entry_candidate_and_one_of_5_seconds_is(age_s: float, outcome: str) -> None:
    assert _pick(age_s=age_s) == outcome


@pytest.mark.parametrize(
    ("ahead_s", "outcome"),
    [
        (1.0, PASSES),
        (1.5, PASSES),
        (2.0, PASSES),  # two seconds ahead exactly is still taken
        (2.1, "future-quote"),
        (3.0, "future-quote"),
        (6.0, "future-quote"),
    ],
)
def test_a_quote_stamped_more_than_2_seconds_ahead_of_the_clock_is_refused(ahead_s: float, outcome: str) -> None:
    assert _pick(age_s=-ahead_s) == outcome


@pytest.mark.parametrize(
    ("age_s", "fresh"),
    [(-2.1, False), (-2.0, True), (-1.5, True), (0.0, True), (5.0, True), (5.1, False)],
)
def test_a_bid_counts_as_fresh_between_2_seconds_ahead_and_5_seconds_old(age_s: float, fresh: bool) -> None:
    """`Quote.fresh`, the test the exit side puts to a bid, on the shipped age limit."""
    (q,) = chain.parse_snapshots({sc.OCC: e.snap(NOW, age_s=age_s)})
    assert q.age_s(NOW) == age_s
    assert q.fresh(NOW, float(sc.cfg()["feeds"]["quote_max_age_s"])) is fresh
