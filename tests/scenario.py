"""A bar on which every strategy gate passes, to test the gates this repository adds one at a time."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

import yaml

from quantdesk_options_clone import chain, decide, regime, session, setups
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.regime import NEW_YORK
from tests.doubles import DAY, snapshot

__all__ = ["DAY"]

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OCC = "SPY261202C00100000"


def cfg() -> dict[str, Any]:
    c: dict[str, Any] = yaml.safe_load((ROOT / "config" / "options_clone.yaml").read_text())
    return c


# TEST-ONLY numbers for the owner's dollar fields of config/risk.yaml section O, used only where the shipped file still
# says TODO_OWNER. They are the paper desk's old figures, so the scenarios keep their meaning; they are not a suggestion
# for the live limits, which only the owner sets.
TEST_DOLLARS: dict[str, float] = {
    "max_premium": 1500,
    "max_limit_price": 15.00,
    "day_loss_latch": 750,
    "week_loss_latch": 2250,
    "drawdown_latch": 3750,
}


def risk() -> dict[str, Any]:
    """config/risk.yaml as shipped, with each owner dollar field that is not yet set filled from TEST_DOLLARS."""
    r: dict[str, Any] = yaml.safe_load((ROOT / "config" / "risk.yaml").read_text())
    for k, v in TEST_DOLLARS.items():
        if not isinstance(r["O"].get(k), int | float) or isinstance(r["O"].get(k), bool):
            r["O"][k] = v
    return r


def at(hhmm: str, sec: int = 0, day: dt.date = DAY) -> dt.datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return dt.datetime.combine(day, dt.time(h, m, sec), NEW_YORK)


def bar(end: str, c: float = 100.0, rng: float = 0.5, day: dt.date = DAY) -> regime.Bar:
    e = at(end, day=day)
    return regime.Bar(e - dt.timedelta(minutes=2), e, c, c + rng / 2, c - rng / 2, c, 1000.0, 100000.0)


def tape(word: str = "trend-up") -> regime.Tape:
    return regime.Tape(100.0, 99.0, 99.8, 99.5, 1.0, 101.0, 98.0, 0.5, word)


def signal(bar_end: str = "10:30") -> setups.Signal:
    return setups.Signal("retest", "call", setups.Mark("PDH", 99.5, False), 100.0, 99.2, bar_end)


def inputs(
    now: dt.datetime | None = None,
    *,
    quote_age_s: float = 1.0,
    halt: HaltState | None = None,
    expiry_day: bool = False,
    macro: list[dict[str, Any]] | None = None,
    half_day: bool = False,
    blocks: Mapping[str, str] | None = None,
    bars: list[regime.Bar] | None = None,
    acted: frozenset[tuple[str, str, str, str]] = frozenset(),
    ask: float = 1.50,
) -> decide.BarInputs:
    c = cfg()
    now = now or at("10:30", 5)
    ck = session.clock(DAY.isoformat(), c["day"], half_day)
    snap = {OCC: snapshot(ask - 0.04, ask, now - dt.timedelta(seconds=quote_age_s))}
    snap[OCC]["impliedVolatility"] = 0.5
    quotes = chain.with_model(chain.parse_snapshots(snap), 100.0, now)
    marks = [setups.Mark("PDH", 99.5), setups.Mark("PWH", 102.0, True)]
    return decide.BarInputs(
        now,
        "SPY",
        bars or [bar("10:30")],
        tape(),
        tape(),
        marks,
        DAY,
        expiry_day,
        quotes,
        {OCC: 5000.0},
        frozenset(),
        acted,
        dict(blocks or {}),
        {},
        HaltState(False) if halt is None else halt,
        macro or [],
        [],
        ck,
        c,
        False,
    )
