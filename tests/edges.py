"""Helpers for the rule-edge tests: the rig on the shipped rules, a contract that passes every filter, and plans that
have already closed. Synthetic data only; nothing here is a recorded session."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

import pytest
import yaml

from quantdesk_options_clone import chain, decide, regime, setups
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.limits import Limits
from quantdesk_options_clone.plan import OptionPlan
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig

# A contract that does not expire on the rig's day, so the expiry-day cut-offs stay out of a test that is not about them.
LATER = d.DAY + dt.timedelta(days=2)
OCC_LATER = f"SPY{LATER:%y%m%d}C00100000"
MARKS = (setups.Mark("PDH", 99.5), setups.Mark("PWH", 102.0, True))


def shipped_limits() -> Limits:
    """The limits of the shipped config/risk.yaml, loss figures included (the rig's own are the paper desk's)."""
    return Limits.from_risk(yaml.safe_load((sc.ROOT / "config" / "risk.yaml").read_text()))


def on_shipped_limits(g: Rig) -> Limits:
    lim = shipped_limits()
    g.r.lim = lim
    g.r.book.lim = lim
    return lim


def at(hhmm: str, sec: int = 0, day: dt.date = d.DAY) -> dt.datetime:
    return sc.at(hhmm, sec, day)


def hms(text: str, day: dt.date = d.DAY) -> dt.datetime:
    """`HH:MM:SS` New York on the rig's day."""
    h, m, s = (int(x) for x in text.split(":"))
    return dt.datetime.combine(day, dt.time(h, m, s), sc.at("10:00").tzinfo)


def snap(
    now: dt.datetime,
    *,
    bid: float = 1.46,
    ask: float = 1.50,
    delta: float = 0.5,
    volume: float = 9000,
    age_s: float = 1.0,
) -> dict[str, Any]:
    """One option snapshot as market-data sends it, with a volatility high enough that the day can still reach the next
    level at any time of the session (the reach gate is not what these tests are about)."""
    s = d.snapshot(bid, ask, now - dt.timedelta(seconds=age_s), delta=delta, vol=volume)
    s["impliedVolatility"] = 1.5
    return s


def quotes(now: dt.datetime, occ: str = sc.OCC, spot: float = 100.0, **kw: Any) -> list[chain.Quote]:
    return chain.with_model(chain.parse_snapshots({occ: snap(now, **kw)}), spot, now)


def pick(
    now: dt.datetime,
    *,
    root: str = "SPY",
    late: bool = False,
    contract: dict[str, Any] | None = None,
    **kw: Any,
) -> chain.Choice:
    """`chain.pick` on the shipped contract rules for one call of `root` at strike 100, quoted as `kw` says."""
    cfg = sc.cfg()
    occ = f"{root}{d.DAY:%y%m%d}C00100000"
    cc = {**cfg["contract"], **(contract or {}), "quote_max_age_s": cfg["feeds"]["quote_max_age_s"]}
    return chain.pick(quotes(now, occ, **kw), root, "call", d.DAY, 100.0, now, cc, {occ: 5000.0}, set(), late)


def signal(bar_end: str, invalidation: float = 99.2) -> setups.Signal:
    return setups.Signal("retest", "call", MARKS[0], 100.0, invalidation, bar_end)


def bar_end(now: dt.datetime, minutes: int = 2) -> str:
    """The end (HH:MM) of the last 2-minute bar finished by `now`."""
    m = (now.hour * 60 + now.minute) // minutes * minutes
    return f"{m // 60:02d}:{m % 60:02d}"


def decided(
    monkeypatch: pytest.MonkeyPatch,
    x: decide.BarInputs,
    sig: setups.Signal | None = None,
) -> decide.BarDecision:
    """`decide.decide_bar` on `x` with one retest signal on its last bar (the setup itself is tested on its own)."""
    s = sig or signal(x.two[-1].end.strftime("%H:%M"))
    monkeypatch.setattr(decide, "find_signals", lambda *a, **k: ([], [s]))
    return decide.decide_bar(x)


def reason(dec: decide.BarDecision) -> str | None:
    """The refusal code of the bar's one signal; None when it was entered."""
    (one,) = dec.rec["signals"]
    r = one.get("reason")
    return None if r is None else str(r)


def ready(g: Rig, *, expiry: dt.date = LATER, **kw: Any) -> str:
    """Make the rig's one name tradeable now: marks, a halt state, and one contract of `expiry` that passes every
    filter unless `kw` says otherwise. Returns the contract."""
    occ = f"SPY{expiry:%y%m%d}C00100000"
    nm = g.r.names["SPY"]
    nm.marks, nm.oi, nm.expiry = list(MARKS), {occ: 5000.0}, expiry
    g.r.halts["SPY"] = HaltState(False)
    g.data.snapshots = {occ: snap(g.clock.t, **kw)}
    return occ


def tape_now(g: Rig) -> tuple[dict[str, list[regime.Bar]], dict[str, regime.Tape], set[str], dict[str, bool]]:
    """What `Runner.read_tape` hands on for a quiet up-trending name whose last bar has just finished."""
    end = bar_end(g.clock.t)
    return {"SPY": [sc.bar(end, day=g.day)]}, {"SPY": sc.tape()}, set(), {"SPY": True}


def look(g: Rig, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any] | None:
    """One look for entries by the runner now, with a signal on the bar that just finished. Returns the bar's decision
    line (None when the runner judged no bar)."""
    monkeypatch.setattr(decide, "find_signals", lambda two, *a, **k: ([], [signal(two[-1].end.strftime("%H:%M"))]))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(g.r, "decision", seen.append)
    g.sync()
    bars, tapes, stalled, bars_ok = tape_now(g)
    g.r.look_for_entries(g.clock.t, bars, tapes, stalled, bars_ok)
    return seen[-1] if seen else None


def poll(g: Rig, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any] | None:
    """One whole poll of the runner now (`Runner.step`), the tape as `tape_now` gives it and a signal on its last bar.
    Returns the decision line of the bar it judged, None when it looked for no entry."""
    monkeypatch.setattr(decide, "find_signals", lambda two, *a, **k: ([], [signal(two[-1].end.strftime("%H:%M"))]))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(g.r, "decision", seen.append)
    monkeypatch.setattr(g.r, "read_tape", lambda now: tape_now(g))
    g.sync()
    g.r.step()
    return seen[-1] if seen else None


def entries_sent(g: Rig) -> list[dict[str, Any]]:
    return [x for x in g.gw.sent if x["kind"] == "entry"]


def line_reason(rec: dict[str, Any] | None) -> str | None:
    """The refusal code on a decision line's one signal; None when it was entered."""
    assert rec is not None and len(rec["signals"]) == 1, rec
    r = rec["signals"][0].get("reason")
    return None if r is None else str(r)


def closed(
    g: Rig,
    n: int,
    root: str,
    exit_at: dt.datetime,
    *,
    fill: float = 2.00,
    exit_fill: float = 1.90,
    seq: int = 2,
    date: dt.date | None = None,
) -> OptionPlan:
    """A trade the rig's engine has already closed: bought at `fill`, sold at `exit_fill` at `exit_at`."""
    day = (date or g.day).isoformat()
    p = OptionPlan(
        f"{day}-O-{n}",
        day,
        root,
        f"{root}{LATER:%y%m%d}C00100000",
        "call",
        "retest",
        "PDH",
        99.5,
        95.0,
        None,
        fill,
        fill,
        1.0,
        "10:02",
        state="closed",
        seq=seq,
        fill=fill,
        filled_at=(exit_at - dt.timedelta(minutes=3)).isoformat(),
        exit_fill=exit_fill,
        exit_at=exit_at.isoformat(),
        exit_reason="premium",
        recorded=True,
    )
    g.r.plans.append(p)
    return p


def closed_with_pnl(g: Rig, n: int, root: str, exit_at: dt.datetime, pnl: float, **kw: Any) -> OptionPlan:
    """A closed trade whose result after fees is exactly `pnl` (the plan rounds its result to the cent)."""
    fill = 50.0 + abs(pnl) / 100
    p = closed(g, n, root, exit_at, fill=fill, exit_fill=fill + (pnl + 2 * g.r.fee) / 100, **kw)
    assert p.pnl(g.r.fee) == pnl
    return p


def losses(g: Rig, results: Sequence[bool], last_exit: dt.datetime) -> None:
    """Closed trades in order, a minute apart, the last one closed at `last_exit`: True a loss, False a win. Each is in
    its own name, so the per-name attempt cap and the name cooldown stay out of it."""
    roots = ("QQQ", "IWM", "DIA", "AAPL", "MSFT", "NVDA")
    for i, lost in enumerate(results):
        when = last_exit - dt.timedelta(minutes=len(results) - 1 - i)
        closed(g, i + 1, roots[i], when, exit_fill=1.90 if lost else 2.10)


def unfilled(g: Rig, n: int, root: str, state: str = "cancelled", seq: int = 1) -> OptionPlan:
    """An entry of today that was sent and ended without a fill."""
    day = g.day.isoformat()
    p = OptionPlan(
        f"{day}-O-{n}",
        day,
        root,
        f"{root}{LATER:%y%m%d}C00100000",
        "call",
        "retest",
        "PDH",
        99.5,
        95.0,
        None,
        2.0,
        2.0,
        1.0,
        "10:02",
        state=state,
        seq=seq,
    )
    g.r.plans.append(p)
    return p


def inputs(now: dt.datetime, **kw: Any) -> decide.BarInputs:
    """`scenario.inputs` at `now` on the bar that just finished, with the contract quoted as `snap` quotes it (so the
    reach gate passes at any time of day)."""
    import dataclasses

    x = sc.inputs(now, bars=[sc.bar(bar_end(now))], **kw)
    return dataclasses.replace(x, quotes=quotes(now))
