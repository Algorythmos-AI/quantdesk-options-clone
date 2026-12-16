"""Build the marks file of one golden-replay session from bars the owner fetched. Read-only; prints counts only.

    python scripts/replay_marks.py --session YYYY-MM-DD --raw <restored> [--names ROOT ...] [--config PATH]
                                   [--daily DIR] [--minutes DIR] [--out FILE]

Production never persisted the clone's level marks (only the pre-market high and low, in the journal's `premarket`
row), so the replay plan's `marks` are rebuilt here with the engine's own level code (`levels.levels_for`,
`session.marks`) and the level names and `strong` set of config/options_clone.yaml, exactly as the runner's `prepare`
builds them from daily bars. quantdesk-research's converter (`scripts/extract_replay_inputs.py`) reads the file this
writes and refuses a session whose PMKH or PMKL differs from the recorded pre-market high and low by more than 1e-4.

Arguments
  --session   the session date, New York.
  --raw       the restored folder the converter reads (docs/replay-extraction.md in quantdesk-research). Inputs and
              output live under it unless overridden:
                fetched/<date>/daily/<ROOT>.json|.jsonl   daily bars of the prior sessions. Fetch them as production
                                                          loaded them: 1Day bars, adjustment=split, from 420 calendar
                                                          days before the session to the day before it. Fewer days
                                                          change MA200, the 52-week range and the supply/demand zones,
                                                          and with them which marks are strong, so a file whose first
                                                          bar is later than production's window is refused.
                fetched/<date>/bars/<ROOT>.json|.jsonl    the session's 1-minute bars (the converter's own file; its
                                                          04:00 to 09:30 New York rows give the pre-market high and low).
                marks/<date>.json                         the output: {root: [{"name", "price", "strong"}]}, marks
                                                          sorted by price as the engine holds them.
  --names     the roots to mark: the names whose `level_source` in production's `names` row is `tape` (production built
              their levels from daily bars itself); names read from the edition are marked by the converter from the
              session's edition copy and need no file here. A session with an edition name and no usable copy is refused
              by the converter (`edition_missing`, `edition_after_arm`): QD-DEC-0003 declares no fallback to this helper.
              Default: every root with a daily file.
              A name listed less than 420 calendar days before the session can never satisfy the history check and is
              refused: its production marks rested on a shorter history and are not rebuilt here.
  --config    the engine configuration (default: the package's config/options_clone.yaml).
  --daily, --minutes, --out   override the three paths above.

File shapes: a vendor data answer (`{"bars": {SYM: [{t,o,h,l,c,v}]}}` or `{"bars": [...]}`), a JSON list of such pages,
a bare JSON list of rows, or `.jsonl` with one row a line.

Exit codes: 0 the file is written for every root; 1 a root could not be marked (nothing is written); 2 usage. A root
without a pre-market bar is written without PMKH and PMKL, as production left it, and counted (`premarket_missing`).
No credential, environment variable or network is touched.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quantdesk_options_clone import levels as lv  # noqa: E402
from quantdesk_options_clone import session  # noqa: E402
from quantdesk_options_clone.config import ConfigFileError, load_config  # noqa: E402
from quantdesk_options_clone.intraday import daily_raw  # noqa: E402
from quantdesk_options_clone.paths import CONFIG_DIR  # noqa: E402

DAILY_CALENDAR_DAYS = 420  # the runner's `prepare`: daily bars from this many calendar days before the session
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2


@dataclass
class RootResult:
    root: str
    marks: list[dict[str, Any]] = field(default_factory=list)
    daily_bars: int = 0
    premarket_minutes: int = 0
    premarket_found: bool = False
    problems: dict[str, int] = field(default_factory=dict)  # a code, and how many of it

    def problem(self, code: str, n: int = 1) -> None:
        self.problems[code] = self.problems.get(code, 0) + n


# ---- the fetched files ----------------------------------------------------------------------------------------------
def vendor_rows(doc: Any, symbol: str) -> list[dict[str, Any]]:
    """The rows of one symbol from a vendor bars answer, whichever shape the endpoint used."""
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)]
    if not isinstance(doc, dict):
        return []
    body = doc.get("bars")
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    if isinstance(body, dict):
        rows = body.get(symbol)
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return []


def read_rows(path: Path, symbol: str) -> list[dict[str, Any]] | None:
    """Every row of one fetched file (pages concatenated), or None when the file cannot be read."""
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".jsonl":
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            return [r for r in rows if isinstance(r, dict)]
        doc = json.loads(text)
    except (OSError, ValueError):
        return None
    pages = doc if isinstance(doc, list) and doc and all(isinstance(x, dict) and "bars" in x for x in doc) else [doc]
    out: list[dict[str, Any]] = []
    for page in pages:
        out += vendor_rows(page, symbol)
    return out


def symbol_file(folder: Path, root: str) -> Path | None:
    for suffix in (".json", ".jsonl"):
        p = folder / f"{root}{suffix}"
        if p.is_file():
            return p
    return None


def roots_in(folder: Path) -> list[str]:
    if not folder.is_dir():
        return []
    return sorted({p.stem for p in folder.iterdir() if p.suffix in (".json", ".jsonl") and p.stem.isupper()})


# ---- the marks ------------------------------------------------------------------------------------------------------
def history_window(day: dt.date) -> tuple[str, str]:
    """The first session production's daily request covered, and the last: the runner asks from 420 calendar days
    before the session to the day before it."""
    since = (day - dt.timedelta(days=DAILY_CALENDAR_DAYS)).isoformat()
    first = since if lv.is_session(since) else lv.next_session(since)
    return first, lv.prev_session(day.isoformat())


def mark_root(
    root: str,
    daily_rows: Sequence[dict[str, Any]],
    minute_rows: Sequence[dict[str, Any]] | None,
    day: dt.date,
    cfg: dict[str, Any],
) -> RootResult:
    """One root's marks, by the runner's own chain: `daily_raw`, `load_ibkr`, `levels_for`, `premarket_range`, `marks`."""
    res = RootResult(root)
    first, last = history_window(day)
    try:
        raw = daily_raw(daily_rows)
        kept = [i for i, d in enumerate(raw["time"]) if d < day.isoformat()]
        raw = {k: [v[i] for i in kept] for k, v in raw.items()}
        loaded = lv.load_ibkr(raw, since=first)
    except (ValueError, TypeError, KeyError):  # what the runner's `prepare` catches for one name: an unreadable row
        res.problem("daily_rows_malformed")
        return res
    res.daily_bars = len(loaded.bars)
    if loaded.problems:
        res.problem("daily_bars_problems", len(loaded.problems))
        return res
    if not loaded.bars:
        res.problem("daily_bars_missing")
        return res
    if loaded.bars[0].d != first:
        res.problem("daily_history_short")  # a shorter history moves MA200, the 52-week range and the zones
    if loaded.bars[-1].d != last:
        res.problem("daily_bars_stale")
    if res.problems:
        return res
    try:
        levels = lv.levels_for(loaded.bars, day.isoformat())
    except ValueError:
        res.problem("levels_unavailable")
        return res
    pm: tuple[float, float] | None = None
    if cfg["levels"].get("premarket"):
        rows = list(minute_rows or [])
        res.premarket_minutes = len(rows)
        pm = session.premarket_range(rows, day)
        res.premarket_found = pm is not None
        if pm is None:
            res.problem("premarket_missing")  # counted, not refused: production left such a name without PMKH/PMKL
    marks = session.marks(levels, cfg["levels"]["names"], cfg["levels"]["strong"], pm)
    res.marks = [{"name": m.name, "price": m.price, "strong": m.strong} for m in marks]
    return res


REFUSALS = frozenset(
    {
        "daily_rows_malformed",
        "daily_bars_problems",
        "daily_bars_missing",
        "daily_history_short",
        "daily_bars_stale",
        "levels_unavailable",
    }
)


def build(
    day: dt.date, roots: Sequence[str], daily_dir: Path, minutes_dir: Path, cfg: dict[str, Any]
) -> tuple[dict[str, list[dict[str, Any]]], list[RootResult]]:
    results: list[RootResult] = []
    for root in roots:
        dpath = symbol_file(daily_dir, root)
        daily = read_rows(dpath, root) if dpath is not None else None
        if daily is None:
            r = RootResult(root)
            r.problem("daily_file_missing" if dpath is None else "daily_file_unreadable")
            results.append(r)
            continue
        mpath = symbol_file(minutes_dir, root)
        minutes = read_rows(mpath, root) if mpath is not None else None
        results.append(mark_root(root, daily, minutes, day, cfg))
    marks = {r.root: r.marks for r in results if r.marks and not (set(r.problems) & REFUSALS)}
    return marks, results


def report(results: Sequence[RootResult]) -> None:
    for r in results:
        line = f"root={r.root} daily_bars={r.daily_bars} premarket_minutes={r.premarket_minutes} marks={len(r.marks)}"
        for code, n in sorted(r.problems.items()):
            line += f" {code}={n}"
        print(line)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="replay_marks", description="marks/<date>.json for one replay session")
    ap.add_argument("--session", type=dt.date.fromisoformat, required=True)
    ap.add_argument("--raw", type=Path, required=True)
    ap.add_argument("--names", nargs="*", default=None)
    ap.add_argument("--config", type=Path, default=CONFIG_DIR / "options_clone.yaml")
    ap.add_argument("--daily", type=Path)
    ap.add_argument("--minutes", type=Path)
    ap.add_argument("--out", type=Path)
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return EXIT_USAGE if e.code else EXIT_OK
    day: dt.date = a.session
    if not lv.is_session(day.isoformat()):
        print("session=not_a_session")
        return EXIT_USAGE
    try:
        cfg = load_config(a.config)
    except ConfigFileError as e:
        print(f"config={','.join(e.codes)}")
        return EXIT_USAGE
    fetched = a.raw / "fetched" / day.isoformat()
    daily_dir: Path = a.daily or fetched / "daily"
    minutes_dir: Path = a.minutes or fetched / "bars"
    out: Path = a.out or a.raw / "marks" / f"{day.isoformat()}.json"
    roots = [str(r).upper() for r in a.names] if a.names else roots_in(daily_dir)
    if not roots:
        print("roots=0")
        return EXIT_REFUSED
    marks, results = build(day, roots, daily_dir, minutes_dir, cfg)
    report(results)
    refused = [r.root for r in results if r.root not in marks]
    if refused:
        print(f"roots={len(roots)} refused={len(refused)} written=0")
        return EXIT_REFUSED
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(marks, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"roots={len(roots)} marks={sum(len(v) for v in marks.values())} written=1 path={out}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
