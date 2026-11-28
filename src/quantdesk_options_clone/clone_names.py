# Ported from trading-lab-research@96b66c09 src/wt/options/clone_names.py; changes: package renamed, record ids removed; the desk file is read from a path the caller passes
"""The focus names the options clone may take: the desk's names only.

The clone trades the desk's list. After the Radar → Options switch the published focus may hold a
name the desk does not; this module leaves such a name out before `quantdesk_options_clone.session.names` ranks and caps the focus,
for the clone's runner and the pipeline check's copy of its choice alike. It lives apart from `quantdesk_options_clone.session`,
which  replay pins byte for byte (scripts/exp0037_replay.py ENGINE_FILES).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import yaml


def desk_names(desk_cfg: Any) -> list[str]:
    """The desk's names from `config/options_desk.yaml`'s parsed content, upper-cased, in order, no repeats; empty
    when it holds no readable list (then no focus name is taken)."""
    raw = desk_cfg.get("names") if isinstance(desk_cfg, Mapping) else None
    return list(dict.fromkeys(str(x).upper() for x in raw if isinstance(x, str))) if isinstance(raw, list) else []


def read_desk(path: Path) -> list[str]:
    """The desk's names from the config file at `path`; empty when it cannot be read (then no focus name is taken)."""
    try:
        return desk_names(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError):
        return []


def on_desk(focus: Mapping[str, Any] | None, desk: Collection[str]) -> tuple[Mapping[str, Any] | None, list[str]]:
    """(the focus block with only the desk's names, the names left out in rank order). Items keep their own rank,
    so `session.names` orders what is left as before; a block with nothing left has no items (its fallback)."""
    if not isinstance(focus, Mapping) or not isinstance(focus.get("items"), list):
        return focus, []
    allowed = {str(x).upper() for x in desk}
    items = [i for i in focus["items"] if isinstance(i, Mapping)]
    keep = [i for i in items if isinstance(i.get("symbol"), str) and i["symbol"].upper() in allowed]
    out = [i for i in items if isinstance(i.get("symbol"), str) and i["symbol"].upper() not in allowed]
    out.sort(key=lambda i: int(i.get("rank") or 99))
    return {**focus, "items": keep}, list(dict.fromkeys(str(i["symbol"]).upper() for i in out))
