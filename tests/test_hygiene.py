"""Repository rules from the brief, held as tests: no attribution, no test doubles in src, no credential names, no
network library outside the three client modules, no record ids copied from the paper desk."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".venv",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".hypothesis",
    "__pycache__",
    "dist",
    "build",
}
ATTRIBUTION = re.compile(
    r"(?i)co-?author[e]d-?by|generated [w]ith|\b[c]laude\b|\b[a]nthropic\b|\bcopilot\b|\bchat[g]pt\b"
)
DOUBLES = re.compile(r"(?i)fake|stub|shadow|sim")
FORBIDDEN_SOURCE = re.compile(
    r"(?i)dry[_-]?run|fixture|simulat|paper[_-]?(mode|profile)|load_dotenv|dotenv|os\.environ|getenv|APCA_|/run/secrets|MODE\b.*paper"
)
RECORD_IDS = re.compile(r"(?<![A-Za-z0-9-])(DEC|EXP|HYP|LL)-\d{4}")
NETWORK = re.compile(
    r"^\s*(import|from)\s+(socket|requests|urllib|http|httpx|aiohttp|websockets?|ssl|ftplib|smtplib)\b", re.M
)
CLIENTS = {"intents.py", "marketdata.py", "apiclient.py"}


def files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and not (SKIP_DIRS & set(p.relative_to(root).parts))]


def test_d016_no_attribution_or_ai_tool_mention_in_any_file(repo_root: Path) -> None:
    bad = []
    for p in files(repo_root):
        if p.relative_to(repo_root).parts[0] == "contracts":
            continue  # vendored from quantdesk-core byte for byte and hash-locked; its content is core's to review
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if ATTRIBUTION.search(text):
            bad.append(str(p.relative_to(repo_root)))
    assert bad == []


def test_d016_no_attribution_in_commit_messages(repo_root: Path) -> None:
    out = subprocess.run(
        ["git", "log", "--format=%B%an <%ae>", "origin/integration..HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        return
    assert ATTRIBUTION.search(out.stdout) is None


def test_no_module_in_src_is_named_like_a_test_double(repo_root: Path) -> None:
    names = [p.name for p in (repo_root / "src").rglob("*") if p.suffix in ("", ".py") and DOUBLES.search(p.stem)]
    assert names == []


def test_src_has_no_dry_run_flag_fixture_switch_env_loading_or_credential_name(repo_root: Path) -> None:
    bad = [p.name for p in (repo_root / "src").rglob("*.py") if FORBIDDEN_SOURCE.search(p.read_text(encoding="utf-8"))]
    assert bad == []


def test_src_imports_a_network_library_only_in_the_three_client_modules(repo_root: Path) -> None:
    bad = [
        p.name
        for p in (repo_root / "src").rglob("*.py")
        if p.name not in CLIENTS and NETWORK.search(p.read_text(encoding="utf-8"))
    ]
    assert bad == []


def test_no_record_id_of_the_paper_desk_in_the_source_or_config(repo_root: Path) -> None:
    bad = []
    for sub in ("src", "config"):
        for p in (repo_root / sub).rglob("*"):
            if p.is_file() and p.suffix != ".pyc" and RECORD_IDS.search(p.read_text(encoding="utf-8")):
                bad.append(str(p.relative_to(repo_root)))
    assert bad == []


def _listed_sources(repo_root: Path) -> set[str]:
    lines = (repo_root / "config" / "PORTED.txt").read_text(encoding="utf-8").splitlines()
    return {m.group(1) for line in lines if (m := re.fullmatch(r"source ([0-9a-f]{8}) \d{4}-\d{2}-\d{2}: .+", line))}


def test_ported_txt_lists_the_base_of_the_port(repo_root: Path) -> None:
    assert "96b66c09" in _listed_sources(repo_root)


def test_every_ported_file_carries_the_header_naming_a_listed_lab_commit(repo_root: Path) -> None:
    head = re.compile(r"# Ported from trading-lab-research@([0-9a-f]{8}) (src|config|tests)/\S+[^;]*; changes: .+")
    sources = _listed_sources(repo_root)
    ported = [p for p in (repo_root / "src").rglob("*.py") if "Ported from" in p.read_text(encoding="utf-8")]
    assert ported
    for p in ported:
        m = head.fullmatch(p.read_text(encoding="utf-8").splitlines()[0])
        assert m, p.name
        assert m.group(1) in sources, f"{p.name} names {m.group(1)}, which config/PORTED.txt does not list"


def test_src_never_names_a_feed_or_a_broker_host(repo_root: Path) -> None:
    for p in (repo_root / "src").rglob("*.py"):
        if p.name in ("config.py", "marketdata.py"):
            continue  # they name the key and the stamp they refuse (tests/test_clients.py: no request carries a feed)
        text = p.read_text(encoding="utf-8")
        assert not re.search(
            r"""feed=|["']feed["']\s*:\s*["']|alpaca\.markets|paper-api|\biex\b|indicative""", text, re.I
        ), p.name


def test_the_jobs_file_has_infras_strict_shape_and_the_registered_times(repo_root: Path) -> None:
    import yaml

    doc = yaml.safe_load((repo_root / "jobs.yaml").read_text())
    assert set(doc) == {"jobs"}
    for j in doc["jobs"]:
        assert set(j) == {"name", "calendar", "project", "service", "timeout_s", "memory_max", "args"}
        assert j["service"] == "job" and j["project"] == "options-clone" and isinstance(j["timeout_s"], int)
        assert "America" not in j["calendar"] and re.fullmatch(r"\d+[MG]", j["memory_max"])
    assert {j["name"]: j["calendar"] for j in doc["jobs"]} == {
        "radar-select": "Mon..Fri *-*-* 06:45:00",
        "pipeline-check-pre-open": "Mon..Fri *-*-* 08:55:00",
        "session": "Mon..Fri *-*-* 09:00:00",
        "review": "Mon..Fri *-*-* 16:30:00",
        "pipeline-check-after-close": "Mon..Fri *-*-* 18:30:00",
    }
