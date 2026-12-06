"""The review never tracebacks on bad evidence: it says why, writes the file and exits non-zero."""

from __future__ import annotations

import json
from pathlib import Path

from quantdesk_options_clone import review
from quantdesk_options_clone.journal import Journal
from tests import scenario as sc


def _day(tmp: Path) -> Path:
    return tmp / "review" / f"{sc.DAY.isoformat()}.json"


def test_a_missing_journal_is_journal_missing_and_exit_one(tmp_path: Path) -> None:
    assert review.main(tmp_path, sc.DAY) == 1
    doc = json.loads(_day(tmp_path).read_text())
    assert doc["chain_ok"] is False and doc["reason"] == "journal_missing" and doc["trades"] == 0


def test_a_torn_journal_is_journal_torn_and_exit_one(tmp_path: Path) -> None:
    j = Journal(tmp_path / "journal" / "options_clone.jsonl")
    j.init()
    j.write("armed")
    with j.path.open("ab") as fh:
        fh.write(b'{"torn')
    assert review.main(tmp_path, sc.DAY) == 1
    doc = json.loads(_day(tmp_path).read_text())
    assert doc["chain_ok"] is False and doc["reason"] == "journal_torn"


def test_a_reordered_or_empty_journal_is_reported_not_raised(tmp_path: Path) -> None:
    j = Journal(tmp_path / "journal" / "options_clone.jsonl")
    j.init()
    j.write("armed")
    a, b = j.path.read_text().splitlines()
    j.path.write_text(b + "\n" + a + "\n")
    assert review.build(j.path, sc.DAY)["reason"] == "journal_broken"
    j.path.write_bytes(b"")
    assert review.build(j.path, sc.DAY)["chain_ok"] is False


def test_an_intact_journal_reviews_clean(tmp_path: Path) -> None:
    j = Journal(tmp_path / "journal" / "options_clone.jsonl")
    j.init()
    j.write("trade_closed", trade_id=f"{sc.DAY.isoformat()}-O-1", counts=True, pnl=-5.0, exit_reason="premium")
    assert review.main(tmp_path, sc.DAY) == 0
    doc = json.loads(_day(tmp_path).read_text())
    assert doc["chain_ok"] is True and doc["reason"] is None and doc["trades"] == 1 and doc["losses"] == 1
