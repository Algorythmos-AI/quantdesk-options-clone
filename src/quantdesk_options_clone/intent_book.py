# Ported from trading-lab-research@f1fb813e src/wt/oms/options.py; changes: OptionsOMS without a broker: every order is an intent posted to the gateway, the entry carries the resting stop (C2), a missing stop is re-sent as a protect intent (#716), an exit is a collared limit, an outcome that is not known stays pending (C1); an entry the gateway would refuse for its stop (ENTRY_STOP_NOT_BELOW) is refused here and never sent; an intent the gateway refuses before any order leaves is held back from the day's order count; every code of a refused entry is kept in its plan; no entry in a contract the runner says is on its last trading day (names.expiry after_last_day)
"""The engine's bookkeeping of what it asked the gateway for, per trade.

Rules this module keeps, whatever the runner asks:
  * The plan is saved before an intent is sent and after every change, so a restart resumes from what was last true and
    sends the same intent (same terms, same id) rather than a new one. One exception, on purpose: an exit whose save failed
    (a full disk) is not sent in that poll, but a later poll posts it, unsaved, always under its one id. Selling is right
    then, and the order service works one sell of a trade at a time, so a restart that does not know of it sells nothing twice.
    An entry has no such exception: it is not posted, nor posted again, by a call that could not save the plan, and one that
    was never posted ends (`_never_posted`). Nor has a stop.
  * An intent whose outcome is not known (a timeout, a lost answer, a 404 on its status) stays pending. It is read again
    by its id on the next call and never taken for "not placed" (C1). An entry is posted again only while it would still
    be allowed as a new one (`_may_repost`); after that it is only read, for as long as its outcome is not known.
  * The entry carries the stop that rests at the broker once it fills. The engine only checks that it is resting and, if
    it is not, sends a protect intent (#716), at most `exits.protect_max_rerest` times; after that the position is closed.
  * Every exit is one collared limit sell of the engine's own lots. The gateway cancels the resting stop first.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Final

from quantdesk_core import ids
from quantdesk_core.clock import ET

from quantdesk_options_clone import chain
from quantdesk_options_clone import intents as it
from quantdesk_options_clone.limits import Context, EntryRefused, Limits, check_entry
from quantdesk_options_clone.plan import DONE, OptionPlan, PlanStore

PROTECT_GRACE_S: Final = 15.0  # after a fill the gateway needs this long to rest the stop before it counts as missing
# A position the account reports unprotected for this long, while every protect intent is answered "the stop stands"
# (`already_protected`, STOP_NOT_RAISED), is closed: the gateway's word and the broker's disagree, and the trade has no stop.
PROTECT_UNPROTECTED_MAX_S: Final = 60.0
DEADLINE_PASSED: Final = "deadline-passed"  # an entry whose deadline came before it could be posted
LAST_TRADING_DAY: Final = "last-trading-day"  # an entry in a contract that does not trade after today
REPOST_MARGIN: Final = dt.timedelta(seconds=30)  # before an entry's end it is not posted again
FORCED_REASONS: Final = ("flatten", "protect-failed", "operational", "day-loss")


def _t(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s).astimezone(ET)


def _priced(s: it.IntentStatus, entry: bool) -> bool:
    """Whether each lot that the record says was sold has a price above 0. An entry's sold lots are those of its stop and of
    the gateway's own close; any other intent's are its own."""
    if entry:
        sold = [(s.protection.filled_qty, s.protection.avg_fill_price), s.gateway_close or (0, None)]
    else:
        sold = [(s.filled_qty, s.avg_fill_price)]
    return all(qty <= 0 or (px is not None and 0 < px <= it.MAX_PRICE) for qty, px in sold)


def _unpriced(s: it.IntentStatus, entry: bool) -> it.IntentStatus | None:
    """What a record without the price of what was sold still says: an entry's own fill. Of its stop, or of any other
    intent, nothing."""
    return replace(s, protection=it.ProtectionView("resting"), gateway_close=None) if entry else None


class IntentBook:
    def __init__(
        self,
        gateway: it.Gateway,
        store: PlanStore,
        limits: Limits,
        ctx: Callable[[], Context],
        now: Callable[[], dt.datetime],
        cfg: Mapping[str, Any],
        session: dt.date,
    ) -> None:
        self.g = gateway
        self.store = store
        self.lim = limits
        self.ctx = ctx
        self.now = now
        self.cfg = cfg
        self.session = session
        self.account_ref = str(cfg["gateway"]["account_ref"])
        self.ex = cfg["exits"]
        self.sent = 0
        self.refused: dict[str, Any] | None = None  # why the last entry was refused before it left (the decision log)
        self.unreadable: set[str] = set()  # trades with an intent record that could not be read: paged
        self.in_part: set[str] = set()  # those of which a record could not be read whole when it was last asked for
        self.held: Callable[[OptionPlan], int | None] = lambda _p: (
            None
        )  # what the account holds of it: the runner's word
        # whether two reads of the account in a row, each a new one, list fewer than the engine's: the runner's word too
        self.short_twice: Callable[[OptionPlan], bool] = lambda _p: True
        # why a new entry in the plan's place would be refused now, or None: the runner's word (`check_entry` and its blocks)
        self.refused_now: Callable[[OptionPlan], str | None] = self.refused_by_check
        # whether no entry may be made in the contract because it does not trade after today: the runner's word (`names.expiry`)
        self.on_last_day: Callable[[str], bool] = lambda _symbol: False
        self.unknown: set[str] = set()  # intents whose send outcome is unknown: resolved by id before anything else
        self.unposted: set[str] = set()  # entry intents this process made and never posted: their save failed
        self.unsaved: set[str] = set()  # trades of which the last save failed: the runner saves them at every poll

    # ---- plumbing ----------------------------------------------------------------------------
    def note(self, p: OptionPlan, *what: Any) -> None:
        p.notes.append([self.now().isoformat(), *what])
        self.store.save(p)

    def tell(self, p: OptionPlan, *what: Any) -> None:
        """A note that holds nothing back when it cannot be saved: an exit or a page comes after it."""
        p.notes.append([self.now().isoformat(), *what])
        self.try_save(p)

    def try_save(self, p: OptionPlan) -> OSError | None:
        """Save what must hold back nothing that comes after it. A disk that takes no write leaves it in memory: the error is
        given back, and the trade is saved again at the end of this poll and of every later one until one takes it."""
        try:
            self.store.save(p)
        except OSError as e:
            self.unsaved.add(p.trade_id)
            return e
        self.unsaved.discard(p.trade_id)
        return None

    def _read(self, p: OptionPlan, intent_id: str) -> it.IntentStatus:
        """The intent's own record. One that cannot be read raises, and the trade is noted for its page. So does one that says
        a lot was sold and gives no price for it: no trade is booked without its price, or at 0."""
        try:
            try:
                s = self.g.status(intent_id)
            except it.RecordUnreadable as e:
                if e.known is None or _priced(e.known, intent_id == p.entry_id):
                    raise
                raise it.RecordUnreadable(_unpriced(e.known, intent_id == p.entry_id)) from e
            if not _priced(s, intent_id == p.entry_id):
                raise it.RecordUnreadable(_unpriced(s, intent_id == p.entry_id))
            return s
        except it.GatewayError as e:
            self.in_part.add(p.trade_id)
            if isinstance(e, it.RecordUnreadable):
                self.unreadable.add(p.trade_id)
            raise

    def waits(self, p: OptionPlan, held_qty: int | None) -> bool:
        """Whether the trade is over by the account's word (read, and none of the contract in it) while a record of it could not
        be read whole. How it ended is in that record: until one can be read nothing is sent and nothing is booked, for the
        lot was not taken by hand, and its loss must not go missing."""
        return held_qty == 0 and p.trade_id in self.in_part

    def _one_short_read(self, p: OptionPlan, held_qty: int | None) -> bool:
        """Whether the account lists fewer contracts than the engine's, and no second read of it has said so yet. One short
        list is no proof (a broker's list can miss a row for a moment): nothing is sent and nothing is booked on it."""
        return held_qty is not None and held_qty < p.own_qty and not self.short_twice(p)

    def _read_part(
        self,
        p: OptionPlan,
        intent_id: str,
        instead: it.IntentStatus | None,
        no_record: bool = False,
        held_qty: int | None = None,
    ) -> it.IntentStatus:
        """`_read` of an entry or a protect intent: what a record that cannot be read still says, or `instead` when it says
        nothing (None: raise). It holds no exit back: the order service itself never sells more than it holds. `no_record`:
        the account was read, so `instead` also stands for a record that could not be had at all, which is paged too. A
        record that the order service does not find was not had either (`held_qty` read): with none of the contract held,
        `instead` stands for it, and no stop is sent for a trade that is over."""
        try:
            got = self._read(p, intent_id)
            if got.state == "unknown" and held_qty is not None:
                self.in_part.add(p.trade_id)
                if held_qty == 0 and instead is not None:
                    self.unreadable.add(p.trade_id)
                    return instead
            return got
        except it.RecordUnreadable as e:
            s = e.known or instead
            if s is None:
                raise
            return s
        except it.GatewayError:
            if instead is None or not no_record:
                raise
            self.unreadable.add(p.trade_id)
            return instead

    def _read_exit(self, p: OptionPlan, intent_id: str) -> it.IntentStatus:
        """`_read` of an exit. One that cannot be read raises: it went out, and is not replaced on a guess. When it has ended and
        only its codes are missing, its legs say what it sold, and that is gone by."""
        try:
            return self._read(p, intent_id)
        except it.RecordUnreadable as e:
            if e.known is None or not e.ended:
                raise
            return e.known

    def _earlier_day(self, intent_id: str) -> bool:
        """Whether the intent is of an earlier session. The gateway takes an id on its own day only, so such a one is read and
        never posted again: it can open or sell nothing that it has not already."""
        return ids.parse_intent_id(intent_id)[1] < self.session

    def _resend(self, p: OptionPlan, intent_id: str) -> it.Ack | None:
        """Post the intent the plan sent under `intent_id`, unchanged and signed anew. Same terms, same id: the gateway answers
        a re-post from its record (a duplicate, the same refusal, or the outcome now) and never sends anything twice."""
        doc = p.sent_docs.get(intent_id)
        return self._post(p, dict(doc), save=False) if doc else None

    def _posted(self, p: OptionPlan) -> None:
        """Keep the time of a post of an exit, for the flat check, also after a restart. A disk that takes no write holds back
        no exit and hides no answer."""
        p.exit_posted_at = self.now().isoformat()
        self.try_save(p)

    def _keep(self, p: OptionPlan, doc: dict[str, Any]) -> None:
        p.seq += 1  # every new intent of the trade counts: entry, protects, exits
        p.sent_docs[str(doc["intent_id"])] = dict(doc)

    def _post(self, p: OptionPlan, doc: dict[str, Any], save: bool = True, kept: bool = False) -> it.Ack | None:
        """Post once. `kept`: the caller has saved the document already, with the id. None when the outcome is unknown (401, 503, a lost answer): the intent is read by its id, or posted
        again unchanged, and never replaced by a new one."""
        closes = doc.get("kind") in ("exit", "flatten")
        if closes:
            self._posted(p)
        if save and not kept:
            self._keep(p, doc)
            self.store.save(p)
        self.sent += 1
        self.unposted.discard(str(doc["intent_id"]))
        try:
            ack = self.g.submit(doc)
        except it.GatewayUnknown as e:
            self.unknown.add(str(doc["intent_id"]))
            self.note(p, "submit-unknown", str(doc["intent_id"]), str(e)[:80])
            return None
        finally:
            if closes:
                self._posted(p)
        self.unknown.discard(str(doc["intent_id"]))
        if save and ack.refused and it.refused_before_send(str(doc.get("kind", "")), ack.codes):
            # nothing left for the broker: the id does not count toward the day's orders. Only the first answer to a
            # new intent decides it; a re-post (an outcome that was unknown) keeps the count it has.
            p.held_back += 1
            self.store.save(p)
        return ack

    # ---- entry -------------------------------------------------------------------------------
    def _check(self, p: OptionPlan, c: Context) -> None:
        """What every entry must pass, sent for the first time (`enter`) or again (`refused_by_check`)."""
        if self.on_last_day(p.symbol):
            raise EntryRefused("the contract does not trade after today", LAST_TRADING_DAY)
        check_entry(int(self.cfg["order"]["contracts"]), p.limit, c, self.lim, p.symbol, p.root)

    def enter(self, p: OptionPlan, deadline: dt.datetime, decided: dt.datetime) -> None:
        """Send the entry intent. The plan is saved with the intent's id before it leaves."""
        now = self.now()
        c = self.ctx()
        self.refused = None
        qty = int(self.cfg["order"]["contracts"])
        try:
            self._check(p, c)
        except EntryRefused as e:
            p.state = "rejected"
            self.refused = {"by": "guard", "code": e.code, **e.detail}
            self.note(p, "entry-refused", e.code)
            return
        p.stop_price = round(p.limit * (1 - float(self.ex["premium_stop_pct"]) / 100), 2)
        # finding 23: a limit capped below the ask cannot fill; a cheap contract has no tick for its stop
        code = (
            "limit-below-ask"
            if p.quoted_ask is not None and p.limit < p.quoted_ask
            else None
            if chain.stop_below_limit(p.stop_price, p.limit)
            else "stop-not-below-limit"
        )
        if code:
            p.state = "rejected"
            self.refused = {"by": "guard", "code": code, "limit": p.limit, "stop": p.stop_price}
            self.note(p, "entry-refused", code)
            return
        made = 0
        while True:  # until the document on the disk gives no more time than is left: its save may have been slow
            began, now = now, self.now()
            left = (deadline - now).total_seconds()
            if left >= 1 and p.entry_id and int(p.sent_docs[p.entry_id]["order"]["ttl_s"]) <= left:
                break
            # the third and last time the document leaves room for a save as slow as the one before
            ttl = int(left - (now - began).total_seconds()) if made == 2 else int(left)
            if ttl < 1 or made == 3:
                self._past_deadline(p)
                return
            made += 1
            self._unmake_entry(p)
            doc = it.entry_intent(
                account_ref=self.account_ref,
                session=self.session,
                root=p.root,
                occ=p.symbol,
                setup=p.setup,
                qty=qty,
                limit=p.limit,
                stop=p.stop_price,
                ask=p.quoted_ask or p.limit,
                ttl_s=ttl,
                decided=decided,
                now=now,
            )
            p.entry_id = str(doc["intent_id"])
            p.entry_sent_at = now.isoformat()
            p.state = "entering"
            self.unposted.add(p.entry_id)
            self.store.save(p)
            self._keep(p, doc)
            self.store.save(p)
        ack = self._post(p, p.sent_docs[p.entry_id], kept=True)
        if ack is not None and ack.refused:
            p.state = "rejected"
            self.refused = {"by": "gateway", "code": ack.code or "refused"}
            self.note(p, "entry-refused", ack.code, *ack.codes[1:])

    def _unmake_entry(self, p: OptionPlan) -> None:
        """Take back an entry intent that was made and never posted: nothing of it counts."""
        if p.entry_id:
            p.sent_docs.pop(p.entry_id)
            self.unposted.discard(p.entry_id)
            p.entry_id = p.entry_sent_at = ""
            p.seq -= 1

    def _past_deadline(self, p: OptionPlan) -> None:
        """The entry's deadline came before it could be posted: the order service counts the time to live from its own
        receipt, so a buy sent now would work past it. Nothing is sent."""
        self._unmake_entry(p)
        p.state = "rejected"
        self.refused = {"by": "guard", "code": DEADLINE_PASSED}
        self.note(p, "entry-refused", DEADLINE_PASSED)

    def _filled(self, p: OptionPlan, s: it.IntentStatus) -> None:
        if p.fill is None and s.filled_qty > 0 and s.avg_fill_price is not None:
            p.fill = float(s.avg_fill_price)
            p.filled_at = (_t(s.filled_at) if s.filled_at else self.now()).isoformat()
            p.own_qty = int(s.filled_qty)
            p.best_bid = p.worst_bid = p.fill
            p.state = "open"
            self.store.save(p)

    def sync_entry(self, p: OptionPlan) -> None:
        """Resolve an entry by its id: filled, still working, or ended without a fill. Unknown stays pending (C1), and what
        ends it is the order service's own record of it, whenever that shows up: a fill is taken into the plan then. Without
        one it ends in a later session at the earliest, once it can open nothing any more (below)."""
        if p.state != "entering":
            return
        s = self._read_part(p, p.entry_id, None)
        if s.state == "unknown" and self._never_posted(p):
            p.state = "rejected"
            self.note(p, "entry-never-posted")
            return
        if s.state == "unknown":
            # Not "never placed" (C1): a 404, or an outcome the gateway is still resolving. Until it is known the entry stays
            # pending, which keeps every new entry off (outcome-unknown). The same intent is posted again, re-signed: the
            # gateway answers its outcome and never sends the entry twice. But one that the gateway never got is a new entry
            # to it, so it is posted only while it would still be allowed, and is only read from then on. No entry goes out
            # while the plan cannot be saved, so it is saved once more first, and a failure ends the poll's work on it.
            if self._earlier_day(p.entry_id) and not s.answer and self.held(p) == 0 and self.short_twice(p):
                # the gateway has no record of it, refuses its id from now on, and two reads of the account in a row show
                # none of the contract: it bought nothing and never will
                p.state = "cancelled"
                self.note(p, "entry-never-arrived")
                return
            if not self._may_repost(p):
                return
            self.store.save(p)
            if not self._may_repost(p):  # the save may have taken long
                return
            ack = self._resend(p, p.entry_id)
            if ack is not None and ack.refused:
                p.state = "rejected"
                self.note(p, "entry-refused", ack.code, *ack.codes[1:])
            return
        if s.filled_qty > 0 and (s.state == "filled" or s.terminal):
            self._filled(p, s)
        elif s.terminal:
            p.state = "cancelled" if s.state != "rejected" else "rejected"
            self.note(p, "entry-unfilled", s.state, s.code, *s.codes[1:])

    def _entry_ends(self, p: OptionPlan) -> dt.datetime:
        """When the time to live of a sent entry is up, by its document."""
        return _t(p.entry_sent_at) + dt.timedelta(seconds=int(p.sent_docs[p.entry_id]["order"]["ttl_s"]))

    def _may_repost(self, p: OptionPlan) -> bool:
        """Whether posting the entry again could open no trade that a new entry could not open now. Not in the last
        REPOST_MARGIN before its end: the order service counts the time to live from its own receipt."""
        in_time = self.now() < self._entry_ends(p) - REPOST_MARGIN
        return in_time and not self._earlier_day(p.entry_id) and self.refused_now(p) is None

    def refused_by_check(self, p: OptionPlan) -> str | None:
        """`_check` of the plan's own entry, as if it had not been made: neither its open outcome nor its place in the
        day's order count stands in its own way."""
        c = self.ctx()
        others = c.unknown_outstanding and c.entering != {p.trade_id}
        c = replace(c, unknown_outstanding=others, orders_today=c.orders_today - 1)
        try:
            self._check(p, c)
        except EntryRefused as e:
            return e.code
        return None

    def _never_posted(self, p: OptionPlan) -> bool:
        """Whether an entry the order service does not know was never posted, and never will be. Its document is kept before the
        post, so one that has none was not (as an exit, in `exit_now`). One that has it, and that this process knows it did
        not post (its save failed), still goes out while its time to live runs, and not after. An engine that started since
        cannot tell it from one whose answer was lost: that one stays pending, and is read (C1)."""
        if p.entry_id not in p.sent_docs:
            return True
        return p.entry_id in self.unposted and self.now() >= self._entry_ends(p)

    def entry_overrun(self, p: OptionPlan) -> bool:
        """The entry's time to live is up and the gateway still reports it working: the engine cannot cancel (the
        gateway owns the order), so it asks for it. True when that is the case. One whose outcome is not known gets no
        cancel: the gateway would answer that it knows no such entry, and would give the same answer to the same cancel
        once the entry has reached it after all."""
        if p.state != "entering":
            return False
        s = self._read_part(p, p.entry_id, None)
        if s.filled_qty > 0 and (s.state == "filled" or s.terminal):
            self._filled(p, s)
            return False
        if s.terminal:
            p.state = "cancelled"
            self.note(p, "entry-unfilled", s.state)
            return False
        if s.state == "unknown":
            return False
        self.note(p, "entry-cancel-unconfirmed")
        doc = it.cancel_intent(
            account_ref=self.account_ref,
            session=self.session,
            root=p.root,
            occ=p.symbol,
            target=p.entry_id,
            price_hint=p.limit,
            now=self.now(),
            decided=_t(p.entry_sent_at),
        )
        ack = self._post(
            p, doc, save=False
        )  # `ttl_s` stays the backstop; a refused cancel is noted, never retried in a loop
        self.note(p, "entry-cancel-sent", None if ack is None else ack.status)
        return True

    # ---- protection --------------------------------------------------------------------------
    def sync_open(
        self, p: OptionPlan, protected: bool | None = None, held_qty: int | None = None, at_arm: bool = False
    ) -> str | None:
        """Read the trade's stop. A stop that filled closes the trade. A stop that is missing is sent again as a
        protect intent (#716). Returns 'protect-failed' when it cannot be rested any more, or when the account has
        reported the position unprotected for `PROTECT_UNPROTECTED_MAX_S` whatever the protect answers said, so the
        runner closes the position; None otherwise. `protected`: the account's `protected_at_broker` for the position;
        `held_qty`: what it holds of the contract, None when it was not read (`waits`). `at_arm`: a record that cannot be
        had raises, and the arm is tried again."""
        self.in_part.discard(p.trade_id)
        if p.state not in ("open", "exiting") or not p.entry_id or p.fill is None:
            return None
        # with nothing to be read in the record, the account's own word on the stop (`protected`, below) stands alone
        nothing = it.IntentStatus(p.entry_id, "filled", protection=it.ProtectionView("resting"))
        no_record = held_qty is not None and not at_arm
        s = self._read_part(p, p.entry_id, nothing, no_record, held_qty)
        pr = s.protection
        if pr.state == "filled" and pr.filled_qty > 0:
            p.own_qty = max(p.own_qty - pr.filled_qty, 0)
            if p.own_qty == 0:
                p.exit_fill = pr.avg_fill_price
                p.exit_at = (_t(pr.filled_at) if pr.filled_at else self.now()).isoformat()
                p.exit_reason = p.exit_reason or "broker-stop"
                p.state = "closed"
            self.store.save(p)
            return None
        if s.gateway_close is not None:
            # The gateway closed the trade itself (expiry cut-off, session end, kill): nothing is left to protect or
            # sell. Read as open, the plan would re-send a stop for a trade that no longer exists and then report the
            # lot as taken by hand.
            sold, px = s.gateway_close
            p.own_qty = 0
            p.exit_fill = px
            p.exit_at = self.now().isoformat()
            p.exit_reason = p.exit_reason or "flatten"  # the engine's own word for a forced close; the note says whose
            p.state = "closed"
            self.store.save(p)
            self.note(p, "closed-by-gateway", {"sold": sold})
            return None
        if p.protect_deferred:
            return None  # a deferred stop move is the gateway's to finish; it is never posted again
        now = self.now()
        age = (now - _t(p.filled_at)).total_seconds()
        # the account's own word comes first: a position it reports without a resting stop past the grace is
        # unprotected whatever the protect intent's record says ("the stop stands" is the gateway's view, not the broker's)
        broker_unprotected = protected is False and age > PROTECT_GRACE_S
        if protected is True and p.unprotected_since:
            p.unprotected_since = ""  # a stop rests again: the timer clears here, before any early return below
            self.try_save(p)
        if p.protect_id:  # a protect intent was sent: it is the stop now, and its own status is the one to read
            lost = held_qty == 0 and self._stop_never_acknowledged(p)
            ps = self._read_part(
                p, p.protect_id, it.IntentStatus(p.protect_id, "working"), no_record, None if lost else held_qty
            )
            if lost and ps.state == "unknown":
                return None  # the trade does not wait for it: two short lists in a row now decide (`exit_now`)
            if ps.filled_qty > 0 and (ps.state == "filled" or ps.terminal):
                p.own_qty = max(p.own_qty - ps.filled_qty, 0)
                if p.own_qty == 0:
                    p.exit_fill = ps.avg_fill_price
                    p.exit_at = (_t(ps.filled_at) if ps.filled_at else self.now()).isoformat()
                    p.exit_reason = p.exit_reason or "broker-stop"
                    p.state = "closed"
                self.store.save(p)
                return None
            if not broker_unprotected and (
                ps.state in ("pending", "working")
                or (ps.state == "rejected" and any(c in it.STOP_ALREADY_THERE for c in ps.codes))
            ):
                return None  # the re-sent stop is resting (or on its way, or already stands): not missing
        if p.state != "open" or self.waits(p, held_qty) or self._one_short_read(p, held_qty):
            return None
        since_protect = (now - _t(p.protect_sent_at)).total_seconds() if p.protect_sent_at else None
        if since_protect is not None and since_protect <= PROTECT_GRACE_S:
            return None  # a protect intent was just sent: give the gateway time to rest it
        missing = (
            broker_unprotected or pr.state in ("missing", "given_up") or (pr.state == "none" and age > PROTECT_GRACE_S)
        )
        if not missing and p.protect_id:
            missing = self._read_part(
                p, p.protect_id, it.IntentStatus(p.protect_id, "working"), no_record, held_qty
            ).terminal  # the re-sent stop itself ended unfilled
        if not missing:
            if p.unprotected_since:
                p.unprotected_since = ""
                self.try_save(p)
            return None
        if not p.unprotected_since:
            p.unprotected_since = now.isoformat()
            self.try_save(p)
        elif (now - _t(p.unprotected_since)).total_seconds() >= PROTECT_UNPROTECTED_MAX_S:
            self.tell(p, "protect-unprotected", int((now - _t(p.unprotected_since)).total_seconds()))
            return "protect-failed"
        if pr.state == "given_up" or p.protect_sent >= int(self.ex["protect_max_rerest"]):
            self.tell(p, "protect-given-up", p.protect_sent)
            return "protect-failed"
        return self._protect(p)

    def _stop_never_acknowledged(self, p: OptionPlan) -> bool:
        """Whether the last stop sent again is of an earlier session and the order service never said that it took it. One it
        does not find either was never there: it must not keep a trade that is over open on every later day."""
        return not p.protect_acked and bool(p.protect_sent_at) and _t(p.protect_sent_at).date() < self.session

    def _protect(self, p: OptionPlan) -> str | None:
        """Send the stop again. Its id and its document are saved first, in one write; when that fails nothing is posted, the
        plan is as if it had not been tried, and the runner goes on with the exit rules before it reports the error."""
        assert p.fill is not None
        now = self.now()
        doc = it.protect_intent(
            account_ref=self.account_ref,
            session=self.session,
            root=p.root,
            occ=p.symbol,
            qty=p.own_qty,
            stop=round(p.fill * (1 - float(self.ex["premium_stop_pct"]) / 100), 2),
            fill=p.fill,
            attempt=p.protect_sent,
            now=now,
        )
        before = (p.protect_id, p.protect_sent, p.protect_sent_at, p.protect_acked, p.seq, dict(p.sent_docs))
        p.protect_id = str(doc["intent_id"])
        p.protect_sent += 1
        p.protect_sent_at = now.isoformat()
        p.protect_acked = False
        self._keep(p, doc)
        try:
            self.store.save(p)
        except OSError:
            p.protect_id, p.protect_sent, p.protect_sent_at, p.protect_acked, p.seq, p.sent_docs = before
            raise
        ack = self._post(p, doc, kept=True)
        p.protect_acked = ack is not None and not ack.refused  # saved with the note below
        if ack is not None and (
            ack.status == "already_protected" or any(c in it.STOP_ALREADY_THERE for c in ack.codes)
        ):
            p.protect_sent -= 1  # the stop already stands at that level: not a failed attempt
            self.note(p, "protect-already")
        elif ack is not None and "STOP_MOVE_DEFERRED" in ack.codes:
            p.protect_deferred = True  # remembered by the gateway and rested once the old stop's cancel is confirmed
            self.note(p, "protect-deferred")
        elif ack is not None and ack.refused:
            self.note(p, "protect-refused", ack.code)
        else:
            self.note(p, "protect-sent", p.protect_sent)
        return None

    # ---- the one way out ---------------------------------------------------------------------
    def _credit(self, p: OptionPlan, exit_id: str, s: it.IntentStatus) -> bool:
        """Take what this exit sold, and was not taken before, off the engine's own lots. True once none is left. A
        save that fails ends this poll only: it is taken in memory, so the next poll goes on from it and never takes it twice."""
        before = p.exit_credits.get(exit_id, p.exit_credited_qty if p.exit_credited_id == exit_id else 0)
        if s.filled_qty > before:
            p.own_qty = max(p.own_qty - (s.filled_qty - before), 0)
            p.exit_credits[exit_id] = p.exit_credited_qty = s.filled_qty
            p.exit_credited_id = exit_id
            if p.own_qty == 0:
                p.exit_fill = s.avg_fill_price
                p.exit_at = (_t(s.filled_at) if s.filled_at else self.now()).isoformat()
                p.state = "closed"
            self.store.save(p)
        return p.state == "closed"

    def _credit_earlier(self, p: OptionPlan, last: str, held_qty: int | None) -> bool:
        """The same for every exit before the last: one that was replaced, or had ended, may have sold after all (a post
        still on its way, a late fill). Read before new lots are asked for or a lot is called taken by hand.

        None of them can sell beside the last one: the order service sends one sell of a trade at a time. On one narrow path
        that is the replaced one (docs/gateway-contract.md), and it is credited here. So a record that cannot be had, or that gives
        no price for what it sold, holds back no close while the account was read: the trade is marked as read in part, and
        then only what the account holds is asked for, and nothing is sent or booked when it holds none (`waits`)."""
        for x in [x for x in p.exit_ids if x != last and x not in p.exit_settled]:
            try:
                s = self._read_exit(p, x)
            except it.GatewayError:
                if held_qty is None:
                    raise
                self.unreadable.add(p.trade_id)
                continue
            if s.state == "unknown" and held_qty is not None:  # not found is not had either, as in `_read_part`
                self.in_part.add(p.trade_id)
                if held_qty == 0:
                    self.unreadable.add(p.trade_id)
            if self._credit(p, x, s):
                return True
        return False

    @staticmethod
    def _is_held(s: it.IntentStatus) -> bool:
        """An exit that was accepted with nothing sent yet, or refused for a reason that passes."""
        return s.state == "pending" or (
            s.state == "rejected" and any(c in it.PASSING_CODES or c.startswith("LEASE_") for c in s.codes)
        )

    def exit_now(
        self,
        p: OptionPlan,
        reason: str,
        reference: float | None,
        held_qty: int | None,
        expiry_day: bool,
        blind: bool = False,
    ) -> bool:
        """Ask for the engine's own lots to be sold at a collared limit. True once closed (or unresolved); False to try
        again next poll. `reference`: the bid the limit is priced on, or the last known price when there is none (then `blind` widens the collar)."""
        if p.state not in ("open", "exiting"):
            return p.state in DONE
        if self.waits(p, held_qty) and not p.exit_ids:
            return False
        now = self.now()
        if p.state == "open":
            p.state, p.exit_reason = "exiting", reason
            self.store.save(p)
        forced = reason in FORCED_REASONS
        # 1. an earlier exit is read by its OWN id (it lists only the legs it caused) and never replaced while it works
        never_posted = False
        replaced = ""  # the held exit that a forced close takes the place of, below
        while p.exit_ids:
            last = p.exit_ids[-1]
            s = self._read_exit(p, last)
            if self._credit(p, last, s):
                return True
            if s.state == "unknown" and last not in p.sent_docs:
                # its document is saved with its id, and before it is posted: without one it was never posted. It is made
                # again below, on the same terms, and is the first exit of its number. It took the place of none, so the
                # exit before it is the last one again, and is judged as that
                p.exit_ids.pop()
                p.exit_unsent = [x for x in p.exit_unsent if x in p.exit_ids[:-1]]
                never_posted = True
                continue
            if self._earlier_day(last) and (s.state in ("unknown", "working", "partially_filled") or self._is_held(s)):
                # an exit of an earlier day is not posted again: a new one, of today, takes its place. What the old one may
                # still sell is no second sale: the gateway follows a sell of the trade that works before it sends another,
                # and only what the account holds is asked for. It is read on, with every earlier exit (`_credit_earlier`)
                if self._credit_earlier(p, last, held_qty):
                    return True
                if self._is_held(s):
                    replaced = last
                else:  # not found is not had, as there; nor is what one that has not ended may have sold since
                    self.in_part.add(p.trade_id)
                    if held_qty == 0:
                        self.unreadable.add(p.trade_id)
                break
            if s.state == "unknown":
                ack = self._resend(p, last)  # never "not placed" on a 404 (C1): the same exit, unchanged and re-signed
                if ack is not None and ack.refused and not ack.passing:
                    # refused before the gateway recorded it (an invalid intent, the engine's key or account_ref, an id
                    # not of today): a new intent would carry the same fault, so none is made; the runner pages instead
                    p.exit_pending_codes.append(ack.code or "refused")
                    self.store.save(p)
                    self.note(p, "exit-refused", ack.code)
                return False
            if s.state in ("working", "partially_filled"):
                return False  # live: read it again, never widen
            last_forced = (p.sent_docs.get(last) or {}).get("kind") == "flatten"
            # held: accepted with nothing sent yet, or refused for a passing reason. The gateway runs it again only when
            # the same exit is posted again (T1), so the engine does that, unchanged and never wider
            if self._is_held(s):
                # a forced close takes the place of a held exit, once: the gateway can price and send a flatten where an
                # exit has to wait, and of the two it sends one. Two sells of one trade are never out
                if forced and not last_forced:
                    if self._credit_earlier(p, last, held_qty):
                        return True
                    if not self._one_short_read(p, held_qty):
                        replaced = last
                        break
                if not self.waits(p, held_qty):  # nothing is sent for a trade that is over
                    self._resend(p, last)
                return False
            if s.state == "rejected" and "NO_TRADE" in s.codes and held_qty == 0:
                if self._credit_earlier(p, last, held_qty):
                    return True
                if self.waits(p, held_qty):
                    return False
                p.state = "unresolved"  # the gateway has no trade and the account holds nothing of it
                self.note(p, "lot-taken-by-hand", {"account": held_qty, "own": p.own_qty})
                return True
            # done, or refused for good (a guard, the broker, the collar): it ended and nothing of it works. Whatever it
            # sold is credited above; what is left is a new exit, one collar wider (paper: the next call sends anew): no
            # sooner than `exit_resend_s` after the last one went out, except the first forced one (the flatten, a failed
            # stop) when the last was not, which goes at once. A flatten refused again and again is one intent every
            # `exit_resend_s`, never one every poll.
            if not never_posted and (not forced or last_forced) and p.exit_sent_at:
                since = (now - _t(p.exit_sent_at)).total_seconds()
                if since < float(self.ex["exit_resend_s"]):
                    return False
            if self._credit_earlier(p, last, held_qty):
                return True
            break
        # 2. the engine's own lots, checked against the account when it could be read
        if p.own_qty <= 0:
            p.state = "closed"
            self.store.save(p)
            return True
        if self.waits(p, held_qty):
            return False
        qty = p.own_qty
        if held_qty is not None and 0 < held_qty < qty and p.trade_id in self.in_part:
            qty = held_qty  # the record that cannot be read may say who sold the rest: what is held still goes out
        elif self._one_short_read(p, held_qty):
            return False
        elif held_qty is not None and held_qty < qty:
            p.state = "unresolved"
            self.note(p, "lot-taken-by-hand", {"account": held_qty, "own": p.own_qty})
            return True
        # 3. one collared limit sell, its id and its document saved first, in one write
        base = p.fill or 0.0
        ref = reference if reference is not None and reference > 0 else base
        doc = it.exit_intent(
            account_ref=self.account_ref,
            session=self.session,
            root=p.root,
            occ=p.symbol,
            qty=qty,
            reference=ref,
            # none for one that sent nothing
            collar_pct=self._collar(blind, len(p.exit_ids) - len(p.exit_unsent) - bool(replaced)),
            why=reason,
            attempt=len(p.exit_ids),
            forced=forced,
            now=now,
            expiry_day=expiry_day,
            decided=_t(p.exit_sent_at) if p.exit_sent_at and not p.exit_ids else None,
        )
        if str(doc["intent_id"]) in p.exit_ids:
            self.note(p, "exit-same-terms", str(doc["intent_id"]))  # the same exit again: it is read, never re-sent
            return False
        if replaced:
            # kept in the same write as the exit that takes its place: a save of its own would hold that one back, poll
            # after poll, on a disk that takes no write
            p.exit_unsent.append(replaced)
            p.notes.append([now.isoformat(), "exit-replaced", reason])
        p.exit_ids.append(str(doc["intent_id"]))
        p.exit_sent_at = now.isoformat()
        self._keep(p, doc)
        self.store.save(p)
        ack = self._post(p, doc, kept=True)
        if ack is not None and ack.refused:
            self.note(p, "exit-refused", ack.code)
        elif ack is not None and ack.flat is False:
            self.note(p, "exit-not-out-yet")  # accepted, nothing sent yet: its own record says what it did
        return False  # resolved by its own id on the next call

    def _collar(self, blind: bool, attempt: int) -> float:
        """The collar of an exit: wider on every resend, so an exit priced on a stale reference still becomes marketable."""
        base = float(self.ex["blind_collar_pct" if blind else "collar_pct"])
        return min(base * (1 + attempt), 50.0)

    def reconcile_plans(self, plans: list[OptionPlan]) -> list[str]:
        """After a restart: resolve every active plan's intents by id (read-only). Returns the trade ids still pending."""
        pending: list[str] = []
        for p in plans:
            if p.state == "entering":
                self.sync_entry(p)
            if p.state in ("open", "exiting"):
                self.sync_open(p, held_qty=self.held(p), at_arm=True)
            if p.active:
                pending.append(p.trade_id)
        return pending
