"""An entry whose post was lost is posted again only while it would still be allowed: inside its time to live, and by the
checks of a new entry. After that it is only read. While its outcome is not known no new entry goes out, and a fill that
shows up later is taken into the plan and closed like any other. Tests named `guard_` pass without the change."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ids

from quantdesk_options_clone import intents as it
from tests import scenario as sc
from tests.rig import Rig
from tests.test_runner_more import entering


class Service:
    """The order service as its client sees it: ids of today only, no record of an id it never got, an entry that fills."""

    def __init__(self, g: Rig, up: bool = False) -> None:
        self.g, self.up = g, up
        self.got: dict[str, dict[str, Any]] = {}
        self.record: it.IntentStatus | None = None  # what it says of the entry, whether it got one or not
        self.reads = 0
        self.wire(g)

    def wire(self, g: Rig) -> None:
        self.g = g
        self.account = g.gw.account
        g.gw.submit = self.submit  # type: ignore[method-assign]
        g.gw.status = self.status  # type: ignore[method-assign]
        g.gw.account = self._account  # type: ignore[method-assign]

    def _account(self) -> it.AccountView:
        if not self.up:
            raise it.GatewayError("down")
        return self.account()

    def submit(self, intent: Any) -> it.Ack:
        doc = intent
        ids.verify_intent_id(doc, session_date=self.g.clock.t.date())  # as `HttpGateway.submit` does first
        if not self.up:
            raise it.GatewayUnknown("send outcome unknown (ConnectError)")
        self.got.setdefault(str(doc["intent_id"]), dict(doc))
        if doc["kind"] == "entry":
            self.hold(doc)
        return it.Ack("accepted", str(doc["intent_id"]))

    def hold(self, doc: Any) -> None:
        self.g.gw.positions = [it.HeldPosition(doc["occ"], 1, "option", None, True, True, str(doc["intent_id"]))]

    def status(self, intent_id: str) -> it.IntentStatus:
        iid = intent_id
        self.reads += 1
        if not self.up:
            raise it.GatewayError("down")
        if self.record is not None and self.record.intent_id == iid:
            return self.record
        if iid not in self.got:
            return it.IntentStatus(iid, "unknown")
        return it.IntentStatus(iid, "filled", 1, 1.5, protection=it.ProtectionView("resting"))

    def kinds(self) -> list[str]:
        return [str(d["kind"]) for d in self.got.values()]


def step(g: Rig, secs: float = 10.0, polls: int = 1, bid: float = 1.6) -> None:
    for _ in range(polls):
        g.clock.advance(secs)
        g.sync()
        g.minute_rows(g.clock.t.strftime("%H:%M"))
        g.quote(bid)
        g.r.step()


def lost(tmp: Path) -> tuple[Rig, Service]:
    g = Rig(tmp, "10:58")
    s = Service(g)
    entering(g)
    assert g.r.plans[0].state == "entering" and not s.got
    return g, s


def _pages(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "entry-unknown" in k]


@pytest.mark.parametrize("minutes", [2, 5, 40, 150])
def test_no_entry_is_posted_after_its_time_to_live(tmp_path: Path, minutes: int) -> None:
    g, s = lost(tmp_path)
    step(g, polls=minutes * 6)
    s.up = True
    step(g, polls=6)
    assert s.kinds() == [] and g.r.plans[0].state == "entering"
    assert g.r.context().unknown_outstanding  # and no new entry while its outcome is not known


@pytest.mark.parametrize("off", ["file", "latch", "losses", "pause", "cooldown", "name", "not-armed", "last-entry"])
def test_no_entry_is_posted_again_when_a_new_one_would_be_refused(
    tmp_path: Path, off: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    g, s = lost(tmp_path)
    if off == "file":
        g.r.entries_off_path.parent.mkdir(parents=True, exist_ok=True)
        g.r.entries_off_path.touch()
    elif off == "latch":
        g.r.latches.reach("day", g.day.isoformat(), "x", g.clock.t)
    elif off in ("losses", "pause"):
        key = "done_after_losses" if off == "losses" else "loss_pause_after"
        monkeypatch.setattr(g.r, "losing_streak", lambda: (int(g.r.cfg["day"][key]), g.clock.t))
    elif off == "cooldown":
        g.r.names["SPY"].cooldown_until = g.clock.t + dt.timedelta(minutes=10)
    elif off == "name":
        g.r.names.clear()
    elif off == "not-armed":
        g.gw.armed = False
    else:
        monkeypatch.setattr(g.r, "last_entry_for_names", lambda: g.clock.t - dt.timedelta(seconds=1))
    s.up = True
    step(g, secs=5, polls=3)
    assert s.kinds() == [] and g.r.plans[0].state == "entering"


def test_guard_inside_its_time_to_live_the_same_entry_is_posted_again(tmp_path: Path) -> None:
    """The re-post is what learns a lost outcome, while the entry is still allowed: its own plan does not stand in its way."""
    g, s = lost(tmp_path)
    s.up = True
    step(g, secs=5, polls=3)
    assert list(s.got) == [g.r.plans[0].entry_id] and g.r.plans[0].state == "open"


def test_its_unknown_outcome_is_paged_once_and_no_cancel_is_sent(tmp_path: Path) -> None:
    """The order service keeps its answer to a cancel under the cancel's one id: "no such intent", said too early, would also
    be its answer when the entry has arrived after all and is to be withdrawn."""
    g, s = lost(tmp_path)
    s.up = True
    g.r.names.clear()  # a new entry would be refused
    step(g, polls=60)
    assert s.kinds() == [] and len(_pages(g)) == 1
    title, msg = next((x[1], x[2]) for x in g.pages.texts if "entry-unknown" in x[0])
    assert "SPY" not in title + msg


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("late", [5, 120])
def test_a_fill_that_shows_up_later_is_the_plans_own_and_gets_its_exit(
    tmp_path: Path, late: int, restart: bool
) -> None:
    """The first post did arrive; the service could not say so before."""
    g, s = lost(tmp_path)
    s.up = True
    g.r.names.clear()
    step(g, polls=late * 6)
    if restart:
        g2 = Rig(tmp_path, g.clock.t.strftime("%H:%M"))
        s.wire(g2)
        g = g2
        g.r.arm()
    (p,) = g.r.plans
    assert p.state == "entering"
    s.record = it.IntentStatus(p.entry_id, "filled", 1, 1.5, protection=it.ProtectionView("resting"))
    s.hold(p.sent_docs[p.entry_id])
    step(g, polls=2)
    assert p.state in ("open", "exiting") and p.fill == 1.5 and s.kinds().count("entry") == 0
    g.clock.t = sc.at("15:12")
    step(g, polls=2)
    assert "flatten" in s.kinds() and not [k for k in g.pages.keys() if "flatten-required" in k]


@pytest.mark.parametrize("hhmm", ["11:30", "13:00"])
def test_after_a_restart_past_its_time_it_is_only_read(tmp_path: Path, hhmm: str) -> None:
    _, s = lost(tmp_path)
    s.up = True
    g = Rig(tmp_path, hhmm)
    s.wire(g)
    g.r.arm()
    step(g, polls=6)
    assert s.kinds() == [] and g.r.plans[0].state == "entering" and s.reads > 0
    assert g.r.context().unknown_outstanding and len(_pages(g)) == 1


def test_an_entry_the_service_is_still_resolving_is_read_until_it_says_how_it_ended(tmp_path: Path) -> None:
    g, s = lost(tmp_path)
    s.up = True
    (p,) = g.r.plans
    s.record = it.IntentStatus(p.entry_id, "unknown", codes=("OUTCOME_UNKNOWN",), answer="unknown")
    g.clock.t = sc.at("11:05")
    step(g, polls=30)
    assert s.kinds() == [] and p.state == "entering"
    s.record = it.IntentStatus(p.entry_id, "rejected", code="NOT_PLACED", codes=("NOT_PLACED",))
    step(g)
    assert p.state == "rejected" and not g.r.context().unknown_outstanding


def test_guard_one_that_is_found_working_past_its_time_is_withdrawn(tmp_path: Path) -> None:
    g, s = lost(tmp_path)
    s.up = True
    (p,) = g.r.plans
    s.record = it.IntentStatus(p.entry_id, "working")
    g.clock.t = sc.at("11:05")
    step(g)
    assert s.kinds() == ["cancel"] and p.state == "entering"
