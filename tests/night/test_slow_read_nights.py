"""Whole nights in which a slow broker read stands in front of the bot's read of the order service's state, with the
script's trade open and its exit due. The state read is the gateway's own `engine_state` against a lock that is held on
the night's clock (`FaultedNight._state_read`): how long it waits and when it gives a kept answer are the code's.

They need an order service that keeps its answers, and are skipped on one that does not."""

from __future__ import annotations

import datetime as dt
import json
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

from tests.night.faulted import FaultedNight
from tests.night.test_faulted_nights import Prop, _night, _night_of, _record

gateway: Any = import_module("quantdesk_execution.gateway")
if not hasattr(gateway, "STATE_LOCK_S"):
    pytest.skip("this order service keeps no state answers", allow_module_level=True)


@pytest.mark.parametrize(
    ("reads", "took_s", "lasts_s"),
    [
        (("account",), 0.8, 300),  # inside the wait: the lock comes in time
        (("account",), 6.0, 300),  # longer than the bot's own limit for one read
        (("account", "open_orders", "positions"), 9.0, 300),  # 27 s a poll: longer than a kept answer may be given
    ],
)
def test_the_broker_reads_slowly_with_a_trade_open_and_its_exit_due(
    tmp_path: Path, record_property: Prop, reads: tuple[str, ...], took_s: float, lasts_s: float
) -> None:
    def slow(n: FaultedNight) -> None:
        n.faults.add("broker", "slow", n.at("10:28"), lasts_s, seconds=took_s, calls=reads)

    n = _night(tmp_path, slow)
    _record(n, record_property)
    waits = [w for _, w, _ in n.state_waits]
    got = {k: sum(g == k for _, _, g in n.state_waits) for k in ("kept", "built", "timed out")}
    seen = {"reads": reads, "took_s": took_s, "met_a_held_lock": len(waits), "longest_wait_s": max(waits, default=0)}
    record_property("state_reads", json.dumps({**seen, **got}))
    print("STATE", json.dumps({**seen, **got}), "PAGES", n.rig.pages, "BOT", [str(p)[:90] for p in n.pages.fired][:12])
    if not waits:
        pytest.fail("no state read met a held lock")
    assert n.seen.violations == [] and n.seen.max_contracts == 1
    assert all(w <= gateway.STATE_LOCK_S for _, w, g in n.state_waits if g == "kept")
    if took_s < gateway.STATE_LOCK_S:
        assert got["kept"] == got["timed out"] == 0
    if len(reads) == 1:
        assert got["timed out"] == 0  # the bot is never left without an answer behind one slow read


def test_a_kept_answer_is_never_given_past_its_age(tmp_path: Path) -> None:
    """One read of 25 s: a state read early in it is given the kept answer, one late in it is not."""
    ages: list[float] = []

    class Aged(FaultedNight):
        def _state_read(self, request: httpx.Request, free_at: dt.datetime) -> httpx.Response:
            kept = self.rig.gw._kept
            r = super()._state_read(request, free_at)
            if self.state_waits[-1][2] == "kept":
                ages.append(self.clock().timestamp() - kept.at(self.clock())["options_clone"][0])
            return r

    n = _night_of(
        Aged,
        tmp_path,
        lambda n: n.faults.add("broker", "slow", n.at("10:28"), 60, seconds=25.0, calls=("account",)),
    )
    assert ages and 0 <= min(ages) and max(ages) <= gateway.KEPT_MAX_AGE_S
    assert n.seen.violations == []
    assert dt.timedelta(0) < n.clock() - n.at("16:00")
