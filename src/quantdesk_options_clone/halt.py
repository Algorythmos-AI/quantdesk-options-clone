"""A name's halt state, as market-data reports it. Pure data: the decision function reads it, nothing here reads the world."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True)
class HaltState:
    halted: bool
    halted_at: dt.datetime | None = None
    resumed_at: dt.datetime | None = None
