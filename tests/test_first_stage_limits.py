"""The owner's first live stage (2026-12-16): one contract, one entry a day, done for the day after the first loss, and
dollar limits that only the owner sets. While those are TODO_OWNER the shipped file refuses to load, and
`test_the_shipped_w_and_l_are_set_and_fit_the_funded_account` fails: that failure is the gate, on purpose."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.limits import DOLLAR_KEYS, Context, EntryRefused, Limits, LimitsUnset, check_entry
from tests import scenario as sc
from tests.rig import Rig

FUNDED = 428.66  # the live account as funded, read by the owner on 2026-12-16 (quantdesk-infra go-live checklist)


def shipped() -> dict[str, Any]:
    r: dict[str, Any] = yaml.safe_load((sc.ROOT / "config" / "risk.yaml").read_text())
    return r


def test_the_shipped_first_stage_counts() -> None:
    o = shipped()["O"]
    assert (o["max_contracts"], o["max_open_positions"], o["max_entries_per_day"]) == (1, 1, 1)
    assert sc.cfg()["day"]["done_after_losses"] == 1


def test_the_shipped_file_refuses_to_load_while_a_dollar_field_is_not_set() -> None:
    o = shipped()["O"]
    unset = [k for k in DOLLAR_KEYS if not isinstance(o[k], int | float) or isinstance(o[k], bool) or o[k] <= 0]
    if not unset:
        pytest.skip("every dollar field is set")
    with pytest.raises(LimitsUnset) as e:
        Limits.from_risk(shipped())
    assert all(k in str(e.value) for k in unset)


@pytest.mark.parametrize("bad", ["TODO_OWNER", None, 0, -1, True, ""])
def test_a_dollar_field_that_is_a_placeholder_blank_zero_or_bool_refuses_the_file(bad: Any) -> None:
    for k in DOLLAR_KEYS:
        r = sc.risk()
        r["O"][k] = bad
        with pytest.raises(LimitsUnset, match=k):
            Limits.from_risk(r)


def test_the_shipped_w_and_l_are_set_and_fit_the_funded_account() -> None:
    """W = max_premium, the most one entry may cost; L = drawdown_latch, the drawdown floor. The owner sets both."""
    o = shipped()["O"]
    w, l_ = o["max_premium"], o["drawdown_latch"]
    assert isinstance(w, int | float) and isinstance(l_, int | float), (
        "owner: set W (max_premium) and L (drawdown_latch)"
    )
    assert 0 < w <= l_ < FUNDED


def test_a_second_entry_the_same_day_is_refused() -> None:
    lim = Limits.from_risk(sc.risk())
    ctx = Context(now=sc.at("10:30"), names_today={"SPY"})
    check_entry(1, 1.0, ctx, lim, sc.OCC, "SPY")  # the first goes
    ctx.entries_today = 1
    with pytest.raises(EntryRefused) as e:
        check_entry(1, 1.0, ctx, lim, sc.OCC, "SPY")
    assert e.value.code == "max-entries"


def test_a_contract_priced_over_max_limit_price_is_refused() -> None:
    lim = Limits.from_risk(sc.risk())
    ctx = Context(now=sc.at("10:30"), names_today={"SPY"})
    with pytest.raises(EntryRefused) as e:
        check_entry(1, lim.max_limit_price + 0.01, ctx, lim, sc.OCC, "SPY")
    assert e.value.code == "limit-over-cap"


def test_one_losing_trade_ends_the_day(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = g.open_plan()
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.5, p.filled_at, "", it.ProtectionView("filled", 1, 1.1, g.clock.t.isoformat())
    )
    g.quote(1.1)
    g.r.step()
    assert p.state == "closed" and (p.pnl(g.r.fee) or 0.0) < 0  # one loss
    g.r.look_for_entries(g.clock.t, {}, {}, set())
    assert "losses" in g.r.all_off()  # entries are off for the rest of the day
