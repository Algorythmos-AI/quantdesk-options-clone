"""Pages after a restart: today's entry and exit pages that were never raised are sent once (a second restart sends
nothing, a page already raised is never raised again); problem keys carry the session date and exit-failed is keyed per
trade; and no page text the engine can produce carries a symbol, a price or an account number."""

from __future__ import annotations

import ast
import datetime as dt
import itertools
from pathlib import Path
from typing import Any

import pytest
from quantdesk_core import ledger
from quantdesk_core.alerts import KEY_MAX
from quantdesk_core.sanitise import is_page_safe, scrub

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import runner as runner_mod
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import KINDS as LATCH_KINDS
from quantdesk_options_clone.plan import OptionPlan
from quantdesk_options_clone.regime import NEW_YORK
from tests import doubles as d
from tests import scenario as sc
from tests.rig import Rig

SRC = Path(__file__).resolve().parents[1] / "src" / "quantdesk_options_clone"
SESSION = d.DAY.isoformat()
API_KEY_MAX = 64  # quantdesk-api alerts_relay: `scrub(req.key)[:64]`
PLANTED = (sc.OCC, "SPY", "1.52", "0.88", "1.10", "123456789")  # contract, root, prices, an account-like number


def restart(tmp_path: Path, before: Rig, hhmm: str = "11:00") -> Rig:
    """A new process over the same state folder and journal, talking to the same gateway."""
    g = Rig(tmp_path, hhmm)
    g.gw = before.gw
    g.r.gateway = before.gw
    g.r.book.g = before.gw
    g.gw.now = g.clock.t
    return g


def pages_of(g: Rig, kind: str, p: OptionPlan) -> list[tuple[str, str, str, int]]:
    return [x for x in g.pages.texts if x[0] == f"options-clone-{kind}-{runner_mod.trade_key(p.trade_id)}"]


def page_rows(g: Rig) -> list[dict[str, Any]]:
    """The journal's rows for entry and exit pages."""
    return [x for x in ledger.read(g.journal.path) if x["event"] == "page" and x["key"].startswith(("entry-", "exit-"))]


def saved_open(g: Rig, fill: float = 1.52) -> OptionPlan:
    p = g.open_plan(fill=fill)
    g.r.store.save(p)
    return p


def saved_entering(g: Rig) -> OptionPlan:
    """A plan whose entry was sent and not yet seen filled, as the store holds it."""
    p = g.open_plan()
    p.state, p.fill, p.filled_at, p.own_qty, p.best_bid, p.worst_bid = "entering", None, "", 0, None, None
    g.gw.statuses.pop(p.entry_id)
    g.gw.positions = []
    g.r.store.save(p)
    return p


def wire(key: str) -> str:
    """The key the api dedupes on: core's relay client sends `scrub(key)[:KEY_MAX]`; quantdesk-api's alerts_relay
    scrubs it again, keeps 64 characters and prefixes `engine:` before its once-per-key-per-day rule."""
    return "engine:" + (scrub(scrub(key)[:KEY_MAX])[:API_KEY_MAX] or "page")


def assert_clean(text: str) -> None:
    for x in PLANTED:
        assert x not in text, (x, text)


# ---- the catch-up -------------------------------------------------------------------------------------------------
def test_a_fill_whose_page_was_never_raised_is_paged_once_after_a_restart_and_never_again(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = saved_open(g)  # the fill is on the plan; the process stopped before its page
    g2 = restart(tmp_path, g)
    g2.r.arm()
    ((key, title, msg, prio),) = pages_of(g2, "entry", p)
    assert title == "Options clone entered" and prio == 3
    assert "at 10:58 ET" in msg and msg.endswith(runner_mod.LATE)  # when it filled, and that the page is late
    assert is_page_safe(title) and is_page_safe(msg)
    assert_clean(key + title + msg)
    assert [(r["key"], r["late"]) for r in page_rows(g2)] == [(f"entry-{p.trade_id}", True)]
    g3 = restart(tmp_path, g2, "11:30")  # a second restart
    g3.r.arm()
    assert pages_of(g3, "entry", p) == [] and len(page_rows(g3)) == 1


def test_a_page_raised_before_the_restart_is_not_raised_again(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.minute_rows("11:00")
    p = saved_open(g)
    g.r.on_fill(p)  # the live entry page
    g.quote(0.9)
    g.r.step()  # the premium stop sends the exit
    g.gw.statuses[p.exit_ids[-1]] = it.IntentStatus(p.exit_ids[-1], "filled", 1, 0.88, g.clock.t.isoformat())
    g.clock.advance(10)
    g.sync()
    g.r.step()  # the exit fills: booked, and the live exit page
    assert p.state == "closed" and len(pages_of(g, "entry", p)) == 1 and len(pages_of(g, "exit", p)) == 1
    g2 = restart(tmp_path, g, "11:05")
    g2.r.arm()
    assert pages_of(g2, "entry", p) == [] and pages_of(g2, "exit", p) == []
    assert [r["key"] for r in page_rows(g2)] == [f"entry-{p.trade_id}", f"exit-{p.trade_id}"]


def test_a_close_found_by_the_reconcile_at_arm_is_booked_and_paged_once(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = saved_open(g)
    g.r.on_fill(p)  # the entry was paged; the engine then stopped, and the resting stop filled while it was down
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id,
        "filled",
        1,
        1.52,
        p.filled_at,
        "",
        it.ProtectionView("filled", 1, 1.10, sc.at("10:59", 30).isoformat()),
    )
    g.gw.positions = []
    g2 = restart(tmp_path, g, "11:05")
    g2.r.arm()
    booked = [x for x in ledger.read(g2.journal.path) if x["event"] == "trade_closed"]
    assert [b["trade_id"] for b in booked] == [p.trade_id]
    assert pages_of(g2, "entry", p) == []
    ((key, title, msg, _),) = pages_of(g2, "exit", p)
    assert title == "Options clone exited" and "at 10:59 ET" in msg and "% on premium" in msg
    assert is_page_safe(msg) and msg.endswith(runner_mod.LATE)
    assert_clean(key + title + msg)
    g3 = restart(tmp_path, g2, "11:30")
    g3.r.arm()
    assert pages_of(g3, "exit", p) == [] and pages_of(g3, "entry", p) == []
    assert len([x for x in ledger.read(g3.journal.path) if x["event"] == "trade_closed"]) == 1


def test_a_fill_found_by_the_reconcile_at_arm_is_paged_once(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = saved_entering(g)
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.52, sc.at("10:57").isoformat(), "", it.ProtectionView("resting")
    )
    g2 = restart(tmp_path, g)
    g2.r.arm()
    assert g2.r.plans[0].state == "open"
    ((_, _, msg, _),) = pages_of(g2, "entry", p)
    assert "at 10:57 ET" in msg and is_page_safe(msg)


def test_a_gateway_down_at_arm_pages_the_fill_once_it_is_back(tmp_path: Path) -> None:
    g = Rig(tmp_path, "09:25")
    p = saved_entering(g)
    g.gw.account_down = True
    g2 = restart(tmp_path, g, "09:25")
    g2.r.arm()
    assert "gateway" in g2.r.arm_failed and pages_of(g2, "entry", p) == []
    g.gw.account_down = False
    g.gw.statuses[p.entry_id] = it.IntentStatus(
        p.entry_id, "filled", 1, 1.52, sc.at("09:24").isoformat(), "", it.ProtectionView("resting")
    )
    g2.clock.advance(61)
    g2.sync()
    g2.r.retry_arm(g2.clock.t)
    assert "gateway" not in g2.r.arm_failed
    assert len(pages_of(g2, "entry", p)) == 1
    g2.clock.advance(61)
    g2.r.retry_arm(g2.clock.t)  # nothing left to retry, nothing re-sent
    assert len(pages_of(g2, "entry", p)) == 1


def test_a_journal_that_cannot_be_read_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path)
    p = saved_open(g)
    g2 = restart(tmp_path, g)
    monkeypatch.setattr(g2.journal, "page_keys", lambda: None)
    g2.r.arm()
    assert pages_of(g2, "entry", p) == []
    assert [x["skipped"] for x in ledger.read(g2.journal.path) if x["event"] == "page_catch_up"] == [
        "journal unreadable"
    ]
    assert Journal(tmp_path / "nowhere.jsonl").page_keys() is None


def test_a_catch_up_that_fails_never_costs_the_arm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path)
    saved_open(g)
    g2 = restart(tmp_path, g)

    def boom() -> set[str]:
        raise RuntimeError("x")

    monkeypatch.setattr(g2.journal, "page_keys", boom)
    g2.r.arm()  # does not raise
    assert [x["error"] for x in ledger.read(g2.journal.path) if x["event"] == "page_catch_up_fault"] == ["RuntimeError"]


def test_only_todays_trades_are_caught_up(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan()
    p.trade_id, p.date = "2026-12-01-O-1", "2026-12-01"  # yesterday's plan, filled and never paged
    g.r.store.save(p)
    g2 = restart(tmp_path, g)
    g2.r.arm()
    assert not any(k.startswith("options-clone-entry-") for k, *_ in g2.pages.texts)


def test_a_page_raised_then_stopped_before_its_row_goes_again_after_a_restart(tmp_path: Path) -> None:
    """The page first, then the row: a stop between the two leaves no row, so the restart sends the page again."""
    g = Rig(tmp_path)
    p = saved_open(g)

    def killed(*_a: Any, **_k: Any) -> None:
        raise SystemExit  # the process ends inside the page call

    g.r.pager = type("Dying", (), {"fire": staticmethod(killed)})()
    with pytest.raises(SystemExit):
        g.r.entry_page(p)
    assert page_rows(g) == []  # no row for a page that may never have been queued
    g2 = restart(tmp_path, g)
    g2.r.arm()
    assert len(pages_of(g2, "entry", p)) == 1


def test_a_row_that_could_not_be_written_resends_under_the_same_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page went out and its row failed: the restart sends it again, under the same wire key, which the api's
    once-per-day rule suppresses: no loss, and no second page on the phone."""
    g = Rig(tmp_path)
    p = saved_open(g)
    write = g.r.write
    monkeypatch.setattr(g.r, "write", lambda event, **kw: False if event == "page" else write(event, **kw))
    g.r.entry_page(p)
    ((first, *_),) = pages_of(g, "entry", p)
    assert page_rows(g) == []
    g2 = restart(tmp_path, g)
    g2.r.arm()
    ((again, _, msg, _),) = pages_of(g2, "entry", p)
    assert wire(again) == wire(first) and msg.endswith(runner_mod.LATE)


def test_a_page_the_full_queue_dropped_writes_no_row_and_goes_after_a_restart(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = saved_open(g)
    g.pages.full = True
    g.r.entry_page(p)
    assert g.pages.dropped == 1 and page_rows(g) == []
    assert [x["key"] for x in ledger.read(g.journal.path) if x["event"] == "page_dropped"] == [f"entry-{p.trade_id}"]
    g2 = restart(tmp_path, g)
    g2.r.arm()
    assert len(pages_of(g2, "entry", p)) == 1


def test_one_bad_plan_does_not_stop_the_catch_up_of_the_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path)
    a = g.open_plan(n=1)
    b = g.open_plan(n=2)
    for p in (a, b):
        g.r.store.save(p)
    g2 = restart(tmp_path, g)
    page = g2.r.entry_page

    def entry_page(p: OptionPlan, late: bool = False) -> None:
        if p.trade_id == a.trade_id:
            raise RuntimeError("x")
        page(p, late)

    monkeypatch.setattr(g2.r, "entry_page", entry_page)
    g2.r.arm()
    assert pages_of(g2, "entry", a) == [] and len(pages_of(g2, "entry", b)) == 1
    faults = [x for x in ledger.read(g2.journal.path) if x["event"] == "page_catch_up_fault"]
    assert [(f["trade_id"], f["error"]) for f in faults] == [(a.trade_id, "RuntimeError")]
    assert all(sc.OCC not in str(f) for f in faults)


# ---- keys ---------------------------------------------------------------------------------------------------------
TRADES = ("2026-12-02-O-1", "2026-12-02-O-2", "2026-12-02-O-12", "2026-12-02-O-123")


def _keys(node: ast.AST, kinds: dict[str, list[str]]) -> list[str]:
    """Every key `node` can make: a session date, a trade key of TRADES, a latch kind, a trade page kind."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return ["".join(c) for c in itertools.product(*[_keys(v, kinds) for v in node.values])]
    if isinstance(node, ast.FormattedValue):
        return _keys(node.value, kinds)
    text = ast.unparse(node)
    if text in ("self.session", "day.isoformat()"):
        return [SESSION]
    if text == "trade_key(p.trade_id)":
        return [runner_mod.trade_key(t) for t in TRADES]
    if text == "latched":
        return list(LATCH_KINDS)
    if text == "KEY_PREFIX":
        return [runner_mod.KEY_PREFIX]
    if text in kinds:
        return kinds[text]
    raise AssertionError(f"a key part this test cannot place: {text}")


def wire_keys() -> dict[str, str]:
    """Every key the runner and the session job can fire, to the key the api dedupes on."""
    sites = page_sites()
    kinds = {"kind": [ast.literal_eval(c.args[0]) for _, k, _, c, _ in sites if k == "trade_page"]}
    out: dict[str, str] = {}
    for _, kind, recv, call, fn in sites:
        if kind == "critical" or (fn is not None and fn.name in ("fire", "raw_fire", "page", "critical")):
            continue  # the wrappers' own calls: the keys their callers give are read at the callers
        if kind == "trade_page":
            continue  # its raw_fire is the site
        keys = _keys(call.args[0], kinds)
        if kind == "page" or (kind == "fire" and recv == "self"):
            keys = [f"{runner_mod.KEY_PREFIX}{k}-{SESSION}" for k in keys]  # Runner.fire's own form
        for k in keys:
            out[k] = wire(k)
    return out


def test_every_key_reaches_the_api_distinct_stable_and_without_placeholders() -> None:
    keys = wire_keys()
    assert len(keys) >= 30
    for k, w in keys.items():
        assert "(" not in w, f"{k} reaches the api as {w}"  # no (sym), (id), (n): the scrubber left it whole
        assert w == "engine:" + k and len(k) <= API_KEY_MAX, k  # unchanged and never cut
        assert wire(w.removeprefix("engine:")) == w  # stable
    assert len(set(keys.values())) == len(keys)  # every kind, latch and trade distinct
    latched = [w for k, w in keys.items() if "latched-" in k]
    assert len(latched) == len(LATCH_KINDS) == 3
    for kind in ("entry", "exit", "exit-failed", "protect-failed"):
        per_trade = {w for k, w in keys.items() if k.startswith(f"options-clone-{kind}-2026")}
        assert len(per_trade) == len(TRADES), kind


def test_exit_failed_is_keyed_per_trade_never_by_the_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = Rig(tmp_path)
    a = g.open_plan(n=1)
    b = g.open_plan(n=2)  # the same contract: only the trade tells them apart
    monkeypatch.setattr(g.r.book, "exit_now", lambda *a_, **k: False)
    for p in (a, b):
        p.exit_ids = ["x1", "x2", "x3"]
        g.r.exit(p, "premium", g.clock.t, 0.9)
    keys = [k for k, *_ in g.pages.texts if "exit-failed" in k]
    assert keys == [f"options-clone-exit-failed-{SESSION}-trade-{n}" for n in (1, 2)]
    assert all(sc.OCC not in k and "SPY" not in k for k in keys)
    assert len({wire(k) for k in keys}) == 2
    g.r.exit(a, "premium", g.clock.t, 0.9)  # still stuck: paged once per trade
    assert len([k for k, *_ in g.pages.texts if "exit-failed" in k]) == 2


def test_problem_keys_carry_the_session_date(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    g.data.broker_time = g.clock.t - dt.timedelta(seconds=30)  # skew over the limit
    g.r.observe_skew(force=True)
    g.r.quote_ages = [(g.clock.t, 30.0)] * 5
    g.r.check_feed_fit()
    keys = [k for k, *_ in g.pages.texts]
    assert keys == [f"options-clone-clock-skew-{SESSION}", f"options-clone-feed-unfit-{SESSION}"]


# ---- every page text ----------------------------------------------------------------------------------------------
# A page's title and message may hold fixed words and values that went through one of core's guards; these are the
# values a guard can give (pg.word gives a word of its closed set, or its fallback).
GUARD_SAMPLES = {
    "count": ["3"],
    "pct": ["+12%", "-40%"],
    "hhmm": ["10:31"],
    "exc_name": ["DataError"],
    "day": [SESSION],
    "code": ["PAGE_LOST"],
}
PAGE_CALLS = {"page", "fire", "raw_fire", "critical", "trade_page"}  # the runner's page wrappers and core's Pager.fire
RECEIVERS = {"self", "self.pager", "pager", "r"}
PASS_THROUGH = "x"  # a wrapper's own parameter: what its callers pass is checked at their call


class Unguarded(Exception):
    pass


def _fn_of(tree: ast.Module) -> dict[ast.AST, ast.FunctionDef]:
    """The function each node is in: ast.walk meets an outer function before an inner one, so the innermost wins."""
    return {n: fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) for n in ast.walk(fn)}


def _render(node: ast.AST, fn: ast.FunctionDef | None) -> list[str]:
    """Every text `node` can make, with each guarded value replaced by what its guard can give."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        parts = [_render(v, fn) for v in node.values]
        return ["".join(c) for c in itertools.product(*parts)]
    if isinstance(node, ast.FormattedValue):
        if node.format_spec is not None:
            raise Unguarded(ast.unparse(node))
        return _render(node.value, fn)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [a + b for a, b in itertools.product(_render(node.left, fn), _render(node.right, fn))]
    if isinstance(node, ast.IfExp):
        return _render(node.body, fn) + _render(node.orelse, fn)
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "pg":
            if f.attr == "word":
                allowed = getattr(runner_mod, ast.unparse(node.args[1]))
                return [*allowed, ast.literal_eval(node.args[2])]
            if f.attr in GUARD_SAMPLES:
                return GUARD_SAMPLES[f.attr]
        if isinstance(f, ast.Name) and f.id == "when":
            return [" at 10:31 ET", ""]
        raise Unguarded(ast.unparse(node))
    if isinstance(node, ast.Name):
        if fn is not None and fn.name in PAGE_CALLS and node.id in {a.arg for a in fn.args.args}:
            return [PASS_THROUGH]
        if fn is not None:  # a local set once from a text
            values = [
                a.value
                for a in ast.walk(fn)
                if isinstance(a, ast.Assign) and [ast.unparse(t) for t in a.targets] == [node.id]
            ]
            if len(values) == 1:
                return _render(values[0], fn)
        const = getattr(runner_mod, node.id, None)
        if isinstance(const, str):
            return [const]
    raise Unguarded(ast.unparse(node))


def page_sites() -> list[tuple[str, str, str, ast.Call, ast.FunctionDef | None]]:
    """(where, call, receiver, the call, its function) for every call that raises a page."""
    out = []
    for name in ("runner.py", "session_job.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        fn_of = _fn_of(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in PAGE_CALLS:
                recv = ast.unparse(n.func.value)
                assert recv in RECEIVERS, f"{name}:{n.lineno}: a page call on {recv}, which this scan does not know"
                out.append((f"{name}:{n.lineno}", n.func.attr, recv, n, fn_of.get(n)))
    return out


def page_texts() -> list[tuple[str, str]]:
    """(where, text) for every title and message the page calls can make."""
    out = []
    for where, kind, _, call, fn in page_sites():
        if kind == "critical":  # critical(why): the message
            nodes = [call.args[0]]
        elif kind == "trade_page":  # trade_page(kind, plan, title, message, ...)
            nodes = [call.args[2], call.args[3]]
        else:
            nodes = [call.args[1], call.args[2]]
        for node in nodes:
            try:
                out += [(where, t) for t in _render(node, fn)]
            except Unguarded as e:
                raise AssertionError(f"{where}: a page value that no guard checked: {e}") from None
    return out


def test_every_page_text_the_engine_can_produce_has_no_symbol_price_or_account() -> None:
    sites = page_sites()
    assert len(sites) >= 30  # every call that raises a page in the session job and the runner
    for where, t in page_texts():  # fixed words and guarded values only (page_texts fails on any other value)
        assert_clean(t)
    for where, kind, _, call, _ in sites:
        if kind != "critical":  # the key: never the contract or the root
            key = ast.unparse(call.args[0])
            assert ".symbol" not in key and ".root" not in key and "occ" not in key.lower(), where


def test_core_s_scrubber_leaves_every_page_text_as_written() -> None:
    """The relay sends `scrub(text)`: a text the scrubber would change reaches the phone mangled ("NOT FLAT" became
    "(sym) (sym)", "break(s)" "break((sym))")."""
    bad = [(where, t) for where, t in page_texts() if not is_page_safe(t)]
    assert bad == []


def test_the_wrapped_keys_are_dated_or_per_trade() -> None:
    checked = 0
    for where, kind, recv, call, fn in page_sites():
        if kind in ("page", "critical", "trade_page") or (kind == "fire" and recv == "self"):
            continue  # self.page and self.fire add the session date; trade_page's own raw_fire is read
        key = ast.unparse(call.args[0])
        if fn is not None and key in {a.arg for a in fn.args.args}:
            continue  # the wrapper's own parameter
        if fn is not None:  # a local the key is made from: read what it was set to
            names = {n.id for n in ast.walk(call.args[0]) if isinstance(n, ast.Name)}
            for a in ast.walk(fn):
                if isinstance(a, ast.Assign) and [ast.unparse(t) for t in a.targets] in [[x] for x in names]:
                    key += " " + ast.unparse(a.value)
        checked += 1
        assert any(x in key for x in ("trade_id", "session", "isoformat")), f"{where}: undated key {key}"
    assert checked >= 4  # the trade pages (entry, exit, protect-failed) and the session job's own


def test_the_entry_and_exit_pages_name_neither_contract_nor_price(tmp_path: Path) -> None:
    g = Rig(tmp_path)
    p = g.open_plan(fill=1.52)
    g.r.entry_page(p)
    p.state, p.exit_fill, p.exit_at, p.exit_reason, p.recorded = "closed", 0.88, g.clock.t.isoformat(), "premium", True
    g.r.exit_page(p)
    p.state = "unresolved"
    g.r.finish(p)  # the lot-taken-by-hand page
    assert len(g.pages.texts) == 3
    for key, title, msg, _ in g.pages.texts:
        assert is_page_safe(title) and is_page_safe(msg), (title, msg)
        assert_clean(key + title + msg)
    assert "-42% on premium" in g.pages.texts[1][2]


def test_a_time_a_page_cannot_place_is_left_out() -> None:
    assert runner_mod.when("2026-12-02T15:31:00+00:00") == " at 10:31 ET"
    assert runner_mod.when(dt.datetime(2026, 12, 2, 10, 31, tzinfo=NEW_YORK)) == " at 10:31 ET"
    assert runner_mod.when("2026-12-02T10:31:00") == ""  # no zone: never guessed
    assert runner_mod.when("") == runner_mod.when(None) == runner_mod.when("not a time") == ""
