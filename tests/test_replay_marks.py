"""scripts/replay_marks.py rebuilds a replay session's marks with the engine's own level code, from fetched files."""

from __future__ import annotations

import ast
import datetime as dt
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from scripts import replay_marks as rm

from quantdesk_options_clone import levels as lv
from quantdesk_options_clone import session, setups
from quantdesk_options_clone.decide import OptionsCloneDecider
from quantdesk_options_clone.regime import NEW_YORK
from tests import scenario as sc
from tests.test_purity import _session_inputs

DAY = sc.DAY  # 2026-12-02, a Wednesday


def _sessions_before(day: dt.date, first: str) -> list[str]:
    out, d = [], first
    while d < day.isoformat():
        out.append(d)
        d = lv.next_session(d)
    return out


def _daily_rows(day: dt.date, first: str, base: float = 100.0) -> list[dict[str, Any]]:
    """Daily vendor rows for every session from `first` to the day before `day`: a drifting series with a few wide,
    strongly closed days so that supply/demand zones and big zones exist."""
    rows = []
    for i, d in enumerate(_sessions_before(day, first)):
        px = base + 8 * math.sin(i / 17) + i * 0.02
        rng = 1.0 + (3.5 if i % 23 == 5 else 0.0)
        o, c = px - 0.2, px + (rng * 0.45 if i % 23 == 5 else 0.1)
        h, lo = max(o, c) + rng * 0.3, min(o, c) - rng * 0.3
        t = dt.datetime.combine(dt.date.fromisoformat(d), dt.time(5, 0), dt.UTC)
        rows.append({"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": o, "h": h, "l": lo, "c": c, "v": 1000 + i, "n": 5})
    return rows


def _minute_rows(day: dt.date) -> list[dict[str, Any]]:
    """1-minute rows 03:58 to 09:35 New York. The highest high and lowest low sit at 03:59 and 09:30, outside the
    pre-market window, so an inexact window would read them; inside it the extremes are at 04:00 and 09:29."""
    rows = []
    t0 = dt.datetime.combine(day, dt.time(3, 58), NEW_YORK)
    for k in range(0, 338):  # 03:58 to 09:35
        at = t0 + dt.timedelta(minutes=k)
        hhmm = at.strftime("%H:%M")
        h, lo = 100.5, 99.5
        if hhmm == "03:59":
            h, lo = 120.0, 80.0
        elif hhmm == "09:30":
            h, lo = 121.0, 79.0
        elif hhmm == "04:00":
            h = 103.1234
        elif hhmm == "09:29":
            lo = 97.4321
        rows.append(
            {
                "t": at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "o": 100.0,
                "h": h,
                "l": lo,
                "c": 100.0,
                "v": 10,
            }
        )
    return rows


def _write_raw(raw: Path, day: dt.date, roots: dict[str, str], first: str | None = None) -> None:
    """A restored folder with daily bars (in three vendor shapes, by root) and 1-minute bars (.jsonl)."""
    first = first or rm.history_window(day)[0]
    fetched = raw / "fetched" / day.isoformat()
    (fetched / "daily").mkdir(parents=True)
    (fetched / "bars").mkdir(parents=True)
    for root, shape in roots.items():
        rows = _daily_rows(day, first, base=100.0 if root == "SPY" else 50.0)
        if shape == "pages":
            half = len(rows) // 2
            doc: Any = [
                {"bars": {root: rows[:half]}, "next_page_token": "x"},
                {"bars": {root: rows[half:]}, "next_page_token": None},
            ]
        elif shape == "single":
            doc = {"bars": rows, "symbol": root, "next_page_token": None}
        else:
            doc = rows
        (fetched / "daily" / f"{root}.json").write_text(json.dumps(doc))
        (fetched / "bars" / f"{root}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _minute_rows(day)))


def _run(raw: Path, *extra: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = rm.main(["--session", DAY.isoformat(), "--raw", str(raw), *extra])
    return code, capsys.readouterr().out


def test_marks_are_the_runners_own_for_every_root_and_shape(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages", "QQQ": "single", "AAPL": "list"})
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 0, out
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    assert set(doc) == {"SPY", "QQQ", "AAPL"}
    cfg = sc.cfg()
    for root, base in (("SPY", 100.0), ("QQQ", 50.0), ("AAPL", 50.0)):
        first = rm.history_window(DAY)[0]
        bars = [
            lv.Bar(d, r["o"], r["h"], r["l"], r["c"], r["v"])
            for r, d in zip(_daily_rows(DAY, first, base), _sessions_before(DAY, first))
        ]
        levels = lv.levels_for(bars, DAY.isoformat())
        pm = session.premarket_range(_minute_rows(DAY), DAY)
        want = session.marks(levels, cfg["levels"]["names"], cfg["levels"]["strong"], pm)
        got = [setups.Mark(m["name"], m["price"], m["strong"]) for m in doc[root]]
        assert got == want, root
        names = {m["name"] for m in doc[root]}
        assert names == set(cfg["levels"]["names"]) | {"PMKH", "PMKL"}
        assert [m["price"] for m in doc[root]] == sorted(m["price"] for m in doc[root])
        strong = {m["name"] for m in doc[root] if m["strong"]}
        assert set(cfg["levels"]["strong"]) <= strong and {"PMKH", "PMKL"}.isdisjoint(strong)


def test_premarket_high_and_low_are_exact_over_0400_to_0930(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    code, _ = _run(tmp_path, capsys=capsys)
    assert code == 0
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    by = {m["name"]: m["price"] for m in doc["SPY"]}
    assert by["PMKH"] == 103.1234 and by["PMKL"] == 97.4321  # not the 03:59 or 09:30 extremes
    # the converter's gate: within 1e-4 of production's rounded `premarket` row
    assert abs(by["PMKH"] - round(103.1234, 4)) <= 1e-4 and abs(by["PMKL"] - round(97.4321, 4)) <= 1e-4


def test_the_output_feeds_the_decider_as_plan_marks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    assert _run(tmp_path, capsys=capsys)[0] == 0
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    inputs = _session_inputs()
    inputs.plan["marks"] = doc
    trace = OptionsCloneDecider(sc.cfg()).decide(inputs)
    assert trace.engine == "options_clone" and trace.candidates[0].key == "SPY"


def test_prints_counts_only_and_no_price(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 0
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    for m in doc["SPY"]:
        assert repr(m["price"]) not in out and m["name"] not in out
    lines = out.strip().splitlines()
    assert (
        lines[0].startswith("root=SPY daily_bars=") and "premarket_minutes=338" in lines[0] and "marks=10" in lines[0]
    )
    assert lines[-1].startswith("roots=1 marks=10 written=1 path=")


def test_a_short_daily_history_is_refused_and_nothing_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    short_first = lv.next_session((DAY - dt.timedelta(days=200)).isoformat())
    _write_raw(tmp_path, DAY, {"SPY": "pages", "QQQ": "single"}, first=short_first)
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 1
    assert "daily_history_short=1" in out and out.strip().splitlines()[-1] == "roots=2 refused=2 written=0"
    assert not (tmp_path / "marks").exists()


def test_a_named_root_without_a_daily_file_refuses_the_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    code, out = _run(tmp_path, "--names", "SPY", "qqq", capsys=capsys)
    assert code == 1
    assert "root=QQQ daily_bars=0 premarket_minutes=0 marks=0 daily_file_missing=1" in out
    assert not (tmp_path / "marks").exists()


def test_a_stale_daily_file_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "list"})
    p = tmp_path / "fetched" / DAY.isoformat() / "daily" / "SPY.json"
    rows = json.loads(p.read_text())
    p.write_text(json.dumps(rows[:-1]))  # the day before the session is missing
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 1 and "daily_bars_stale=1" in out


def test_a_malformed_daily_row_is_refused_not_a_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "list", "QQQ": "list"})
    folder = tmp_path / "fetched" / DAY.isoformat() / "daily"
    rows = json.loads((folder / "SPY.json").read_text())
    rows[5] = {**rows[5], "t": "not a time"}
    (folder / "SPY.json").write_text(json.dumps(rows))
    rows = json.loads((folder / "QQQ.json").read_text())
    rows[5] = {"t": rows[5]["t"], "o": "x", "h": None, "l": 1, "c": 2, "v": 3}
    (folder / "QQQ.json").write_text(json.dumps(rows))
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 1
    # an unreadable time drops the row (`daily_raw`), which `load_ibkr` then flags as a missing session; an unreadable
    # price is caught where the runner's `prepare` catches it
    assert (
        "root=SPY" in out and "daily_bars_problems=1" in out and "root=QQQ" in out and "daily_rows_malformed=1" in out
    )
    assert not (tmp_path / "marks").exists()


def test_daily_bars_dated_on_or_after_the_session_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "list"})
    p = tmp_path / "fetched" / DAY.isoformat() / "daily" / "SPY.json"
    rows = json.loads(p.read_text())
    t = dt.datetime.combine(DAY, dt.time(5, 0), dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows.append({**rows[-1], "t": t, "h": 500.0, "l": 1.0})
    p.write_text(json.dumps(rows))
    code, _ = _run(tmp_path, capsys=capsys)
    assert code == 0
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    assert all(m["price"] < 400 for m in doc["SPY"])


def test_a_root_without_premarket_bars_is_written_without_pmkh_pmkl_and_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    (tmp_path / "fetched" / DAY.isoformat() / "bars" / "SPY.jsonl").unlink()
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 0 and "premarket_missing=1" in out
    doc = json.loads((tmp_path / "marks" / f"{DAY.isoformat()}.json").read_text())
    assert {m["name"] for m in doc["SPY"]} == set(sc.cfg()["levels"]["names"])


def test_overrides_for_the_three_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    fetched = tmp_path / "fetched" / DAY.isoformat()
    out_file = tmp_path / "elsewhere" / "m.json"
    code, _ = _run(
        tmp_path / "nowhere",
        "--daily",
        str(fetched / "daily"),
        "--minutes",
        str(fetched / "bars"),
        "--out",
        str(out_file),
        capsys=capsys,
    )
    assert code == 0 and out_file.is_file()


def test_usage_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert rm.main(["--session", "2026-11-26", "--raw", str(tmp_path)]) == 2  # Thanksgiving: not a session
    assert rm.main(["--raw", str(tmp_path)]) == 2
    (tmp_path / "bad.yaml").write_text("not: [a config")
    assert rm.main(["--session", DAY.isoformat(), "--raw", str(tmp_path), "--config", str(tmp_path / "bad.yaml")]) == 2
    (tmp_path / "fetched" / DAY.isoformat() / "daily").mkdir(parents=True)
    capsys.readouterr()
    code, out = _run(tmp_path, capsys=capsys)
    assert code == 1 and out.strip() == "roots=0"


def test_the_helper_imports_no_network_module_and_reads_no_environment() -> None:
    tree = ast.parse((sc.ROOT / "scripts" / "replay_marks.py").read_text())
    mods: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert mods & {"socket", "httpx", "requests", "urllib", "http", "subprocess", "os", "yaml"} == set()
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
        n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
    }
    assert names & {"environ", "getenv", "now", "today", "urlopen"} == set()


def test_the_helper_runs_as_a_command_without_pythonpath(tmp_path: Path) -> None:
    """The shared venv does not hold this package: the script puts `src` on the path itself."""
    _write_raw(tmp_path, DAY, {"SPY": "pages"})
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(sc.ROOT / "scripts" / "replay_marks.py"),
            "--session",
            DAY.isoformat(),
            "--raw",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "marks" / f"{DAY.isoformat()}.json").is_file()
