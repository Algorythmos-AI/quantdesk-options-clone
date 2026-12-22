"""The pipeline check's page names the families that failed, and core's scrubber lets those names through.

A page leaves the host through core's `Alerts`, which scrubs every message. Core 0.3.1 read a family name
(`data.reachable`) as a host name and sent `(host): 1 failed`: a page that said how many checks failed, not which. Core
0.4.0 knows the families (`sanitise.DATA_FAMILIES`). These tests fail if the pin goes back, or if this engine gains a
family core does not know.
"""

from __future__ import annotations

from quantdesk_core import sanitise

from quantdesk_options_clone import pipeline_check as pc

EVERY_FAMILY = tuple(dict.fromkeys((*pc.FAMILIES, *pc.CALENDAR_FAMILIES)))


def test_core_knows_every_family_this_engine_pages() -> None:
    assert set(EVERY_FAMILY) <= sanitise.DATA_FAMILIES


def test_the_page_text_passes_the_scrubber_unchanged() -> None:
    checks = [pc.Check(f"{fam}.SPY", "fail", False, "x") for fam in EVERY_FAMILY]
    title, message = pc.alert_text("pre-open", "2026-12-23", checks)
    assert sanitise.scrub(title) == title
    assert sanitise.scrub(message) == message
    for fam in EVERY_FAMILY:
        assert f"{fam}: 1 failed" in message
    assert "(host)" not in sanitise.scrub(message)
    assert "SPY" not in message
