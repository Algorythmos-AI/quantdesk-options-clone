"""Market-data's per-symbol bars quality (`/bars?symbols=`): a symbol whose bars are not ok is a stalled stock feed for that
root, and nothing reads a missing or odd quality block as clean."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any

import httpx

from quantdesk_options_clone import decide
from quantdesk_options_clone.marketdata import HttpMarketData, bars_quality
from quantdesk_options_clone.runner import Name
from tests import scenario as sc
from tests.rig import Rig

NOW = dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.UTC)


def _md(*pages: dict[str, Any]) -> HttpMarketData:
    it = iter(pages)
    return HttpMarketData(
        "http://md",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(it), headers={"x-qd-feed": "sip"}))
        ),
    )


def _q(**per: Any) -> dict[str, Any]:
    ok = all(v["ok"] for v in per.values())
    return {"ok": ok, "codes": sorted({c for v in per.values() for c in v["codes"]}), "symbols": per}


def test_one_of_two_symbols_gapped_marks_only_that_symbol_not_ok_and_logs_codes_only() -> None:
    page = {
        "bars": {"SPY": [], "QQQ": []},
        "quality": _q(SPY={"ok": True, "codes": []}, QQQ={"ok": False, "codes": ["BARS_GAP"]}),
        "notes": ["GAP_CHECK_SKIPPED_NO_CALENDAR", "free text with the symbol QQQ and a price 512.3"],
    }
    rows, q = _md(page).minutes_checked(["SPY", "QQQ"], NOW, NOW)
    assert set(rows) == {"SPY", "QQQ"}
    assert q.ok == {"SPY": True, "QQQ": False} and q.codes["QQQ"] == ("BARS_GAP",)
    assert q.notes == ("GAP_CHECK_SKIPPED_NO_CALENDAR",)  # codes only: free text is dropped


def test_the_unchecked_gap_case_is_not_ok_for_every_symbol() -> None:
    page = {
        "bars": {"SPY": [], "QQQ": []},
        "quality": _q(
            SPY={"ok": False, "codes": ["BARS_GAP_UNCHECKED"]}, QQQ={"ok": False, "codes": ["BARS_GAP_UNCHECKED"]}
        ),
        "notes": ["GAP_CHECK_SKIPPED_NO_CALENDAR"],
    }
    _, q = _md(page).minutes_checked(["SPY", "QQQ"], NOW, NOW)
    assert q.ok == {"SPY": False, "QQQ": False} and q.notes == ("GAP_CHECK_SKIPPED_NO_CALENDAR",)


def test_nothing_assumes_quality_ok_is_true() -> None:
    syms = ["SPY", "QQQ"]
    assert bars_quality([{"bars": {}}], syms).ok == {"SPY": False, "QQQ": False}  # no quality block
    assert bars_quality([{"quality": {"ok": True, "codes": []}}], syms).ok == {"SPY": False, "QQQ": False}  # no symbols
    odd = {"quality": {"ok": True, "codes": [], "symbols": {"SPY": {"ok": True, "codes": []}, "QQQ": "fine"}}}
    assert bars_quality([odd], syms).ok == {"SPY": True, "QQQ": False}
    code_with_ok = {"quality": {"symbols": {"SPY": {"ok": True, "codes": ["BARS_GAP"]}}}}
    assert bars_quality([code_with_ok], ["SPY"]).ok == {"SPY": False}  # any code means not fit
    assert bars_quality([], ["SPY"]).ok == {"SPY": False}


def test_a_symbol_that_fails_on_any_page_is_not_ok() -> None:
    p1 = {"bars": {"SPY": []}, "quality": _q(SPY={"ok": True, "codes": []}), "next_page_token": "t"}
    p2 = {"bars": {"SPY": []}, "quality": _q(SPY={"ok": False, "codes": ["BARS_GAP"]})}
    _, q = _md(p1, p2).minutes_checked(["SPY"], NOW, NOW)
    assert q.ok == {"SPY": False}


def _events(g: Rig, kind: str) -> list[dict[str, Any]]:
    path = g.journal.path
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    return [r for r in rows if r.get("event") == kind or r.get("kind") == kind]


def _two_names(g: Rig) -> None:
    g.r.names["QQQ"] = Name("QQQ", [], {}, g.day)
    g.minute_rows("11:00")
    g.data.minutes_rows["QQQ"] = list(g.data.minutes_rows["SPY"])


def test_a_gapped_root_is_a_stalled_feed_for_that_root_only(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    _two_names(g)
    g.data.bars_codes = {"QQQ": ["BARS_GAP"]}
    g.data.bars_notes = ["GAP_CHECK_SKIPPED_NO_CALENDAR"]
    _, _, stalled, bars_ok = g.r.read_tape(g.clock.t)
    assert bars_ok == {"QQQ": False, "SPY": True} and stalled == set()
    blocks, _ = g.r.blocks("QQQ", g.r.names["QQQ"], g.clock.t, stalled, False, 0, None, bars_ok)
    assert blocks["stalled"] == "stalled" and decide.REASON_CODE["stalled"] == "stock-feed-stalled"
    blocks, _ = g.r.blocks("SPY", g.r.names["SPY"], g.clock.t, stalled, False, 0, None, bars_ok)
    assert "stalled" not in blocks
    g.r.read_tape(g.clock.t)  # the same verdict twice is one journal line
    logged = _events(g, "bars_quality")
    assert len(logged) == 1 and logged[0]["bad"] == {"QQQ": ["BARS_GAP"]}
    assert logged[0]["notes"] == ["GAP_CHECK_SKIPPED_NO_CALENDAR"]


def test_an_unnamed_root_is_not_ok(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    g.data.bars_unnamed = {"SPY"}
    assert g.r.read_tape(g.clock.t)[3] == {"SPY": False}


def test_an_open_position_on_a_gapped_root_exits_stock_feed_stalled_and_other_roots_do_not(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    _two_names(g)
    g.data.bars_codes = {"QQQ": ["BARS_GAP_UNCHECKED"]}
    p = g.open_plan()  # SPY
    g.quote(1.6)
    g.r.step()
    assert g.gw.sent == [] and p.state == "open"  # another root's gap is not this position's
    g.data.bars_codes = {"SPY": ["BARS_GAP"]}
    g.r.step()
    assert g.gw.kinds() == ["exit"] and p.exit_reason == "stock-feed-stalled"


def test_the_pure_exit_rule_takes_bars_ok_and_true_is_the_old_behaviour() -> None:
    x = decide.ExitInputs(
        now=sc.at("11:00"),
        side="call",
        fill=1.5,
        filled_at=sc.at("10:50"),
        breakeven=False,
        invalidation=95.0,
        next_level=None,
        bid=1.6,
        quote_age_s=1.0,
        bars=[],
        tape=None,
        stalled=False,
        day_pnl=0.0,
        day_loss_latch=750.0,
        flatten=sc.at("15:10"),
    )
    assert x.bars_ok is True and decide.exit_reason(x, sc.cfg()) is None
    assert decide.exit_reason(dataclasses.replace(x, bars_ok=False), sc.cfg()) == "stock-feed-stalled"
    assert decide.exit_reason(dataclasses.replace(x, stalled=True), sc.cfg()) == "stock-feed-stalled"


# ---- levels_bars_quality (QD-DEC-0001): gapped or unchecked bars give no levels and no candidate ----------------------------


def _prepared(tmp_path: Path, hhmm: str = "08:00") -> Rig:
    from tests.test_replay_marks import _daily_rows

    g = Rig(tmp_path, hhmm)
    del g.r.names["SPY"]
    first = "2025-11-03"
    g.data.daily_rows = {r: _daily_rows(g.day, first, base=100.0 + i) for i, r in enumerate(["SPY", "QQQ"])}
    g.data.minutes_rows = {}
    g.data.oi = {sc.OCC: 100.0}
    g.r.cfg["names"]["fallback"] = ["SPY", "QQQ"]
    return g


def _names_event(g: Rig) -> dict[str, Any]:
    return _events(g, "names")[-1]


def test_a_gapped_premarket_read_excludes_only_that_root(tmp_path: Path) -> None:
    g = _prepared(tmp_path)
    g.data.pre_codes = {"QQQ": ["BARS_GAP"]}
    g.r.prepare()
    ev = _names_event(g)
    assert sorted(g.r.names) == ["SPY"] and ev["dropped"] == {"QQQ": "levels_bars_quality"}
    assert ev["levels_bars_quality"] == {"QQQ": ["BARS_GAP"]}


def test_unchecked_or_split_suspect_daily_bars_exclude_the_root_and_a_clean_day_excludes_none(tmp_path: Path) -> None:
    g = _prepared(tmp_path)
    g.data.daily_codes = {"SPY": ["SPLIT_SUSPECT"], "QQQ": ["BARS_GAP_UNCHECKED"]}
    g.r.prepare()
    assert g.r.names == {} and _names_event(g)["dropped"] == {
        "SPY": "levels_bars_quality",
        "QQQ": "levels_bars_quality",
    }
    clean = _prepared(tmp_path / "clean")
    clean.r.prepare()
    assert sorted(clean.r.names) == ["QQQ", "SPY"] and "levels_bars_quality" not in _names_event(clean)


def test_a_root_the_bars_quality_does_not_name_is_excluded(tmp_path: Path) -> None:
    g = _prepared(tmp_path)
    g.data.bars_unnamed = {"QQQ"}
    g.r.prepare()
    assert sorted(g.r.names) == ["SPY"]


def test_the_final_premarket_read_drops_a_gapped_name_for_the_day(tmp_path: Path) -> None:
    g = _prepared(tmp_path)
    g.r.prepare()
    assert sorted(g.r.names) == ["QQQ", "SPY"]
    g.clock.t = sc.at("09:31", 0)
    g.r.pm_final = False
    g.data.pre_codes = {"QQQ": ["BARS_GAP"]}
    g.r.finalise_premarket(g.clock.t)
    assert sorted(g.r.names) == ["SPY"] and g.r.pm_final
    assert _events(g, "premarket")[-1]["levels_bars_quality"] == {"QQQ": ["BARS_GAP"]}
