"""A restart keeps the names the session chose at its first arm, and a name's cooldown after a losing trade.

Restated from the paper desk's session tests for this fix against the test doubles: two runners over one state folder
stand for the first process and the restarted one.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from quantdesk_core.sanitise import is_page_safe

from quantdesk_options_clone.plan import OptionPlan
from tests import scenario as sc
from tests.rig import Rig
from tests.test_replay_marks import _daily_rows

FOCUS = ("AMZN", "META", "TSLA")
EVERY = (*FOCUS, "NVDA", "SPY", "QQQ")


def _events(g: Rig, kind: str) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in Path(g.journal.path).read_text().splitlines() if line.strip()]
    return [r for r in rows if r.get("event") == kind]


def _rig(tmp_path: Path, hhmm: str, focus: tuple[str, ...] | None = FOCUS) -> tuple[Rig, list[int]]:
    """A runner that has not armed yet, every root with clean daily bars and contracts today, the desk holding every
    root but the index ones, and a focus edition for today naming `focus` (None: the route is down). The list counts
    the focus reads."""
    g = Rig(tmp_path, hhmm)
    del g.r.names["SPY"]
    g.data.daily_rows = {r: _daily_rows(g.day, "2025-11-03", base=100.0 + i) for i, r in enumerate(EVERY)}
    g.data.minutes_rows = {}
    g.data.oi = {sc.OCC: 100.0}
    g.r.desk = [*FOCUS, "NVDA"]
    reads: list[int] = []
    set_focus(g, focus, reads)
    return g, reads


def set_focus(g: Rig, focus: tuple[str, ...] | None, reads: list[int]) -> None:
    doc = None if focus is None else {"items": [{"symbol": x, "rank": i + 1} for i, x in enumerate(focus)]}
    edition = None if focus is None else g.day.isoformat()

    def read() -> tuple[Any, Any]:
        reads.append(1)
        return doc, edition

    g.api.focus = read  # type: ignore[method-assign]


def _saved(g: Rig) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(g.r.names_path().read_text())
    return out


def test_a_restart_once_entries_could_run_keeps_the_names_the_first_arm_chose(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    chose = sorted(g.r.names)
    assert set(FOCUS) <= set(chose) and g.r.names_source == "focus"

    again, reads = _rig(tmp_path, "11:00", focus=("NVDA",))  # a later edition names another root
    again.r.arm()
    assert sorted(again.r.names) == chose and reads == []  # the focus route is not read on a restart
    n = _events(again, "names")[-1]
    assert n["restart"] is True and n["source"] == "focus" and n["off_desk"] == [] and n["topped_up"] == []
    assert _events(g, "names")[0]["restart"] is False
    saved = _saved(g)
    assert saved["names"] == chose and saved["session"] == g.day.isoformat() and saved["source"] == "focus"
    assert saved["saved_at"].endswith("+00:00")  # UTC, with its offset
    assert dt.datetime.fromisoformat(saved["saved_at"]) == sc.at("09:25", 2)


def test_a_restart_whose_names_record_was_never_journaled_still_keeps_the_saved_names(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    chose = sorted(g.r.names)
    again, reads = _rig(tmp_path, "11:00", focus=("NVDA",))
    again.r.journal.has_event = lambda *a, **k: False  # type: ignore[method-assign]  # the first arm's record was lost
    again.r.arm()
    assert sorted(again.r.names) == chose and reads == []


def test_a_restart_before_the_first_entry_time_with_a_plan_today_keeps_the_names(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    chose = sorted(g.r.names)
    again, reads = _rig(tmp_path, "09:50", focus=("NVDA",))
    again.r.store.save(_plan(again, "AMZN", 1.5, 1.6, "09:49"))
    again.r.arm()
    assert sorted(again.r.names) == chose and reads == []


def test_a_restart_before_entries_could_run_chooses_afresh_as_a_first_arm_does(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=None)  # the focus route is down at the first arm
    g.r.arm()
    assert g.r.names_source == "fallback" and sorted(g.r.names) == ["QQQ", "SPY"]
    again, reads = _rig(tmp_path, "09:40")
    again.r.arm()
    assert reads == [1] and set(FOCUS) <= set(again.r.names) and (again.r.names_source or "").startswith("focus")
    assert _events(again, "names")[-1]["restart"] is False
    assert _saved(again)["names"] == sorted(again.r.names)  # the fresh choice is the one kept


def test_an_unreadable_or_other_sessions_names_file_is_not_used(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "11:00")
    path = g.r.names_path()
    assert g.r.chosen_names() is None
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert g.r.chosen_names() is None and _events(g, "names_not_restored")
    day = g.day.isoformat()
    path.write_text(json.dumps({"session": "2026-12-01", "source": "focus", "names": ["SPY"]}))
    assert g.r.chosen_names() is None
    path.write_text(json.dumps({"session": day, "source": "hand-edited", "names": ["SPY"]}))
    assert g.r.chosen_names() is None  # only the sources the runner writes
    path.write_text(json.dumps({"session": day, "source": "focus", "names": "SPY"}))
    assert g.r.chosen_names() is None
    path.write_text(json.dumps({"session": day, "source": "focus", "names": ["spy"]}))
    assert g.r.chosen_names() == (["SPY"], "focus")
    reasons = [e["reason"] for e in _events(g, "names_not_restored")]
    assert reasons == ["missing", "unreadable", "session", "source", "shape"]


def test_every_source_prepare_can_write_is_read_back(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "11:00")
    g.r.names["AMZN"] = g.r.names.get("AMZN") or _name("AMZN")
    for source in ("focus", "focus+top-up", "fallback", "fallback+top-up"):
        g.r.save_names(source)
        assert g.r.chosen_names() == (["AMZN"], source)


def _name(root: str) -> Any:
    from quantdesk_options_clone.runner import Name

    return Name(root, [], {})


def _unusable_restart(tmp_path: Path, write: Any) -> tuple[Rig, list[int]]:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    write(g.r.names_path())
    again, reads = _rig(tmp_path, "11:00")
    again.r.arm()
    return again, reads


def test_a_restart_whose_saved_names_cannot_be_used_keeps_entries_off_and_pages(tmp_path: Path) -> None:
    day = "2026-12-01"
    for i, write in enumerate(
        [
            lambda f: f.unlink(),
            lambda f: f.write_text("{not json"),
            lambda f: f.write_text(json.dumps({"session": day, "source": "focus", "names": ["NVDA"]})),
            lambda f: f.write_text(json.dumps({"session": None, "source": "hand-edited", "names": ["NVDA"]})),
        ]
    ):
        g, reads = _unusable_restart(tmp_path / str(i), write)
        assert g.r.names == {} and reads == []  # the focus route is not read, nothing is topped up
        assert g.r.off["names"] == "saved names unusable" and "options-clone:names-unusable" in g.pages.keys()
        assert _events(g, "names")[-1]["restart"] is True and _events(g, "names_not_restored")


def test_an_open_plan_is_still_managed_after_a_restart_that_keeps_no_name(tmp_path: Path) -> None:
    g, _ = _unusable_restart(tmp_path, lambda f: f.unlink())
    p = g.open_plan()  # SPY is always read; this plan is on a root that is no longer a name
    p.root = "AMZN"
    g.r.names.clear()  # as after the restart above, or a name the final pre-market read removed
    g.minute_rows("11:00")
    g.data.minutes_rows["AMZN"] = list(g.data.minutes_rows["SPY"])
    _, _, stalled, bars_ok = g.r.read_tape(g.clock.t)
    assert bars_ok.get("AMZN") is True and "AMZN" not in stalled  # managed on its own bars, not exited as stalled


def test_a_late_first_arm_with_no_names_record_yet_chooses_normally(tmp_path: Path) -> None:
    g, reads = _rig(tmp_path, "10:30")
    g.r.arm()
    assert reads == [1] and set(FOCUS) <= set(g.r.names) and "names" not in g.r.off
    assert _events(g, "names")[-1]["restart"] is False and not _events(g, "names_not_restored")


def test_a_restart_exactly_at_the_first_entry_time_keeps_the_names(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    before, reads = _rig(tmp_path / "x", "09:25")  # one second earlier is still a normal arm
    before.r.journal = g.journal
    before.r.write = g.journal.write
    before.r.state = g.r.state
    before.clock.t = sc.at("10:00") - dt.timedelta(seconds=1)
    before.r.prepare()
    assert reads == [1] and _events(g, "names")[-1]["restart"] is False
    again, reads = _rig(tmp_path, "10:00", focus=("NVDA",))
    again.clock.t = sc.at("10:00")
    again.r.arm()
    assert reads == [] and _events(again, "names")[-1]["restart"] is True and "NVDA" not in again.r.names


def test_a_failed_save_is_journaled_and_paged(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    (g.r.state / "names").parent.mkdir(parents=True, exist_ok=True)
    (g.r.state / "names").write_text("")  # a file where the folder should be
    g.r.arm()
    assert _events(g, "names_not_saved") and "options-clone:names-not-saved" in g.pages.keys()


def test_the_names_pages_reach_the_phone_as_written(tmp_path: Path) -> None:
    """The relay sends core's `scrub(text)`; a text the scrubber would change reaches the phone mangled (a lone capital
    letter reads as a symbol)."""
    g, _ = _rig(tmp_path, "09:25")
    sent: list[tuple[str, str]] = []
    g.r.fire = lambda key, title, msg, prio=4: sent.append((title, msg))  # type: ignore[method-assign]
    (g.r.state / "names").parent.mkdir(parents=True, exist_ok=True)
    (g.r.state / "names").write_text("")  # names-not-saved
    g.r.arm()
    g.r.unusable_names()  # names-unusable
    assert len(sent) >= 2
    assert all(is_page_safe(title) and is_page_safe(msg) for title, msg in sent), sent


def test_a_restart_with_an_empty_desk_keeps_only_the_listed_names_and_says_so(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    again, _ = _rig(tmp_path, "11:00")
    again.r.desk = []  # an unreadable desk file reads as an empty desk
    again.r.arm()
    assert set(again.r.names) <= {"SPY", "QQQ"} and _events(again, "restart_desk_empty")


def test_a_restart_drops_a_saved_name_taken_off_the_desk_and_keeps_the_listed_names(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25")
    g.r.arm()
    listed = {"SPY", "QQQ"} & set(g.r.names)
    assert listed
    again, _ = _rig(tmp_path, "11:00")
    again.r.desk = ["AMZN", "TSLA"]  # META taken off the desk; the index names were never on it
    again.r.arm()
    assert "META" not in again.r.names and {"AMZN", "TSLA"} | listed <= set(again.r.names)
    n = _events(again, "names")[-1]
    assert n["off_desk"] == ["META"] and n["restart"] is True


def test_a_root_dropped_for_bars_quality_at_the_first_arm_stays_dropped_on_a_restart(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    g.data.pre_codes = {"QQQ": ["BARS_GAP"]}
    g.r.arm()
    assert "QQQ" not in g.r.names and _events(g, "names")[-1]["dropped"]["QQQ"] == "levels_bars_quality"
    again, _ = _rig(tmp_path, "11:00", focus=("AMZN",))  # clean bars now
    again.r.arm()
    assert "QQQ" not in again.r.names  # not chosen again as standing, nor topped up toward names.min_names
    assert sorted(again.r.names) == sorted(g.r.names) and _events(again, "names")[-1]["topped_up"] == []


def test_a_restart_never_adds_a_name_when_a_kept_name_fails(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    g.r.arm()
    assert sorted(g.r.names) == ["AMZN", "QQQ"]  # the focus name and the standing name
    again, _ = _rig(tmp_path, "11:00", focus=("AMZN",))
    again.data.pre_codes = {"AMZN": ["BARS_GAP"]}
    again.r.arm()
    assert sorted(again.r.names) == ["QQQ"]  # AMZN is dropped; SPY (top_up) does not fill its place
    n = _events(again, "names")[-1]
    assert n["dropped"] == {"AMZN": "levels_bars_quality"} and n["topped_up"] == []


def test_a_name_taken_out_after_the_open_stays_out_on_a_restart(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    g.r.pm_final = False
    g.r.arm()
    assert sorted(g.r.names) == ["AMZN", "QQQ"]
    g.clock.t = sc.at("09:31")
    g.data.pre_codes = {"AMZN": ["BARS_GAP"]}  # the final 04:00 to 09:30 read
    g.r.finalise_premarket(g.clock.t)
    assert sorted(g.r.names) == ["QQQ"]
    again, _ = _rig(tmp_path, "11:00", focus=("AMZN",))  # that read is clean now
    again.r.arm()
    assert sorted(again.r.names) == ["QQQ"] and _saved(g)["names"] == ["QQQ"]


def test_a_first_arm_that_dropped_every_root_keeps_none_on_a_restart(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    g.data.pre_codes = {"AMZN": ["BARS_GAP"], "QQQ": ["BARS_GAP"], "SPY": ["BARS_GAP"]}
    g.r.arm()
    assert g.r.names == {} and g.r.off["names"] == "no name to trade"
    again, reads = _rig(tmp_path, "11:00", focus=("AMZN",))  # clean bars now
    again.r.arm()
    assert again.r.names == {} and reads == [] and again.r.off["names"] == "no name to trade"
    assert _events(again, "names")[-1]["restart"] is True


def test_a_name_dropped_on_one_restart_stays_out_on_the_next(tmp_path: Path) -> None:
    g, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    g.r.arm()
    assert sorted(g.r.names) == ["AMZN", "QQQ"]
    second, _ = _rig(tmp_path, "11:00", focus=("AMZN",))
    second.data.pre_codes = {"AMZN": ["BARS_GAP"]}
    second.r.arm()
    assert sorted(second.r.names) == ["QQQ"]
    third, _ = _rig(tmp_path, "12:00", focus=("AMZN",))  # clean again
    third.r.arm()
    assert sorted(third.r.names) == ["QQQ"] and _saved(third)["names"] == ["QQQ"]


# ---- the cooldown after a losing trade ------------------------------------------------------------------------------


def _plan(g: Rig, root: str, fill: float, exit_fill: float, exit_hhmm: str, n: int = 1) -> OptionPlan:
    return OptionPlan(
        f"{g.day.isoformat()}-O-{n}",
        g.day.isoformat(),
        root,
        sc.OCC,
        "call",
        "retest",
        "PDH",
        99.5,
        95.0,
        None,
        fill,
        fill,
        1.0,
        "09:58",
        state="closed",
        seq=3,
        own_qty=0,
        fill=fill,
        filled_at=sc.at("10:00").isoformat(),
        exit_fill=exit_fill,
        exit_at=sc.at(exit_hhmm).isoformat(),
        exit_reason="stop",
        recorded=True,
    )


def _armed_after_a_loss(tmp_path: Path, hhmm: str, exit_hhmm: str = "10:30", exit_fill: float = 1.0) -> Rig:
    first, _ = _rig(tmp_path, "09:25", focus=("AMZN",))
    first.r.arm()
    g, _ = _rig(tmp_path, hhmm, focus=("AMZN",))
    g.r.store.save(_plan(g, "AMZN", 1.5, exit_fill, exit_hhmm))
    g.r.arm()
    return g


def test_a_restart_inside_a_names_cooldown_keeps_it(tmp_path: Path) -> None:
    g = _armed_after_a_loss(tmp_path, "10:40")
    nm = g.r.names["AMZN"]
    assert nm.cooldown_until == sc.at("10:30") + dt.timedelta(minutes=20)  # day.name_cooldown_after_loss_min
    blocks, _ = g.r.blocks("AMZN", nm, g.clock.t, set(), False, 0, None, {"AMZN": True})
    assert blocks["cooldown"] == "cooldown"
    assert g.r.names["QQQ"].cooldown_until is None  # only the name that lost


def test_a_cooldown_that_has_passed_by_the_restart_is_not_restored(tmp_path: Path) -> None:
    g = _armed_after_a_loss(tmp_path, "10:51")
    assert g.r.names["AMZN"].cooldown_until is None


def test_a_winning_trade_or_an_exit_time_without_its_offset_restores_no_cooldown(tmp_path: Path) -> None:
    g = _armed_after_a_loss(tmp_path, "10:40", exit_fill=1.9)
    assert g.r.names["AMZN"].cooldown_until is None
    naive = _plan(g, "AMZN", 1.5, 1.0, "10:30", n=2)
    naive.exit_at = f"{g.day.isoformat()}T10:30:00"
    g.r.plans = [naive]
    g.r.restore_cooldowns()
    assert g.r.names["AMZN"].cooldown_until is None


def test_a_losing_plan_from_the_day_before_restores_no_cooldown(tmp_path: Path) -> None:
    g = _armed_after_a_loss(tmp_path, "10:40", exit_fill=1.9)  # today's trade won
    old = _plan(g, "AMZN", 1.5, 1.0, "10:30", n=2)
    yesterday = (g.day - dt.timedelta(days=1)).isoformat()
    old.trade_id, old.date = f"{yesterday}-O-1", yesterday
    old.exit_at = (sc.at("10:30") - dt.timedelta(minutes=5)).isoformat()  # its cooldown would still run if dated today
    g.r.plans.append(old)
    g.r.restore_cooldowns()
    assert g.r.names["AMZN"].cooldown_until is None
