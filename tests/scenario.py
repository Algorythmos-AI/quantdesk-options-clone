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


REF = "live-main"  # the label the tests' intents carry; on the host it comes from the owner's account.yaml


def raw() -> dict[str, Any]:
    """The shipped configuration as it is in the image: no account_ref."""
    c: dict[str, Any] = yaml.safe_load((ROOT / "config" / "options_clone.yaml").read_text())
    return c


def cfg() -> dict[str, Any]:
    """The configuration the session runs with: the shipped file and the owner's account_ref."""
    c = raw()
    c["gateway"]["account_ref"] = REF
    return c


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
