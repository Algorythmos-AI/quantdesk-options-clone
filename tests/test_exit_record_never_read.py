"""An exit that was sent and whose record cannot be read is paged as one that does not fill: once, after the same time."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.runner import EXIT_STUCK_S
from tests import scenario as sc
from tests.rig import Rig
from tests.test_runner_more import _exit_started, _poll


def _bad(g: Rig, xid: str, how: str) -> None:
    real = g.gw.status

    def status(x: str) -> it.IntentStatus:
        if x == xid or how == "all-500":
            raise it.RecordUnreadable(None) if how == "unreadable" else it.GatewayError("status read: http 500")
        return real(x)

    setattr(g.gw, "status", status)


def _pages(g: Rig) -> list[str]:
    return [k for k in g.pages.keys() if "exit-failed" in k]


@pytest.mark.parametrize("how", ["http-500", "unreadable", "all-500"])
def test_it_is_paged_once_after_the_same_time(tmp_path: Path, how: str) -> None:
    g, p = _exit_started(tmp_path)
    _bad(g, p.exit_ids[-1], how)
    for _ in range(int(EXIT_STUCK_S // 60) - 1):
        _poll(g, 60)
    assert _pages(g) == []
    _poll(g, 60)
    assert len(_pages(g)) == 1
    for _ in range(5):
        _poll(g, 60)
    assert len(_pages(g)) == 1 and len(g.gw.sent) == 1 and p.state == "exiting"


def test_guard_one_that_can_be_read_again_in_time_is_not_paged(tmp_path: Path) -> None:
    g, p = _exit_started(tmp_path)
    xid = p.exit_ids[-1]
    _bad(g, xid, "http-500")
    _poll(g, 60)
    g.gw.__dict__.pop("status")
    g.gw.statuses[xid] = it.IntentStatus(xid, "filled", 1, 0.9, sc.at("11:01").isoformat())
    _poll(g, EXIT_STUCK_S)
    assert p.state == "closed" and _pages(g) == []
