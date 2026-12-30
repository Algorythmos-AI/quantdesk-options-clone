"""`names.expiry: nearest`, the shipped word: what the engine asks for, chooses, buys and says under it. These tests hold
the behaviour the third word (`tests/test_names_after_last_day.py`) must leave alone, and the helpers both files use."""

from __future__ import annotations

import datetime as dt
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from quantdesk_options_clone import chain
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.runner import Name
from quantdesk_options_clone.setups import Mark
from tests import doubles as d
from tests import edges as e
from tests import scenario as sc
from tests.ported import world as w
from tests.rig import Rig
from tests.test_replay_marks import _daily_rows

FOCUS = ("AMZN", "META")
EVERY = (*FOCUS, "SPY", "QQQ")
TODAY = d.DAY  # Wednesday 2 December 2026
TOMORROW = TODAY + dt.timedelta(days=1)
FRIDAY = TODAY + dt.timedelta(days=2)
TITLE = "Options clone: no purchase today"
Asked = list[tuple[str, dt.date, dt.date | None]]


def occ(root: str, day: dt.date) -> str:
    return f"{root}{day:%y%m%d}C00100000"


class Listing:
    """market-data's list of contracts: it answers for the dates it is asked for, and keeps the questions."""

    def __init__(self, dates: Mapping[str, Sequence[dt.date]]) -> None:
        self.dates = dates
        self.asked: Asked = []

    def __call__(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]:
        self.asked.append((root, expiry, last))
        return {occ(root, x): 5000.0 for x in self.dates.get(root, ()) if expiry <= x <= (last or expiry)}


def desk(
    tmp: Path,
    listing: Callable[..., dict[str, float]],
    hhmm: str = "09:25",
    *,
    word: str | None = None,
    day: dt.date = TODAY,
    half: bool = False,
    before: Rig | None = None,
) -> Rig:
    """A runner that has not armed yet: clean daily bars for every root, today's focus edition, and `listing` as the
    list of contracts. `before`: the process it takes the place of, whose order service it goes on with."""
    g = Rig(tmp, hhmm, day, half, expiry=word)
    g.r.names.clear()
    g.data.daily_rows = {r: _daily_rows(day, "2025-11-03", base=100.0 + i) for i, r in enumerate(EVERY)}
    g.data.contracts = listing  # type: ignore[method-assign]
    g.r.desk = list(EVERY)
    g.api.focus_doc = {"items": [{"symbol": x, "rank": i + 1} for i, x in enumerate(FOCUS)]}
    g.api.edition_name = day.isoformat()
    if before is not None:
        g.gw = g.r.gateway = g.r.book.g = before.gw
    g.sync()
    return g


def poll_at(g: Rig, hhmm: str, sec: int = 0) -> None:
    g.clock.t = sc.at(hhmm, sec, g.day)
    g.sync()
    g.r.step()


def refusing(g: Rig, answers: Sequence[tuple[str, ...]]) -> None:
    """The order service refuses each new entry with the next of `answers`, all its codes in one answer."""
    left = iter(answers)

    def submit(intent: Mapping[str, Any]) -> it.Ack:
        g.gw.sent.append(dict(intent))
        codes = next(left)
        return it.Ack("refused", str(intent["intent_id"]), codes[0], codes)

    g.gw.submit = submit  # type: ignore[method-assign]


def try_to_buy(g: Rig, monkeypatch: pytest.MonkeyPatch, expiry: dt.date, times: int = 1) -> list[str | None]:
    """A signal on each of the next `times` bars, on a contract of `expiry` that passes every filter. The reason each
    was refused for; None for one that went out."""
    out = []
    for _ in range(times):
        e.ready(g, expiry=expiry)
        out.append(e.line_reason(e.look(g, monkeypatch)))
        g.clock.advance(120)
    return out


# ---- the date a name gets --------------------------------------------------------------------------------------------
def test_todays_contract_is_the_nearest_one_and_is_taken_with_one_question(tmp_path: Path) -> None:
    listing = Listing(dict.fromkeys(EVERY, (TODAY, TOMORROW, FRIDAY)))
    g = desk(tmp_path, listing)
    assert g.r.arm()
    assert {k: n.expiry for k, n in g.r.names.items()} == dict.fromkeys((*FOCUS, "QQQ"), TODAY)
    assert listing.asked == [(r, TODAY, None) for r in (*FOCUS, "QQQ")]


def test_without_one_today_the_first_within_seven_days_is_taken(tmp_path: Path) -> None:
    listing = Listing({"AMZN": (FRIDAY, TOMORROW), "META": (TODAY + dt.timedelta(days=8),), "QQQ": (TODAY,)})
    g = desk(tmp_path, listing)
    assert g.r.arm()
    assert {k: n.expiry for k, n in g.r.names.items()} == {"AMZN": TOMORROW, "QQQ": TODAY}
    week = (TOMORROW, TODAY + dt.timedelta(days=7))
    assert listing.asked == [
        ("AMZN", TODAY, None),
        ("AMZN", *week),
        ("META", TODAY, None),
        ("META", *week),
        ("QQQ", TODAY, None),
    ]


def _first_listed(
    contracts: Callable[..., dict[str, float]], root: str, day: dt.date, within: int, word: str
) -> tuple[dt.date | None, dict[str, float]]:
    """The choice as it was before the third word, kept here to compare with."""
    oi = contracts(root, day)
    if oi:
        return day, oi
    if word != "nearest":
        return None, {}
    last = day + dt.timedelta(days=within)
    by_expiry: dict[dt.date, dict[str, float]] = {}
    for sym, n in contracts(root, day + dt.timedelta(days=1), last).items():
        c = chain.parse_occ(sym)
        if c is not None and c.root == root and day < c.expiry <= last:
            by_expiry.setdefault(c.expiry, {})[sym] = n
    if not by_expiry:
        return None, {}
    first = min(by_expiry)
    return first, by_expiry[first]


@settings(max_examples=150, deadline=None)
@given(
    offsets=st.sets(st.integers(-1, 10)),
    word=st.sampled_from(["nearest", "same_day"]),
    honest=st.booleans(),
)
def test_the_two_older_words_choose_and_ask_as_before(offsets: set[int], word: str, honest: bool) -> None:
    """`honest` False: the list holds contracts of other dates than those asked for."""
    dates = [TODAY + dt.timedelta(days=x) for x in sorted(offsets)]

    class Any_(Listing):
        def __call__(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]:
            got = super().__call__(root, expiry, last)
            return got if honest or last is None else {occ(root, x): 5000.0 for x in dates}

    now, then = Any_({"SPY": dates}), Any_({"SPY": dates})
    with tempfile.TemporaryDirectory() as tmp:
        g = desk(Path(tmp), now, word=word)
        got = g.r.expiry_for("SPY")
    assert got == _first_listed(then, "SPY", TODAY, 7, word)
    assert now.asked == then.asked


# ---- the purchase ----------------------------------------------------------------------------------------------------
def test_todays_contract_is_bought_and_the_day_brings_no_page_of_its_own(tmp_path: Path) -> None:
    """The whole scripted day: the contract that expires today is bought at the signal and sold at 14:45."""
    x = w.World(tmp_path)
    r = x.make(scripted_names=False)
    marks = [Mark("PDL", 576.0), Mark("PDH", w.L), Mark("PWH", w.NEXT)]
    r.prepare = lambda: r.names.update(  # type: ignore[method-assign]
        SPY=Name("SPY", marks, {w.CONTRACT: 5000.0}, TODAY)
    )
    x.m.now = w.at("09:25")
    assert r.arm()
    w.run_until(r, x.m, x.b, w.at("10:27"))
    (p,) = r.today()
    assert p.state == "open" and p.symbol == w.CONTRACT and set(x.m.chain_calls) == {TODAY}
    x.m.bid_fn = lambda t: 1.45
    w.run_until(r, x.m, x.b, w.at("14:46"), step_s=60)
    assert p.state == "closed" and p.exit_reason == "flatten"
    assert TITLE not in [title for _, title in x.pager.fired]


def test_a_name_without_a_date_trades_todays_contracts(tmp_path: Path) -> None:
    x = w.World(tmp_path)
    r, p = w.entered(x)
    assert r.names["SPY"].expiry is None and p.symbol == w.CONTRACT and set(x.m.chain_calls) == {TODAY}


def test_an_entry_in_todays_contract_goes_out_and_goes_again_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = Rig(tmp_path, "10:58")
    assert try_to_buy(g, monkeypatch, TODAY) == [None]
    assert [x["occ"] for x in g.gw.sent] == [sc.OCC]
    g2 = Rig(tmp_path, "10:58")
    g2.gw = g2.r.gateway = g2.r.book.g = g.gw
    g2.clock.advance(5)
    g2.sync()
    g2.r.plans = g2.r.store.load_all()
    g2.r.book.sync_entry(g2.r.plans[0])
    assert [x["occ"] for x in g.gw.sent] == [sc.OCC] * 2


# ---- the pages -------------------------------------------------------------------------------------------------------
def test_a_day_without_a_name_brings_no_page(tmp_path: Path) -> None:
    g = desk(tmp_path, Listing({}))
    assert not g.r.arm()
    assert g.r.off["names"] == "no name to trade"
    for hhmm in ("09:59", "10:00", "12:00", "14:31"):
        poll_at(g, hhmm)
    assert g.pages.texts == []


def test_a_day_on_which_every_contract_was_too_dear_brings_no_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = Rig(tmp_path, "10:58")
    refusing(g, [("SIZE_ZERO",), ("CONCENTRATION",)])
    assert try_to_buy(g, monkeypatch, TODAY, 2) == ["SIZE_ZERO", "CONCENTRATION"]
    for hhmm in ("14:30", "14:31", "15:00"):
        poll_at(g, hhmm)
    assert g.pages.texts == []


# ---- the shipped word --------------------------------------------------------------------------------------------------
def test_the_shipped_word_is_nearest() -> None:
    shipped = yaml.safe_load((sc.ROOT / "config" / "options_clone.yaml").read_text())
    assert shipped["names"]["expiry"] == "nearest" and shipped["names"]["nearest_within_days"] == 7
