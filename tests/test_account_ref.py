"""The account label comes from the owner's file `<data>/owner/account.yaml`, never from the baked configuration.

The gateway refuses an intent whose `account_ref` is not its own (`ACCOUNT_REF_MISMATCH`), so a label baked into the
image would make every intent of a session on another account a refusal. The file is required: missing, unreadable,
malformed, or a label that is not core's `account_ref` shape refuses the session, with a code and a page.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr
from quantdesk_core import alerts as core_alerts
from quantdesk_core import contracts

from quantdesk_options_clone import config as config_mod
from quantdesk_options_clone import session_job
from quantdesk_options_clone.config import ConfigFileError, read_account_ref, validate
from quantdesk_options_clone.journal import Journal
from tests import doubles as d
from tests import scenario as sc


def owner_file(data: Path, text: str) -> Path:
    p = data / "owner" / "account.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_the_baked_config_holds_no_account_ref_and_refuses_one() -> None:
    raw = yaml.safe_load((sc.ROOT / "config" / "options_clone.yaml").read_text())
    assert "account_ref" not in raw["gateway"]
    validate(raw)  # the shipped file is valid without it
    raw["gateway"]["account_ref"] = "live-main"
    with pytest.raises(ConfigFileError) as e:
        validate(raw)
    assert e.value.codes == ("CONFIG_FORBIDDEN_KEY",)


def test_the_account_ref_pattern_is_cores() -> None:
    assert config_mod.ACCOUNT_REF_PATTERN == contracts.schema("intent")["$defs"]["account_ref"]["pattern"]


@pytest.mark.parametrize(
    "text",
    ['account_ref: "x-ab"\n', "account_ref: x-ab\n", '{"account_ref": "x-ab"}\n'],
)
def test_the_owner_file_gives_the_account_ref(tmp_path: Path, text: str) -> None:
    owner_file(tmp_path, text.replace("x-ab", "paper-main"))
    assert read_account_ref(tmp_path) == "paper-main"


def test_a_missing_owner_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileError) as e:
        read_account_ref(tmp_path)
    assert e.value.codes == ("ACCOUNT_FILE_MISSING",)


def test_an_unreadable_owner_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "owner" / "account.yaml").mkdir(parents=True)  # a folder where the file should be
    with pytest.raises(ConfigFileError) as e:
        read_account_ref(tmp_path)
    assert e.value.codes == ("ACCOUNT_FILE_UNREADABLE",)
    owner_file(tmp_path / "b", "")
    (tmp_path / "b" / "owner" / "account.yaml").write_bytes(b"account_ref: \xff\xfe\n")
    with pytest.raises(ConfigFileError) as e:
        read_account_ref(tmp_path / "b")
    assert e.value.codes == ("ACCOUNT_FILE_UNREADABLE",)


@pytest.mark.parametrize(
    "text",
    [
        "",  # empty: no mapping
        "{account_ref: [",  # not YAML
        "- account_ref: paper-main\n",  # a list
        "paper-main\n",  # a bare word
        "ref: paper-main\n",  # the wrong key
        "account_ref: paper-main\nenv: paper\n",  # a second key
        "account_ref: paper-main\naccount_ref: live-main\n",  # the key twice (YAML keeps the last one silently)
    ],
)
def test_a_malformed_owner_file_is_refused(tmp_path: Path, text: str) -> None:
    owner_file(tmp_path, text)
    with pytest.raises(ConfigFileError) as e:
        read_account_ref(tmp_path)
    assert e.value.codes == ("ACCOUNT_FILE_MALFORMED",)


@pytest.mark.parametrize(
    "value",
    [
        '"acct-56789"',  # a run of four digits: shaped like an account number
        "56789012",  # a number, not a label
        '"Paper-main"',  # upper case
        '"9-main"',  # a leading digit
        '"p"',  # too short
        '"p' + "a" * 32 + '"',  # too long (33)
        '"paper_main"',  # an underscore
        '"paper main"',  # a space
        '"paper-main\\n"',  # a trailing newline
        '""',
        "null",
        "true",
        "[paper-main]",
    ],
)
def test_a_ref_that_is_not_cores_shape_is_refused_and_never_echoed(tmp_path: Path, value: str) -> None:
    owner_file(tmp_path, f"account_ref: {value}\n")
    with pytest.raises(ConfigFileError) as e:
        read_account_ref(tmp_path)
    assert e.value.codes == ("ACCOUNT_REF_INVALID",)
    assert "5678" not in str(e.value) and "aaaa" not in str(e.value)


def test_the_longest_and_shortest_refs_are_taken(tmp_path: Path) -> None:
    for ref in ("pa", "p" + "a" * 31, "a-1-2-3"):
        owner_file(tmp_path, f"account_ref: {ref}\n")
        assert read_account_ref(tmp_path) == ref


class _Pager:
    def __init__(self, *_a: Any, **_k: Any) -> None:
        self.fired: list[tuple[str, str, str, int]] = []
        self.closed = False
        _Pager.last = self

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> None:
        self.fired.append((key, title, message, priority))

    def close(self) -> None:
        self.closed = True

    last: _Pager


class _Started(Exception):
    pass


def _session(monkeypatch: pytest.MonkeyPatch, data: Path) -> dict[str, Any]:
    """`session_job.run` up to the runner: the key, the pager and market-data are doubles; the runner records its
    configuration and stops the job."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(session_job, "read_key", lambda: SecretStr("k"))
    monkeypatch.setattr(core_alerts, "Pager", _Pager)
    monkeypatch.setattr(core_alerts.Alerts, "for_relay", staticmethod(lambda *a, **k: None))

    class Data:
        def __init__(self, *_a: Any) -> None:
            pass

        def calendar(self) -> tuple[Any, None]:
            return d.calendar(d.DAY), None

    def runner(_day: Any, cfg: dict[str, Any], *_a: Any) -> None:
        seen["cfg"] = cfg
        raise _Started

    monkeypatch.setattr(session_job, "HttpMarketData", Data)
    monkeypatch.setattr(session_job, "Runner", runner)
    Journal(data / "journal" / "options_clone.jsonl").init()
    return seen


def _run(data: Path) -> int:
    return session_job.run(
        sc.ROOT / "config" / "options_clone.yaml", sc.ROOT / "config" / "risk.yaml", data, sc.ROOT / "config", day=d.DAY
    )


def _events(data: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (data / "journal" / "options_clone.jsonl").read_text().splitlines()]


def test_the_session_trades_under_the_owner_files_account_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _session(monkeypatch, tmp_path)
    owner_file(tmp_path, "account_ref: paper-main\n")
    with pytest.raises(_Started):
        _run(tmp_path)
    assert seen["cfg"]["gateway"]["account_ref"] == "paper-main"
    assert _Pager.last.fired == []


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (None, "ACCOUNT_FILE_MISSING"),
        ("[]\n", "ACCOUNT_FILE_MALFORMED"),
        ("account_ref: acct-56789\n", "ACCOUNT_REF_INVALID"),
    ],
)
def test_a_session_without_a_valid_owner_file_refuses_to_start_and_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str | None, code: str
) -> None:
    seen = _session(monkeypatch, tmp_path)
    if text is not None:
        owner_file(tmp_path, text)
    assert _run(tmp_path) == 2
    assert "cfg" not in seen  # the runner never started
    p = _Pager.last
    assert [(k, prio) for k, _, _, prio in p.fired] == [(f"options-clone-account-{d.DAY.isoformat()}", 5)] and p.closed
    refused = [e for e in _events(tmp_path) if e["event"] == "account_not_configured"]
    assert [e["codes"] for e in refused] == [[code]]
    out = capsys.readouterr().out
    assert code in out and "5678" not in out and all("5678" not in m for f in p.fired for m in f[:3])


def test_a_lost_page_about_the_account_file_is_journaled_and_the_job_still_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No owner's file, and its page is lost: core's pager raises at the close (QD-DEC-0004). The job journals
    `page_lost` and exits with its own code, never a traceback."""
    _session(monkeypatch, tmp_path)

    def lost(_self: _Pager) -> None:
        raise core_alerts.PageLostError

    monkeypatch.setattr(_Pager, "close", lost)
    assert _run(tmp_path) == 2
    assert [e["event"] for e in _events(tmp_path)][-2:] == ["account_not_configured", "page_lost"]
