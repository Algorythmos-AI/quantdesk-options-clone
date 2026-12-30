"""One joined night, both real programs from start to end of day, with today's contracts and the next session's listed side
by side (the rig is `tests/night/joined.py`). `names.expiry` decides which is bought, and with it the time of its close."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
import pytest

from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:  # this repository's own environment does not install execution
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

from tests import doubles as d
from tests.night.faulted import FaultedNight
from tests.night.test_faulted_nights import _clean_end, _held_until, _night
from tests.night.test_offline_night import OCC

NEXT = d.DAY + dt.timedelta(days=1)
OCC_NEXT = OCC.replace(f"{d.DAY:%y%m%d}", f"{NEXT:%y%m%d}")


def _both_dates_listed(n: FaultedNight) -> None:
    """The script holds one expiry at a time: it is set to the one each question is about."""
    listed = {x.isoformat(): f"{x:%y%m%d}" for x in (d.DAY, NEXT)}
    route, quote = n.md.route, n.script.quote

    def quoted(occ: str) -> tuple[float, float] | None:
        if occ[3:9] in listed.values():
            n.script.m.exp = occ[3:9]
        return quote(occ)

    def answer(request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path.startswith("/option/contracts/"):
            root, found = path.rsplit("/", 1)[1], {}
            first = q.get("expiry") or q.get("expiry_gte", "")
            last = q.get("expiry") or q.get("expiry_lte", "")
            for day, exp in listed.items():
                if first <= day <= last:
                    n.script.m.exp = exp
                    found.update(n.script.contracts(root))
            return httpx.Response(200, json={"root": root, "contracts": [], "open_interest": found})
        if path.startswith("/option/chain/"):
            n.script.m.exp = listed[q["expiry"]]
        return route(request)

    n.md.route = answer  # type: ignore[method-assign]
    n.script.quote = quoted  # type: ignore[method-assign]


@pytest.mark.parametrize(
    ("word", "bought", "close"), [("after_last_day", OCC_NEXT, "15:10"), ("nearest", OCC, "14:45")]
)
def test_the_word_decides_which_date_is_bought_and_when_it_is_closed(
    tmp_path: Path, word: str, bought: str, close: str
) -> None:
    def prepare(n: FaultedNight) -> None:
        n.cfg["names"]["expiry"] = word
        _both_dates_listed(n)
        for occ in (OCC, OCC_NEXT):
            _held_until(n, occ)

    n = _night(tmp_path, prepare)
    assert n.r is not None and n.r.policy == word
    assert {x["symbol"] for x in n.seen.placed} == {bought}
    assert n.state_at(n.at(close) - dt.timedelta(seconds=1)) == (1, 1, 1)  # open, its stop resting, one contract
    ((reason, at),) = n.exits()
    assert reason == "flatten" and at.startswith(close)
    _clean_end(n)
