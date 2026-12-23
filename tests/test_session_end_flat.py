"""Every session that ends runs the flat check exactly once, before its `session_end` line.

The session job's own loop (`session_job.run`), not a loop written here: `Runner.done` is already true at the verify time
when no plan is active, so the loop ends there without the poll that runs the check. The job, the runner, the plan store
and the journal are the real ones; the gateway, market-data, the pager and the clock are doubles.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from quantdesk_core import ledger, sanitise
from quantdesk_core.alerts import PageLostError

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import journal, paths, session_job
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.plan import PlanStore
from quantdesk_options_clone.runner import Runner
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Clock, Rig

HALF_DAY = dt.date(2026, 11, 27)
FLAT_KEYS = ("not-flat", "not-flat-unplanned", "flat-unknown", "flat-not-reconciled")
HELD = it.HeldPosition("QQQ261202P00500000", 1, "option", 1.0, False)  # no plan holds it


class Pager(d.Pages):
    def __init__(self) -> None:
        super().__init__()
        self.lost_at_close = False
        self.closed = False

    def close(self) -> None:
        self.closed = True
        if self.lost_at_close:
            raise PageLostError


class Job:
    """`session_job.run` on doubles, from `hhmm` New York; its sleeps move the clock."""

    def __init__(
        self, tmp: Path, mp: pytest.MonkeyPatch, hhmm: str = "15:19", day: dt.date = d.DAY, half: bool = False
    ) -> None:
        self.tmp, self.day = tmp, day
        self.clock = Clock(sc.at(hhmm, day=day))
        self.gw = d.FakeGateway(now=self.clock.t)
        self.pages = Pager()
        self.runner: Runner | None = None
        data = d.FakeData(cal=d.calendar(day, day if half else None), broker_time=self.clock.t)
        self.journal = Journal(tmp / "journal" / "options_clone.jsonl", now=self.clock)
        self.journal.init()
        owner = tmp / "owner" / "account.yaml"
        owner.parent.mkdir()
        owner.write_text(f"account_ref: {sc.REF}\n")

        def sleep(seconds: float) -> None:
            self.clock.advance(seconds)
            self.gw.now = data.broker_time = self.clock.t
            self.tick()

        def runner(
            day_: Any, cfg: Any, lim: Any, data_: Any, api: Any, gw: Any, cal: Any, _n: Any, _s: Any, *rest: Any
        ) -> Runner:
            self.runner = Runner(day_, cfg, lim, data_, api, gw, cal, self.clock, lambda s: None, *rest)
            return self.runner

        clock = self.clock

        class Now(dt.datetime):
            """The job waits for 09:25, and stamps its journal, by the wall clock: here that is the test's clock."""

            @classmethod
            def now(cls, tz: dt.tzinfo | None = None) -> Any:
                return clock.t.astimezone(tz)

        for module in (session_job, journal):
            mp.setattr(module, "dt", SimpleNamespace(**{**vars(dt), "datetime": Now}))
        mp.setattr(session_job, "read_key", lambda: SecretStr("k"))
        mp.setattr(session_job, "make_api", lambda *_a: d.FakeApi())
        mp.setattr(session_job, "HttpGateway", lambda *_a: self.gw)
        mp.setattr(session_job, "HttpMarketData", lambda *_a: data)
        mp.setattr(paths, "session_pager", lambda *_a: self.pages)
        mp.setattr(session_job, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: 0.0))
        mp.setattr(session_job, "Runner", runner)

    def tick(self) -> None:
        """What the world does as time passes; a test replaces it."""

    def run(self) -> list[dict[str, Any]]:
        config = sc.ROOT / "config"
        code = session_job.run(config / "options_clone.yaml", config / "risk.yaml", self.tmp, config, day=self.day)
        assert code == 0 and self.pages.closed
        return [dict(x) for x in ledger.read(self.journal.path)]


def one_check(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The day's only flat check and its session end, in that order."""
    names = [r["event"] for r in rows]
    assert names.count("verify_flat") == 1 and names.count("session_end") == 1
    assert names.index("verify_flat") < names.index("session_end")
    return rows[names.index("verify_flat")], rows[names.index("session_end")]


def not_flat_pages(job: Job) -> list[str]:
    """The keys of the pages of the flat check, whatever its reason."""
    return [k for k in job.pages.keys() if k.partition(":")[2] in FLAT_KEYS]


def text(job: Job, key: str) -> str:
    return next(
        f"{t} {m}" for k, (_, t, m, _) in zip(job.pages.keys(), job.pages.texts, strict=True) if k.endswith(f":{key}")
    )


def test_a_half_day_is_checked_and_ends_at_12_20(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Christmas Eve closes at 13:00: the check at 12:20, never at 15:20 when the market has been closed for hours."""
    job = Job(tmp_path, monkeypatch, "12:19", dt.date(2026, 12, 24), half=True)
    verify, end = one_check(job.run())
    assert verify["ts"][:16] == end["ts"][:16] == "2026-12-24T17:20"
    assert verify["flat"] is True and end["flat_at_check"] is True and "calendar" not in job.pages.keys()


def test_no_plans_and_a_flat_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    check, end = one_check(job.run())
    assert check["flat"] is True and check["account_read"] is True and not_flat_pages(job) == []
    assert end["flat_at_check"] is True and end["open"] == []
    assert job.clock.t == sc.at("15:20")  # the session still ends at the verify time


def test_no_plans_and_a_position_no_plan_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    job.gw.positions = [HELD]
    check, end = one_check(job.run())
    assert check["flat"] is False and check["unplanned"] == 1
    assert end["open"] == [] and end["flat_at_check"] is False
    assert not_flat_pages(job) == ["options-clone:not-flat-unplanned"] and job.gw.sent == []


def test_plan_files_unreadable_and_a_position_never_read_as_flat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(tmp_path, monkeypatch)
    plans = tmp_path / "state" / "plans"
    plans.mkdir(parents=True)
    (plans / "plan_x.json").write_text("{")
    job.gw.positions = [HELD]
    check, end = one_check(job.run())
    assert job.runner is not None and job.runner.off["plans"] == "plans unreadable" and job.runner.plans == []
    assert check["flat"] is False and check["unplanned"] == 1
    assert end["open"] == [] and end["flat_at_check"] is False
    assert not_flat_pages(job) == ["options-clone:not-flat-unplanned"]


def test_an_account_that_cannot_be_read_is_not_flat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    job.gw.account_down = True
    check, end = one_check(job.run())
    assert check["flat"] is False and check["account_read"] is False and end["flat_at_check"] is False
    assert not_flat_pages(job) == ["options-clone:flat-unknown"]
    assert [p for _, t, _, p in job.pages.texts if "not known whether" in t] == [5]
    assert "could not be read" in text(job, "flat-unknown")
    assert job.clock.t == sc.at("15:20")  # an unread account does not keep the session open


def test_the_flat_pages_reach_the_phone_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Core strips what looks like a symbol, an amount or an account from a page: these texts must lose nothing."""
    seen = []
    for name, held, down, clean in (("a", [HELD], False, True), ("b", [], True, True), ("c", [], False, False)):
        (tmp_path / name).mkdir()
        job = Job(tmp_path / name, monkeypatch)
        job.gw.positions, job.gw.account_down = held, down
        if not clean:
            monkeypatch.setattr(job.gw, "reconcile", lambda: it.Reconcile(False, ()))
        job.run()
        seen += [(t, m) for k, t, m, _ in job.pages.texts if "flat" in k]
    assert len(seen) == 3
    assert [x for pair in seen for x in pair if not sanitise.is_page_safe(x)] == []


def test_an_account_that_does_not_reconcile_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is held, and the gateway's own check is not clean: neither "positions" nor "could not be read" is true."""
    job = Job(tmp_path, monkeypatch)
    monkeypatch.setattr(job.gw, "reconcile", lambda: it.Reconcile(False, ()))
    check, end = one_check(job.run())
    assert check["flat"] is False and check["account_read"] is True and check["unplanned"] == 0
    assert end["flat_at_check"] is False and not_flat_pages(job) == ["options-clone:flat-not-reconciled"]
    assert "sees no open position" in text(job, "flat-not-reconciled")


@pytest.mark.parametrize(
    ("codes", "strangers", "page"),
    [
        (["UNKNOWN_POSITION"], 1, "not-flat-unplanned"),
        (["SHORT_POSITION", "UNKNOWN_ORDER"], 1, "not-flat-unplanned"),
        (["UNKNOWN_ORDER"], 0, "flat-not-reconciled"),
        (["POSITION_SHORTFALL"], 0, "flat-not-reconciled"),
        (["UNKNOWN_POSITION_UNCONFIRMED"], 0, "flat-not-reconciled"),
    ],
)
@pytest.mark.parametrize("own", [False, True])
def test_the_page_follows_the_gateway_s_real_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codes: list[str], strangers: int, page: str, own: bool
) -> None:
    """Execution lists only our own positions and tells of any other by a code: a code is not a position."""
    g = Rig(tmp_path, "15:20")
    if own:
        g.open_plan()
    mine = [{"symbol": "SPY", "occ": p.symbol, "qty": 1, "asset_class": "option"} for p in g.r.plans]
    body = {
        "as_of": g.clock.t.isoformat(),
        "armed": True,
        "ledger_ok": True,
        "positions": mine,
        "reconcile": {"clean": False, "codes": codes, "as_of": g.clock.t.isoformat()},
    }
    monkeypatch.setattr(g.gw, "account", lambda: it.parse_state(body))
    monkeypatch.setattr(g.gw, "reconcile", lambda: it.Reconcile(False, tuple(codes)))
    g.r.verify(g.clock.t)
    row = [dict(x) for x in ledger.read(g.journal.path) if x["event"] == "verify_flat"][-1]
    assert row["flat"] is False and row["unplanned"] == strangers and g.r.flat is False
    want = ([] if not own else ["not-flat"]) + ([page] if strangers or not own else [])
    assert [(k.partition(":")[2], p) for k, (_, _, _, p) in zip(g.pages.keys(), g.pages.texts, strict=True)] == [
        (k, 5) for k in want
    ], "each cause by its name, and each wakes the owner"


def test_a_second_position_beside_its_own_trade_is_told_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its own trade closes a minute later and `open` ends empty: only this page and this row tell of the other one."""
    job = Job(tmp_path, monkeypatch)
    with_open_plan(job, tmp_path)
    job.gw.positions = [*job.gw.positions, HELD]
    check, _ = one_check(job.run())
    assert len(check["own_open"]) == 1 and check["unplanned"] == 1
    assert not_flat_pages(job) == ["options-clone:not-flat", "options-clone:not-flat-unplanned"]
    assert HELD.symbol not in "".join(m for _, _, m, _ in job.pages.texts), "no symbol in a page"


@pytest.mark.parametrize("held", [False, True])
def test_a_half_day_is_checked_at_its_own_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    job = Job(tmp_path, monkeypatch, "12:19", HALF_DAY)
    job.gw.positions = [HELD] if held else []
    check, end = one_check(job.run())
    assert check["flat"] is not held and end["flat_at_check"] is not held
    assert job.clock.t == sc.at("12:20", day=HALF_DAY)


def with_open_plan(job: Job, tmp: Path) -> str:
    """An open trade on disk and in the account, on its expiry day. Returns its trade id."""
    rig = Rig(tmp / "rig", "15:18")
    p = rig.open_plan()
    PlanStore(tmp / "state" / "plans").save(p)
    job.gw.statuses, job.gw.positions = rig.gw.statuses, rig.gw.positions
    return p.trade_id


def test_an_active_plan_at_the_verify_time_is_checked_by_the_poll_and_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged: the poll at the verify time runs the check, the exits go on, and the end does not check again."""
    job = Job(tmp_path, monkeypatch)
    with_open_plan(job, tmp_path)

    def tick() -> None:  # the flatten fills a little after the verify time
        if job.clock.t >= sc.at("15:21"):
            last = str(job.gw.sent[-1]["intent_id"])
            job.gw.statuses[last] = it.IntentStatus(last, "filled", 1, 1.4, job.clock.t.isoformat())
            job.gw.positions = []

    monkeypatch.setattr(job, "tick", tick)
    rows = job.run()
    check, end = one_check(rows)
    assert check["flat"] is False and len(check["own_open"]) == 1
    assert [r["event"] for r in rows].count("trade_closed") == 1 and end["open"] == []
    assert sc.at("15:21") <= job.clock.t < sc.at("15:22")
    assert {s["kind"] for s in job.gw.sent} == {"flatten"} and len({s["intent_id"] for s in job.gw.sent}) == 1
    assert not_flat_pages(job) == ["options-clone:not-flat"]
    assert "1 open at 15:20; retrying." in [m for _, _, m, _ in job.pages.texts]


def test_the_check_after_the_loop_sends_no_intent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway is unreadable from before the verify time to the end, with a trade open on its expiry day: no poll
    reached the check. It runs after the close, where it reads and pages and must not send the expiry-day flatten."""
    job = Job(tmp_path, monkeypatch)
    trade = with_open_plan(job, tmp_path)
    job.gw.account_down = True

    def tick() -> None:  # readable again only once the loop is over
        job.gw.account_down = job.clock.t < sc.at("16:05")

    monkeypatch.setattr(job, "tick", tick)
    check, end = one_check(job.run())
    assert check["flat"] is False and check["account_read"] is True and end["open"] == [trade]
    assert job.gw.sent == []
    assert not_flat_pages(job) == ["options-clone:not-flat"]
    assert "session has ended" in next(m for k, _, m, _ in job.pages.texts if "not-flat" in k)


def test_a_check_that_raises_still_ends_the_session_and_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)

    def broken() -> it.Reconcile:
        raise ValueError("a fault no one expected")

    monkeypatch.setattr(job.gw, "reconcile", broken)
    rows = job.run()
    names = [r["event"] for r in rows]
    assert "verify_flat" not in names and names.index("verify_flat_error") < names.index("session_end")
    assert rows[names.index("session_end")]["flat_at_check"] is None
    assert "options-clone:verify-flat-error" in job.pages.keys()
    assert [p for _, t, _, p in job.pages.texts if "flat check failed" in t] == [5]


def test_a_not_flat_page_lost_at_the_close_is_journaled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Job(tmp_path, monkeypatch)
    job.gw.positions = [HELD]
    job.pages.lost_at_close = True
    rows = job.run()
    one_check(rows)
    assert rows[-1]["event"] == "page_lost"
