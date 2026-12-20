"""Core 0.3.1 in the engine: the api relay's 503 `PAGE_LOST` is a lost page, so entries go off for the day (QD-DEC-0004,
`page_lost_fail_closed`); and the session runner and the pipeline jobs page under their own roles, so each has first
claim on its own lost priority-5 pages and another role takes one only after core's grace.

These run core's real `Alerts` and `Pager` over an httpx mock transport standing in for quantdesk-api's relay."""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from quantdesk_core import ledger
from quantdesk_core.alerts import PageLostError

from quantdesk_options_clone import paths
from tests.rig import Rig

RELAY = "http://api:8000/internal/alerts"
KEY_ID = "options-clone"


def relay_answering(status: int, error: str) -> tuple[httpx.Client, list[httpx.Request]]:
    """A client whose every relay POST gets `status` with `{"error": error}`, as quantdesk-api's relay answers."""
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            status, content=json.dumps({"error": error}).encode(), headers={"content-type": "application/json"}
        )

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def key() -> SecretStr:
    return SecretStr(secrets.token_hex(16))  # a fresh key per run, never a real one


def wait_for(cond: Callable[[], bool], within_s: float = 5.0) -> bool:
    end = time.monotonic() + within_s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


# ---- QD-DEC-0004: PAGE_LOST from the relay is a loss --------------------------------------------------------------------
def test_qd_dec_0004_page_lost_from_the_relay_turns_entries_off_for_the_day_and_exits_go_on(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    client, seen = relay_answering(503, "PAGE_LOST")
    pager = paths.session_pager(tmp_path / "state", RELAY, KEY_ID, key(), client=client)
    g.r.pager = pager
    try:
        g.r.raw_fire("options-clone-test-critical", "Options clone: a critical page", "Entries are off.", 5)
        assert wait_for(lambda: len(seen) >= 1)

        def lost() -> bool:
            g.r.check_pages()
            return "pages-lost" in g.r.off

        assert wait_for(lost), "the relay's PAGE_LOST must reach the runner as a lost page"
        assert "pages-lost" in g.r.all_off()
        assert [x for x in ledger.read(g.journal.path) if x["event"] == "page_lost"]  # recorded on the engine's host
        g.quote(0.9)
        g.r.step()
        assert g.gw.kinds() == ["exit"] and p.state == "exiting"  # exits are still managed
        assert "pages-lost" in g.r.off  # for the day
    finally:
        pager.close(timeout_s=2.0)  # the loss was raised once, to the runner; close does not raise it again
    assert pager.lost == 1


def test_a_relay_that_is_only_down_spools_and_is_not_yet_a_loss(tmp_path: Path) -> None:
    """A 503 without PAGE_LOST (the api restarting) is retried from the spool, not a loss inside core's 60 s."""
    g = Rig(tmp_path)
    client, seen = relay_answering(503, "UNAVAILABLE")
    pager = paths.session_pager(tmp_path / "state", RELAY, KEY_ID, key(), client=client)
    g.r.pager = pager
    try:
        g.r.raw_fire("options-clone-test-critical", "Options clone: a critical page", "Entries are off.", 5)
        assert wait_for(lambda: len(seen) >= 1)
        time.sleep(0.2)
        g.r.check_pages()
        assert "pages-lost" not in g.r.off
    finally:
        with pytest.raises(PageLostError):
            pager.close(timeout_s=1.0)  # still unsent at close: counted as lost (fail closed)


# ---- roles: each claims only its own priority-5 markers ----------------------------------------------------------------
class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_the_session_and_the_jobs_page_under_their_own_roles(tmp_path: Path) -> None:
    client, _ = relay_answering(500, "")
    s = paths.relay_alerts(tmp_path, RELAY, KEY_ID, key(), role=paths.SESSION_ROLE, client=client)
    j = paths.relay_alerts(tmp_path, RELAY, KEY_ID, key(), role=paths.JOBS_ROLE, client=client)
    assert (s.owner, j.owner) == ("oc-session", "oc-jobs")


def test_each_role_claims_only_its_own_lost_page_until_cores_grace(tmp_path: Path) -> None:
    """Both roles over one alerts root, the relay failing: the session's unsent priority-5 page is the session's to
    raise at 60 s; the jobs' process leaves it until 120 s, then raises it. And the other way round."""
    for raiser_role, other_role in ((paths.SESSION_ROLE, paths.JOBS_ROLE), (paths.JOBS_ROLE, paths.SESSION_ROLE)):
        root = tmp_path / raiser_role
        clock = Clock()
        client, _ = relay_answering(500, "")
        raiser = paths.relay_alerts(root, RELAY, KEY_ID, key(), role=raiser_role, client=client, clock=clock)
        other = paths.relay_alerts(root, RELAY, KEY_ID, key(), role=other_role, client=client, clock=clock)
        raiser.fire("options-clone-test-critical", "Options clone: a critical page", "Entries are off.", 5)
        clock.t += 61
        other.flush_and_check()  # another role: not yet, the raiser has first claim
        with pytest.raises(PageLostError):
            raiser.flush_and_check()  # the raiser's own lost page, at 60 s
        clock2 = Clock()
        root2 = tmp_path / f"{raiser_role}-grace"
        raiser2 = paths.relay_alerts(root2, RELAY, KEY_ID, key(), role=raiser_role, client=client, clock=clock2)
        other2 = paths.relay_alerts(root2, RELAY, KEY_ID, key(), role=other_role, client=client, clock=clock2)
        raiser2.fire("options-clone-test-critical", "Options clone: a critical page", "Entries are off.", 5)
        clock2.t += 61
        other2.flush_and_check()
        clock2.t += 60  # past the grace: someone always raises it
        with pytest.raises(PageLostError):
            other2.flush_and_check()


def test_the_pipeline_jobs_alerts_are_built_under_the_jobs_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(paths, "_data", tmp_path)
    monkeypatch.setattr(paths, "_relay", (RELAY, KEY_ID, key()))
    assert paths.make_alerts().owner == paths.JOBS_ROLE


def test_a_lost_page_before_the_session_is_journaled_and_the_job_exits_with_its_code(tmp_path: Path) -> None:
    """Calendar unreadable: the job pages at priority 5 and exits 2. If that page is lost, `close` raises in core 0.3.1;
    the job journals `page_lost` and still returns its own code, never a traceback."""
    from quantdesk_options_clone.journal import Journal
    from quantdesk_options_clone.session_job import close_pager

    j = Journal(tmp_path / "journal" / "options_clone.jsonl")
    j.init()
    client, seen = relay_answering(503, "PAGE_LOST")
    pager = paths.session_pager(tmp_path / "state", RELAY, KEY_ID, key(), client=client)
    pager.fire("options-clone-calendar-test", "Options clone could not read the calendar", "Five tries failed.", 5)
    assert wait_for(lambda: len(seen) >= 1)
    assert close_pager(pager, j) is False
    assert [x for x in ledger.read(j.path) if x["event"] == "page_lost"]
