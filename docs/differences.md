# Intentional differences from the paper desk (`trading-lab-research@96b66c09`)

Each difference is listed under the code of QD-DEC-0001 that explains it. A difference with no registered code is listed as
**unregistered**: it needs a record accepted before a golden replay may call it an execution difference. A difference in a
decision field fails a replay whatever it is called (QD-DEC-0001 rule 2): a decision-change code only labels it.

## Registered codes

### `option_resting_stop`
- The entry intent carries `protection.stop_price`, 25% under the entry limit; the gateway rests a single-leg stop at the
  broker once the entry fills (C2). The paper desk tried a broker stop (`broker_stop: try`) and fell back to a resting
  target.
- The resting target limit is gone. The target (`+50%`) is a software exit, as the paper desk already treated it when a
  stop rested; it is now an exit intent.
- A re-sent stop is judged on its own status (working or filled counts as resting or closed) and given 15 s before another
  is sent; only a missing or ended one is sent again.
- A stop that is missing (state `missing`, or `none` more than 15 s after the fill) is sent again as a protect intent
  (#716), at most `exits.protect_max_rerest` (3) times; then the position is closed and a page goes (the paper desk gave up
  silently and kept managing).
- A stop that filled closes the trade as `broker-stop`.

### `collared_exit`
- An entry still working 30 s after its life is withdrawn with a `cancel` intent (`ttl_s` is the backstop).
- On an expiry day every forced close, first or resent, carries `DNE_EXPIRY` (`DNE_EXPIRY_R1`, ...): an earlier exit that did
  not fill does not cost the do-not-exercise instruction.
- Every exit is a collared limit sell (3% under the bid), never a market order. The "blind" exit (no fresh quote and no
  mark for 120 s) prices on the last known price with a 10% collar. Forced exits (flatten, a stop that cannot rest, an
  operational exit, the day-loss exit) are `flatten` intents.
- A resend widens the collar (3%, 6%, 9% ... to 50%; 10%, 20% ... for a blind exit), so an exit priced on a stale reference still
  becomes marketable; the gateway may also reprice a `flatten` against the NBBO within that collar.
- An exit is read by its own id and never replaced while it works. One the gateway could not send yet (`flat: false`, or a
  passing refusal) is posted again unchanged at every poll; only a forced close takes its place, once and no wider. One
  that ended unfilled is replaced for what is left, one collar wider; a stuck one is paged after 5 minutes.
- (superseded) An exit that has not filled after 30 s was sent again at the current bid (a new intent id), instead of cancel-and-confirm
  by the engine: the gateway cancels the resting stop and any earlier exit.
- An entry whose outcome is not known is posted again only inside its time to live and while a new one would be allowed; then
  it is only read, no new entry is made, and one page goes out. A late fill is taken over. An intent of an earlier session is
  never posted again: such an exit gives way to one of today.
- One damaged plan file blocks new entries and pages, and every other trade goes on.
- Nothing exits into a halt: while the name is halted the exit is held and the resting stop stays (`exit_held_halt`).

### `blocking_quote_check`
- An entry needs market-data's `usable: true` on the option quote; absent or false refuses it (`quote-not-usable`). It is the
  only "may enter" word the engine reads.
- A `quote-not-usable` refusal says why in the signal's `contract_miss`, for the reader of the decision log only (nothing
  here is weighed, and the reason stays the one word): `codes`, market-data's quality codes for that quote as received
  (every one, in its order; null when none could be read), and `age_s`, the quote's age in seconds on the engine's clock
  when it decided (not rounded; null with no readable time). The codes are written there only, never in `why`, whose
  `codes` are the `off` gate's. Two places write it. At the chain it is the contract nearest the stock, with the chain's
  `quality_failures` codes; a halt is then its own gate (`halt` in `failed`). At the last look before an entry it is the
  chosen contract, with the codes of its own `/option/quote` answer, its age at the clock read after that answer, and
  `halted`, because that answer's `usable` covers the halt state too: `false` only when market-data says the name is
  trading and no market-wide halt is on, `true` when it says anything else, null when it does not say or could not be
  read. A stale code beside a `halted` that is not `false` is not a refusal for the quote's age alone.
- `feeds.quote_stale_flat_s: 60` is replaced by the blocking `feeds.quote_max_age_s: 5` (the config refuses more than 5):
  an option quote older than 5 s is not an entry candidate (`stale-quote`) and not a bid for an exit.
- A quote stamped ahead of the clock by more than 2 s is never fresh (#725; decision change `future_dated_quote`); the paper desk's bid read counted its negative
  age as fresh.
- A quote stamped ahead of the clock by more than 2 s is never fresh (#725); the paper desk's bid read counted its negative
  age as fresh. Nor is its bid weighed against the position mark when no bid is fresh: the paper desk's #758 form (the
  lower of bid and mark, aged by the newer) would count it, with its negative age.

### `levels_bars_quality`
- Decision change (QD-DEC-0001, registered in quantdesk-research #3). A root whose daily bars or pre-market minutes carry
  any code from market-data's per-symbol bars quality (`BARS_GAP`, `BARS_GAP_UNCHECKED`, `SPLIT_SUSPECT`), or that the
  quality block does not name at all, is dropped from the day's names at arm (journaled in `names` as
  `dropped: levels_bars_quality`, with the codes under `levels_bars_quality`) and its levels are not computed. The same
  check on the final 04:00 to 09:30 read after the open removes a name from the day and journals the codes in `premarket`.
  The paper desk computed levels from whatever bars returned. A dropped root does not count toward `names.min_names`, so
  top-up names fill its place.
- Bars quality on the session's 1-minute read is a separate, exit-side rule: a root not ok is treated as a stalled stock
  feed (no entry; an open position exits `stock-feed-stalled`).

### `flat_deadline`
- Expiry-day rules (H8), in code and not loosenable by config: on a contract's last trading day (core `is_expiry_day`) no
  opening after 14:30 and flat by 14:45 (11:30 and 11:45 on a half day, close minus 90 and 75 minutes; execution's sweep is 11:55), because Alpaca needs the do-not-exercise instruction
  before 15:00 (the gateway's sweep runs 14:55); every forced close of such a contract carries `DNE_EXPIRY`. Other days keep
  flatten 15:10 and the 15:20 check.
- The session's calendar and half day come from the broker's calendar (core `Calendar`); a day outside it is refused. The
  paper desk's table is kept only to order the daily bars, and a disagreement with the broker's calendar turns entries off (decision change `calendar_mismatch_off`).

### `unknown_position_refusal`
- A stock position, or any position the gateway calls unknown, at arm turns entries off and pages. The flat check also
  counts every position in the account (#717).

### Not applicable
- `oto_stop_leg`, `standalone_stop_after_partial`: stock behaviours. `buying_power_sizing`: the engine asks for one contract;
  the gateway may size down. A partly filled entry opens with the filled quantity once the gateway has ended the remainder.

## Decision changes registered in QD-DEC-0001

Items 1 to 4 were listed here as unregistered until QD-DEC-0001's decision-change list was accepted (quantdesk-research
#17, 2026-12-16). Each now has a code, given with the item. They are still decision fields: **a golden replay reports a
difference they cause as a failure** (QD-DEC-0001 rule 2; QD-EXP-0002 passes only 20 of 20 identical sessions). The code
labels the difference, so the parity report counts it as `excused` and the owner sees how many decisions changed on
purpose; the session still fails, because the paper desk's reference traces were recorded without these gates. The decider names the codes `shock_pause`, `halt_pause`, `expiry_cutoff`,
`quote_max_age` and `macro_row_fail_closed` in its trace when undoing one alters the bar (`decide.DECISION_CHANGE_CODES`,
`docs/replay-inputs.md`); `usable_flag` and `future_dated_quote` are registered but the decider does not name them.
1. **Shock pause** (`shock_pause`): `gates.shock_pause_min` (10) was configured and never read. After a bar whose
   range is over `shock_bar_atr` ATRs, no entry in that name for 10 minutes. Derived from the bars alone.
2. **Halt pause** (`halt_pause`): `gates.halt_pause_min` (10) was configured and never read. No entry in a halted
   name, a name whose halt state cannot be read, or one that resumed less than 10 minutes ago.
3. **Expiry-day entry cutoff** (`expiry_cutoff`) and the **5 s quote age** (`quote_max_age`) and `usable` flag
   (`usable_flag`): they flip `enter` and `reason` on a bar, so they are decision-field differences whatever execution note the trace attaches.
4. **Malformed event rows fail closed** (#725; `macro_row_fail_closed`): a macro row for today with an unreadable
   time or policy, or a date no reader can place, closes the day (`macro-malformed`); an earnings row for the name with an unreadable date closes the name.
   `events.load_rows` refuses a whole file with one bad row and the session keeps entries off.

## Unregistered (a record is needed before they count as execution differences)

Not decision fields. Where QD-DEC-0001 registers the behaviour as a decision change, its code is given with the item.
5. **Pages** go through the api's internal relay (the engine has no egress; core `Alerts.for_relay`), one page per key and New
   York day (the date is in the key, as nothing resolves a key). No dead-man ping is sent from the engine.
5b. **A lost priority-5 page turns entries off for the day** (`page_lost_fail_closed`, QD-DEC-0004, ACCEPTED): with
   core 0.3.1 that includes a page the api's relay answers 503 `PAGE_LOST`, and one sent on no channel within 60 s.
   Exits go on; the engine journals `page_lost`. The session runner pages under the role `oc-session`, the pipeline
   jobs under `oc-jobs`. Registered: the owner accepted QD-DEC-0004 on 2026-12-20.
5a. **Clock skew** (decision change `skew_enforced`): `feeds.max_skew_s` (2) was configured and never read. Local
   clock against the broker's (market-data `/calendar`); over it, or unreadable, entries are off until it is back inside
   (checked every 30 s, never a latch).
   York day (the date is in the key, as nothing resolves a key; exit-failed is keyed per trade). No dead-man ping is sent
   from the engine. There is no page spool of the engine's own: each entry and exit page writes a journal `page` row
   before it is raised, and after arm (and once a gateway that was down at arm is back) the runner sends, once, today's
   entry and exit pages that have no row: a restart between a fill or a close and its page, or a fill or close the
   restart's reconcile found. Such a page says it is late and gives the time of the fill or close (HH:MM ET).
   York day (the date is in the key, as nothing resolves a key; exit-failed is keyed per trade). Keys are joined with `-`
   (`options-clone-latched-day-<date>`, `options-clone-exit-failed-<date>-trade-<n>`) so the scrubber the api runs on
   every key leaves them whole and distinct. No dead-man ping is sent from the engine. There is no page spool of the
   engine's own and no SIGTERM drain: each entry and exit page is raised, then writes a journal `page` row, so a row
   means "queued", not "delivered"; a page the pager's full queue dropped writes none. After arm (and once a gateway that
   was down at arm is back) the runner sends, once, today's entry and exit pages that have no row: a restart between a
   fill or a close and its page, or a fill or close the restart's reconcile found. Such a page says it is late, gives the
   time of the fill or close (HH:MM ET), and goes under the original's key, so the api's once-per-day rule suppresses it
   if the original did go out. Older than this change: a close the reconcile at arm finds gets no `lot-taken-by-hand`
   page when unresolved and no name cooldown from `finish`. A prior day's plan the reconcile closes is booked and paged at
   that arm, once: an exit page is owed for each `trade_closed` row of today that has no exit page row.
5c. **A lot taken by hand** is booked as that only on two short lists of positions in a row, each a new read of the
   broker; the paper desk does it on one (`docs/gateway-contract.md`). The order service lists its own booked fills, so it
   was a sale of ours that this engine has no record of: its price is not known, and entries are off for that day.
5a. **Clock skew**: `feeds.max_skew_s` (2) was configured and never read. Local clock against the broker's (market-data
   `/calendar`); over it, or unreadable, entries are off until it is back inside (checked every 30 s, never a latch).
5b. **A restart neither tops up nor brings a name back**: a restart (this session's `names` record is already in the
    journal) once entries could have run reuses the names the session saved at its first arm (`<state>/names/<date>.json`),
    as the paper desk does from its #743, but adds no `names.top_up` name, even when a kept name now fails its checks, so
    a root dropped under `levels_bars_quality` stays out (the paper desk tops up again on a restart). A name the final
    pre-market read takes out after the open is removed from the saved file too, and a file left with no name keeps the
    session without one. A saved file that is missing or cannot be used keeps entries off for the day and pages (the
    paper desk chooses afresh); open plans are still managed, and their roots' bars are read even when the root is no
    longer a name. It is listed as not a decision field because a replay decides one session as a pure function, so a
    restart cannot appear in one.
6. **The chain-broken gate** reads core's ledger verification: the engine's own journal at arm, and the gateway's
   `ledger_ok`. The paper desk read a flag file written by a backup job. Every journal line is chained and fsynced; a failed
   write stops entries (H4; decision change `journal_fail_closed`) and exits go on.
7. **Kill files**: the root `KILL` and `var/options/KILL` reads are gone (execution owns the kill states, #709); a local
   `entries_off` file turns entries off.
7a. **No lease of its own** (the paper desk's lab #734, `dba2e9a4`, after the base of the port). The paper desk's clone
   takes a per-host lease once a session and, when it is refused or in doubt, trades exits only. Here execution owns the
   account lease (a fencing token per account, renewed on every poll): the gateway sends an entry only while it holds
   the lease, and keeps reducing risk (exit, flatten, protect, cancel) while its own lease is unexpired even when the
   lease store cannot be read; it refuses them only when another writer is known. So any lease doubt turns entries off
   at the gateway while exits go on, and two gateways cannot both enter. Two engine processes on one host are kept apart
   by the session job's exclusive lock on its state folder (`session_job.lock`, `tests/test_session_lock.py`), as the
   paper desk's job lock did; a second engine with a different state folder behind the same gateway is ruled out only
   by the host running one `session` job, and is otherwise bounded by the gateway's caps (one position per contract, the
   arming's maximum positions, the budget). An entry refused with `LEASE_*` is not re-posted; an exit, flatten or
   protect refused with `LEASE_*` is re-posted unchanged. Execution runs such a re-post again for `LEASE_EXPIRED`,
   `LEASE_NOT_HELD`, `LEASE_MISSING` and `LEASE_STORE_UNREACHABLE` only: after `LEASE_FENCED` (another writer holds the
   account) each re-post is refused again, which is harmless but does no work.
8. **The flat check** reads the gateway's `/reconcile` (see `docs/gateway-contract.md`), and says flat only on a broker
   positions read that is recent and later than the engine's last exit, a re-post included; an old read alone is asked again for up to 60 s.
   Every session that ends runs it once: in the poll at the verify time while a trade is open, otherwise after the loop
   and before `session_end`, where it only reads, writes `verify_flat` and pages, and sends no intent. `session_end`
   carries what it read as `flat_at_check` (at the time of the check, so `false` for a trade that closed a minute
   later; `null` when no check completed, with a `verify_flat_error` line).
8a. **A lot whose entry has no readable record is not taken over (named limit).** When an entry filled and its record at the
   order service answers with an error, cannot be read, is not found or gives no price, the engine does not take the lot over
   from the account's list alone. What happens: the stop that went out with the entry rests at the broker, the order service
   closes the lot itself at the end of the session, `entry-unknown-<trade>` goes out about 30 s after the entry's end, and
   `not-flat` at 15:20 and FLATTEN REQUIRED at 15:25 while the account lists it. What does not: none of the engine's own
   exits, the daily loss limit included, runs for that lot, and no new entry is made. The record, once it can be read, ends
   the limit: the trade is taken over with its true price, closed as any other and booked once. Nothing is asked of the owner
   at night. Exits without an entry price need rules that are not decided. Held by `tests/test_entry_record_never_read.py`.
8b. **An entry is never posted at or after its deadline.** The clock is read again after the last look at the quote and after
   the save, and the time to live of that first post is never more than what is left; on a disk that is slow at every save the
   document is made at most three times and then not sent (`guard-deadline-passed`, journal `entry_not_sent`). A post again
   of the same intent carries its first time to live, which the order service counts anew if it never got the first one: so
   none goes out in the last 30 s, and one just before that can work past the deadline.
9. **Data and focus** come from market-data and quantdesk-api; no request names a feed; the pipeline jobs record the stamp
   market-data gave. One chain read per finished bar (the paper desk re-read it for each signal).
10. **Entry stop level** (decision change `entry_stop_level`) is 25% under the entry limit (the fill is not known when the intent is sent); the software stop rule
    still uses 25% under the fill. The two differ by at most the 2% entry buffer, or one grid tick when the buffer
    reaches no grid price (item 15). The stop goes out to the cent and the gateway rests it rounded up
    onto the grid (1.12 rests at 1.15).
10a. **The position mark was missing until execution published it.** The paper desk reads the broker's mark of each
    position every poll and goes by it when a quote read brings no price (the "no mark for 120 s" of `collared_exit`).
    The engine kept that rule, but its account view carried no mark, so one failed quote read sold `blind` at once. It
    now reads `broker_mark` from the engine state. Absent or null still means no mark: with no quote and no mark ever seen
    the exit is blind at once, as before. As there, a mark ages from its last change. Unlike there, it is never taken as
    younger than the gateway's read of it from the broker (`broker_mark_at`): the paper desk reads the broker itself, the engine
    may be served an old read. Nor is one used whose read time is more than 2 s after the engine's clock at the state's
    answer. A mark can be null, or not usable, here for some polls; the last one then stands as an unchanged mark and
    ages. A new trade never goes by the mark of an earlier trade in the same contract. With a stale quote and a mark, the
    price is the lower of the two and the age the newer (#758); a quote is stale after 5 s here (`feeds.quote_max_age_s`),
    after 60 s on the paper desk (`quote_stale_flat_s`), so this rule applies sooner here.
10b. **A quote made while a slow poll ran is not stamped ahead of the clock.** After a slow gateway answer a live quote
    looked stamped ahead of the poll's clock and was refused by the 2 s rule of `blocking_quote_check`. It now counts as
    old as it was when its own read was asked, on the engine's clock: age 0 when it was made during that read; one stamped
    after the poll began but before its read began (an earlier read of the same poll was slow) keeps the age it had when
    asked, and the ordinary 5 s rule judges it. One more than 2 s ahead of the clock read after the answer is refused as
    before; one up to 2 s ahead of it is accepted, with age 0. Ages count from each read, so after slow polls late quotes can
    turn `quotes-unfit` on (entries off for the session) where before they were recorded as 0 s old. A quote
    stamped no more than 2 s ahead of the poll's clock, or before it, is judged on the poll's clock as it always was.
    Every other age and every time gate keeps the poll's start, as on the paper desk, whose exit has no such 2 s rule.
11. **Not ported**: the research arms and their virtual book (a shadow book may not ship), the dashboard documents, the
    paper/orders/role switches, the options-level check (the gateway's), the dry run. `scripts/gen_bs_vectors.py`, the
    long-option helpers and the paper desk's review statistics are not ported; `review.py` is new and only counts.
12. **Runner suites**: the paper desk's runner suites are carried in `tests/ported/` against a scripted market and a
    paper gateway (`world.py`): `test_options_clone_session.py` (40), `test_options_clone_arm_retry.py` (8),
    `test_options_clone_oms.py` (25), `test_options_clone_decisions.py` (10) and `test_options_clone_final_bars.py` (8),
    adapted where a code above says the engine differs. The world reads the gateway's replies through the engine's own
    parsers and fills by rule; it does not validate intent shapes, and an exit it does not fill stays working, so the
    in-session resend one collar wider is covered by `tests/test_runner_more.py`
    (`test_an_exit_that_ended_unfilled_is_replaced_one_collar_wider`), not by these suites. The gateway's intent record
    carries no fill time, so the engine dates a fill when it reads it (up to one poll late; the time stop runs from
    there). A broken log stream at arm was a gap these suites found (`connect_at_arm` printed unguarded, so arm raised and
    the session job set entries off for the day, with no page if the gateway came back at the 09:26 retry); the
    runner's line and the session job's `log` now drop a broken stream as the journal does, and the test passes. **Unregistered**: the log line for a gateway failure at arm carries the
    error's class only, where the paper desk logged its text. The fill-over-cap latch had no suite test at the base and
    is tested in `tests/test_runner_fill_cap.py`. Not carried:
    - the dashboard documents and the published-document check: not ported (item 11);
    - the paper/orders/role switches, the paper lock and the account's keys: not ported (item 11);
    - the options-level check at arm: the gateway's (item 11);
    - the feed-guard and consolidated-tape tests: market-data's (item 14); the unreachable-feed twins are carried;
    - the shared account's hand positions and stray-order reconcile: the gateway owns the account (`unknown_position_refusal`);
    - the resting target, the stop accepted or refused at the broker, the cancel-then-sell exit, the late cancel, the
      target filling as the exit fires and an unsent exit resent under a new id: `option_resting_stop`, `collared_exit`
      (an exit whose outcome is unknown is posted again under its own id);
    - the exit guard (a sell larger than the lot, exits past twice the order cap): the engine sends its own lots only and
      has no exit backstop; **unregistered** until a record says the gateway's limits stand in for it;
    - the nearest-expiry trial label of the review statistics: not ported (item 11).
13. **Replay limits**: `OptionsCloneDecider` has no fills, so it derives no open position, loss latch, pause after a loss
    or cooldown itself: the blocks the runner held come in with the plan (`state_blocks`), and a bar without one is
    decided as if free to enter. A bar is decided at its end plus 15 s, an upper bound on production's decision instant,
    so quote-age refusals and the `quote_max_age` label are timing-sensitive (see `docs/replay-inputs.md`, which also
    says when each decision-change label is written).
14. **Tests not carried**: the runner tests item 12 lists, the dry-run, shadow-role, site, scorecard,
    records, edition and replication tests, the universe-frequency script test, the host-unit tests of the selection job and
    the require-feed tests (the guard they test is market-data's now). The tests that remain are in `tests/ported/`.
15. **Entry limit on the gateway's option grid** (finding 23): the paper desk sent the ask plus 2% to the cent. The
    gateway rounds a buy limit down onto its grid ($0.05 under $3, $0.10 from $3), which could put it below the ask, so
    the limit is the highest grid price within the ask plus the buffer, or the first one at or above the ask when the
    buffer reaches none, never above the cap rounded down; a limit the cap holds below the ask is refused
    (`limit-below-ask`). It acts after the decision, on the price sent only. The limit may now sit up to one tick over the
    ask plus the buffer (about 4% at a $1 ask); a marketable limit fills at the ask or better, so the slippage measure
    moves only when the ask moves. Under about $0.66, rounding up can put the limit more than the gateway's price collar
    from mid, which the gateway refuses (`PRICE_COLLAR`); such orders did not fill before either.
16. **No entry without a tick for its stop** (finding 23): an entry whose stop, rounded up onto the grid, is not below
    its limit (premiums under about $0.20 with the 25% stop) is refused before it is sent (guard `stop-not-below-limit`),
    which the gateway would refuse as `ENTRY_STOP_NOT_BELOW`. The paper desk would have sent it. A replay trace still
    shows `enter: true` for that bar; the live journal shows `guard-stop-not-below-limit`.
17. **The day's order count leaves out intents refused before sending** (the paper desk did the same for its own guard
    from lab #737; not `order_budget_counts_intent_chain`, which is about one order carried by successive intents):
    `max_orders_per_day` counts every intent a trade posted (`seq`) less those the gateway refused before any order of it
    left (`held_back`). The gateway's codes decide it, exact codes only, per kind (`intents.REFUSED_BEFORE_SEND`):
    validation, id, arming, kill, latch, pause, time, quote and size refusals of an entry; `NO_TRADE` of an exit or
    flatten; `NO_TRADE`, `NOT_OPEN` and `STOP_NOT_RAISED` of a protect. A broker refusal, `NOT_PLACED`, `SEND_FAILED`,
    `EXIT_FAILED`, `JOURNAL_FAILURE`, `DUPLICATE_TERMS_DIFFER`, `OUTCOME_UNKNOWN`, `STOP_MOVE_*`, a passing refusal
    (`BROKER_UNREADABLE`, `LEASE_*`, run again when re-posted), an unknown code, no code, and any re-post's answer still
    count. Engine-side refusals are never posted and never counted. Posting stays bounded without the cap: one entry per
    name per finished bar, `exits.protect_max_rerest` protects (or 60 s unprotected), one exit or flatten per
    `exits.exit_resend_s`. There is no exit backstop on the count here: exits were never gated by it.
17. **A restart neither tops up nor brings a name back**: a restart once entries could have run reuses the names the
    session saved at its first arm (`<state>/names/<date>.json`), as the paper desk does from its #743, but adds no
    `names.top_up` name, even when a kept name now fails its checks, so a root dropped under `levels_bars_quality` stays
    out (the paper desk tops up again on a restart). A name the final pre-market read takes out after the open is removed
    from the saved file too, and a file left with no name keeps the session without one.
18. **A third word for `names.expiry`: `after_last_day`** (not in use: the shipped word is `nearest`, under which the engine
    asks, chooses, buys, sells and pages as before). Under it a name gets the first listed contract date within
    `names.nearest_within_days` whose last trading day is after today, by core's calendar; today's contracts are not asked
    for, and a date the calendar cannot answer for is passed over. A name without such a date is left out ("no expiry that
    trades after today within 7 days"). Every entry, sent for the first time or again, is also refused when its contract
    does not trade after today or when that cannot be told (guard `last-trading-day`). How a trade is sold does not change
    under any word. The pipeline check judges the names by the same rule. Under this word only, two pages tell of a day
    without a purchase (docs/runbooks/options-clone.md).
    Under every word: `names.expiry` has no default any more, and a configuration without it is refused at the start; and
    the plan of a refused entry keeps every code of the order service's answer, the first one first, not only that one.

## The owner's loss stops (owner decision, 2026-12-23; unregistered)

The owner arms with at most 200 for one contract, where the paper desk allows 1500. The three loss stops of
`config/risk.yaml` keep the paper desk's proportions to that figure:

- `O.day_loss_latch` 100 (750 there). At or below it, the open trade's mark included, the open trade is closed
  (`day-loss`) and no entry is made until the next session.
- `O.week_loss_latch` 300 (2250 there). At or below it, no entry is made until the next week.
- `O.drawdown_latch` 500 (3750 there), from the engine's own high-water mark. No entry until the owner clears it.

No rule of the strategy changes. The paper desk trades on past these points, so its later entries, and an exit the daily
stop makes, are differences that no `QD-DEC` code explains until a record registers them.
