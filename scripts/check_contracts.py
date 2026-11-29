"""Fail on contract drift: the vendored bundle against its lock, and against the pinned quantdesk-core.

1. every file in `contracts/` matches `contracts/contracts.lock.json` (scripts/contracts_hash.py, copied from core);
2. the lock's bundle digest is the one the installed quantdesk-core reports for its own bundle;
3. `core.pin` is a full commit id and `requirements-core.txt` pins that same commit.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import contracts_hash  # noqa: E402


def problems(root: Path = ROOT) -> list[str]:
    out = [f"contracts: {p}" for p in contracts_hash.drift(root / "contracts")]
    pin = (root / "core.pin").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", pin):
        out.append("core.pin is not a full commit id")
    reqs = (root / "requirements-core.txt").read_text(encoding="utf-8")
    if f"@{pin}" not in reqs:
        out.append("requirements-core.txt does not pin core.pin")
    try:
        from quantdesk_core import contracts as core_contracts

        installed = core_contracts.assert_lock()
        mine = json.loads((root / "contracts" / "contracts.lock.json").read_text(encoding="utf-8"))["bundle_sha256"]
        if installed != mine:
            out.append("the installed quantdesk-core carries another contract bundle than contracts/")
    except Exception as e:
        out.append(f"quantdesk-core contracts not checkable ({e.__class__.__name__})")
    return out


def main() -> int:
    found = problems()
    for p in found:
        print(p)
    print(f"contracts: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
