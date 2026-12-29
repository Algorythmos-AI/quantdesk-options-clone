"""A runner wired to test doubles, and helpers to put it in a state."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import yaml

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import Limits
from quantdesk_options_clone.plan import OptionPlan
from quantdesk_options_clone.runner import Name, Runner
from tests import doubles as d
from tests import scenario as sc


class Clock:
    def __init__(self, t: dt.datetime) -> None:
        self.t = self.start = t
        self.stepped = 0.0

    def __call__(self) -> dt.datetime:
        return self.t

    def steady(self) -> float:
        """The seconds that passed: what a monotonic clock says, whatever `step` did to the time of day."""
        return (self.t - self.start).total_seconds() - self.stepped

    def step(self, seconds: float) -> None:
        """The time of day is set; no time passes."""
        self.t += dt.timedelta(seconds=seconds)
        self.stepped += seconds

    def advance(self, seconds: float) -> None:
        self.t += dt.timedelta(seconds=seconds)


class Rig:
    def __init__(
        self, tmp: Path, hhmm: str = "11:00", day: dt.date = d.DAY, half: bool = False, expiry: str | None = None
    ) -> None:
        cfg = sc.cfg()
        if expiry is not None:  # `names.expiry`; None: the shipped word
            cfg["names"]["expiry"] = expiry
        self.clock = Clock(sc.at(hhmm, 2, day))
        self.gw = d.FakeGateway(now=self.clock.t)
        self.data = d.FakeData(cal=d.calendar(day, day if half else None), broker_time=self.clock.t)
        self.api = d.FakeApi()
        self.pages = d.Pages()
        self.journal = Journal(tmp / "journal" / "options_clone.jsonl", now=self.clock)
        if not self.journal.exists():
            self.journal.init()
        # The paper desk's loss stops, so a scenario's trade ends by the rule it is about; the shipped ones are the owner's
        # and smaller (tests/test_live_review.py, "the shipped loss stops").
        shipped = Limits.from_risk(yaml.safe_load((sc.ROOT / "config" / "risk.yaml").read_text()))
        lim = dataclasses.replace(shipped, day_loss_latch=750.0, week_loss_latch=2250.0, drawdown_latch=3750.0)
        self.r = Runner(
            day,
            cfg,
            lim,
            self.data,
            self.api,
            self.gw,
            self.data.cal,
            self.clock,
            lambda s: None,
            self.pages,
            self.journal,
            tmp / "state",
            pm_final=True,
            steady=self.clock.steady,
        )
        self.r.names["SPY"] = Name("SPY", [], {}, day)
        self.day = day

    def sync(self) -> None:
        self.gw.now = self.clock.t
        self.data.broker_time = self.clock.t

    def minute_rows(self, to_hhmm: str, price: float = 100.0) -> None:
        rows: list[dict[str, Any]] = []
        t = sc.at("09:30", day=self.day)
        end = sc.at(to_hhmm, day=self.day)
        while t < end:
            rows.append(
                {
                    "t": t.astimezone(dt.UTC).isoformat(),
                    "o": price,
                    "h": price + 0.1,
                    "l": price - 0.1,
                    "c": price,
                    "v": 1000,
                }
            )
            t += dt.timedelta(minutes=1)
        self.data.minutes_rows = {"SPY": rows}

    def open_plan(
        self, symbol: str = sc.OCC, fill: float = 1.5, filled_secs_ago: float = 120.0, n: int = 1
    ) -> OptionPlan:
        now = self.clock.t
        p = OptionPlan(
            f"{self.day.isoformat()}-O-{n}",
            self.day.isoformat(),
            "SPY",
            symbol,
            "call",
            "retest",
            "PDH",
            99.5,
            95.0,
            None,
            1.53,
            1.5,
            1.0,
            "10:30",
            state="open",
            seq=1,
            own_qty=1,
            fill=fill,
            filled_at=(now - dt.timedelta(seconds=filled_secs_ago)).isoformat(),
            best_bid=fill,
            worst_bid=fill,
        )
        p.entry_id = f"qd-options_clone-{self.day:%Y%m%d}-" + f"{n:016x}"
        self.r.plans.append(p)
        self.gw.statuses[p.entry_id] = it.IntentStatus(
            p.entry_id, "filled", 1, fill, p.filled_at, "", it.ProtectionView("resting")
        )
        self.gw.positions = [
            it.HeldPosition(symbol, 1, "option", None, True, True, p.entry_id)
        ]  # no mark: execution has none
        return p

    def quote(self, bid: float, age_s: float = 1.0, symbol: str = sc.OCC) -> None:
        self.data.quote_snaps[symbol] = d.snapshot(bid, bid + 0.04, self.clock.t - dt.timedelta(seconds=age_s))
