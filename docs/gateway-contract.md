# The gateway API this engine speaks (quantdesk-execution)

Execution publishes it (`docs/engine-api.md`, execution `feat/foundation` 6f20c22); this page records how the engine uses it.
`quantdesk_options_clone.intents.HttpGateway` is the one client; paths and the key id are in `config/options_clone.yaml`
(`gateway.*`). Every call is signed with core's publish signer and the machine key `qd_publish_key`: a POST over its body,
a GET over the request line `GET <path>`. **A POST signature is accepted once**: every post, retries included, is signed at
a later second than the last.

## Answers and what the engine does with them

| Answer | Engine |
|---|---|
| 202 accepted; 200 `duplicate` | taken. An exit or flatten accepted with `"flat": false` could not go out yet, and the gateway does not try it again by itself: while the intent lists no leg, the engine posts the identical intent again at each poll, never a wider one. A forced close (`flatten`) takes the place of such an exit, once. The gateway sends one sell of the two, as a rule the new one's. On one narrow path it runs the old one instead: both held because its database was away, the trade's file not written when the new one came, and then a restart of the gateway. The engine reads both, and books what the old one sold once. |
| 200 `already_protected` (a `protect` at the stop the trade has), or 422 `STOP_NOT_RAISED` | the stop stands: not a failed attempt, not counted toward the re-rest limit. The engine still trusts the account's `protected_at_broker` over that answer: a position it reports unprotected for 60 s is closed (`protect-failed`). |
| 422 `STOP_MOVE_DEFERRED` | remembered by the gateway; the engine never posts that protect again. |
| 400, 409, 413, 422 | a refusal: its codes are logged. A re-post gets the same refusal, so the engine does not re-post an entry. |
| 422 `BROKER_UNREADABLE`, `EXIT_FAILED`, `LEASE_*` on an exit, flatten or protect | passing: the identical intent is re-posted (re-signed) and the gateway runs it again. |
| 401 `REPLAYED` or `UNAUTHENTICATED` | never final: re-post, signed at a later second. |
| 503 `OUTCOME_UNKNOWN` (an entry) or `UPSTREAM_UNAVAILABLE` | unknown outcome, and no new entry is made until it is known. The same entry is re-posted (200 `duplicate` once it works; 422 if it never took) only until 30 s before the end of its own time to live and only while a new entry would be allowed: the gateway runs an entry it never got as a new one, however old. After that the engine only reads it, sends no cancel for it, and pages once (`entry-unknown-<trade>`), also when its record answers with an error, cannot be read or gives no price. A record that shows up ends the wait: a fill is taken into the plan and closed like any other. With no record (404) it ends in a later session at the earliest, when the gateway refuses its id (`INTENT_NOT_TODAY`), once two answers of the state in a row show none of the contract. |

Refused before send (the day's order count, `intents.REFUSED_BEFORE_SEND`): the engine does not count toward
`max_orders_per_day` an intent refused with only these codes, so the gateway must return them only on paths where
nothing of that intent has gone to the broker. For every kind: the arrival codes (body, authentication, id, intent
validation, session date, account ref). For an entry, also the arming, disarm, kill, latch, pause, lease-held, time,
quote, size and entry stop and side codes of the guard, all checked before the order is placed. For a protect,
`NO_TRADE`, `NOT_OPEN` and `STOP_NOT_RAISED`; for an exit or flatten, `NO_TRADE`. A code given after a broker call,
or one the gateway runs again on a re-post (`BROKER_UNREADABLE`, `EXIT_FAILED`, `LEASE_*` on a reducing kind), is
counted. Moving one of the listed checks after the send is a change to this contract (checked against execution at
`a6a63cf`).

Refusal codes the engine may see (logged, none is a disarm): `ENTITLEMENT_LOST`, `PAGE_LOST` (entries paused by themselves),
`BROKER_REJECTED_<status>`, `NOT_PLACED`, `NO_TRADE`, `EXIT_FAILED`, `NOT_OPEN`, `STOP_MOVE_REFUSED`, `NO_SUCH_INTENT`,
`NO_WORKING_ENTRY`, `CANCEL_NOT_SENT`, `SELL_REFUSED_REPEATEDLY`, and the arming, kill, latch, quote, size and id families.

## Reads

- `GET /v1/intents/{id}`: the intent's **own** record: `status`, `codes`, `state` and the legs it caused. An entry lists its
  stop leg (`kind: protect`, state `oto_leg`, with `stop_order_id`); an exit, flatten or protect lists the sells and stops sent
  because of it, with state `working` while one is live and `done` once all ended; a cancel lists none. `filled_qty` is what
  its own legs sold. The engine reads each exit, protect and cancel by its own id; `absent` and an unknown outcome are never
  "not placed".
- `GET /v1/state/options_clone`: `armed` (excludes pauses), `entries_off_codes` (pauses that end by themselves), `kill_state`
  (an integer 0 to 3; above 0 keeps entries off), `ledger_ok`, positions with `protected_at_broker` and, when the release publishes
  it, `broker_mark` (the broker's own current price of the position; absent or null: none) and `broker_mark_at` (when the gateway
  read it from the broker, never when it answered; a price without it is not used, nor one whose time is more than 2 s after
  the engine's own clock at the answer), and the reconcile verdict. A state the engine cannot read is one gateway fault for
  that poll, as a failed read is, and never anything else: `positions` that is not a list (no position is an empty list), a
  position row that is not an object, a row that names no contract (an `occ` that does not read as a contract's name, a space
  on it included; a stock row, whose `occ` is null, goes by any `symbol` that is not blank), a `qty` that is not a finite whole
  number (text, a fraction and `true` are not one), an `as_of` that is not a time with its offset, a `kill_state` that is not a
  finite number. An unreadable `broker_mark` or `broker_mark_at` only means no mark, and an unreadable `positions_read_at` only
  that the time is not known: the state is read.
- Any answer of the gateway that is nested too deeply to decode is unreadable, as one that is not JSON; so is one of
  market-data (a failed read there). An intent's record or a reconcile answer of the wrong shape (`codes` or `legs` that is
  not a list, a quantity that is not a number, a lot that was sold without a price above 0) is a failed read of it. An
  entry's or a protect's record like that holds no exit back: what it still says is used, the exit goes out on its own rules
  (the gateway never sells more than it holds), and `record-unreadable` is paged once a trade, in the same poll. A record of
  the entry or of a stop that is not found (404) counts as one that cannot be had when the account holds none of the
  contract: the trade waits, and no stop is sent. A stop whose post was never acknowledged (no answer, or a refusal) holds it
  only on its own day: from the next session's arm on, with the entry's record good, two short lists in a row decide. A lot
  is booked as sold without a record (`lot-taken-by-hand`, and no new entry that day) only when two answers of the state in a row, each with a later `positions_read_at` than the one
  before, list fewer contracts than the engine's; on one such list nothing is sent and nothing is booked, and an answer
  without that time counts for none (named limit: an older release never gives it, so there such a trade stays open and is
  paged at 15:20; the order service that gives it is released before this engine). The arm's read counts as one of the two;
  the flat check's own read and that of a later try of the arm, each in the same poll as another, do not. A short list whose read time stands still holds the exit
  back without limit: after 5 minutes one page says so (`exit-failed` when an exit is out, else `short-list`), then those of 15:20
  and 15:25. With a record that cannot be read and a part of the
  lot still held, the exit goes out for what is held. An exit the gateway refuses with `NO_TRADE` needs only one such list,
  on purpose: the refusal is the second word. The record of an exit that went out is not guessed at: no new exit is sent
  until it can be read, with the same page; but when it has ended and only its `codes` are damaged, its legs say what it
  sold, and the engine goes on from them. The record of
  an exit before the last one (it ended, or a forced close took its place, and the gateway sends no second sell beside another's) holds back no
  close: when it cannot be had, or gives no price for what it sold, the next exit goes out for what the account holds, and with
  none held the trade waits for that record. A held exit is not posted again, nor replaced, for a trade that waits, and on one
  short list it is posted again but not replaced. An exit of an earlier session is never posted again (the gateway takes an id on
  its own day only): not found, held or still working, it gives way to one new exit of today, for what the account holds. That a forced close took the place of a held exit is saved with that close, in
  one write. While the account, read in the same poll, holds none of the contract, nothing is
  sent and nothing is booked for such a trade: it is over, and how it ended is in the record. The first record that can be
  read books it. Until then it stays open in the books (no new entry), is named in the page of the flat check at 15:20 and in
  `not-booked-<trade>` at the session's end, and counts at its stop in the `day` of `session_end`, which names it in `result_unknown`; a result that no figure can stand for makes `day` null, and `day_known` is the day without it. The page to close by hand
  at 15:25 leaves it out only while the reconcile is clean and both reads of the broker in the flat check were proven recent.
  While an exit's record cannot be read, `exit-failed-<trade>` goes out after the same 5 minutes as for one that does not fill.
  No answer at all (a failed request, an error status, an answer that is no record) for an entry or a protect is the same
  thing, except at the arm, which is tried again; for an exit that went out it waits for the next poll, without that page.
- An error that no one expected, at one trade, is journaled (`manage_error`) and paged once a trade (`trade-error-<trade>`): the next
  trades and the flat check still run in that poll, which then counts as failed. A reconcile read that breaks in any way at 15:20
  is not clean: the check is written as not flat and paged in that poll.
- Named limit: one position row whose name does not read as a contract makes the whole state unreadable, also beside a good row
  of the contract held, so the exits of that poll wait. The gateway does not send such a row.
- Named limit: bars of one symbol that cannot be read (no list under its name) make market-data's whole bars answer a failed read,
  so an open trade in any other name is closed too, `stock-feed-stalled`, as after any failed bars read. No page says that the
  bars were the cause: the owner gets the trade's ordinary exit page, `exit-<trade>`, "Options clone exited", priority 3, once
  the exit has filled (or `exit-failed-<trade>`, priority 4, while it does not fill). The reason is in the journal's
  `trade_closed` record.
- `GET /v1/reconcile/options_clone`: the reconcile object; the 15:20 flat check needs `clean: true` and no position (#717),
  and in the state answer a `positions_read_at` (when the gateway last really read the broker's positions) at most 10 s before
  `as_of` and not from before the engine's last exit was sent, or sent again unchanged (both times are in the plan file, so also after a
  restart). The reconcile object's own `as_of` (the broker view the verdict was
  made on; the route does not say when it answered) is held to the same: its age is taken against the state's `as_of`, plus the
  time that passed between the two reads. Absent (an older release), null or unreadable: not proven flat,
  with the page the check has for an account that is not flat. When only the age of either (or one from before the last
  exit) is in the way, the engine asks again at each poll for at most 60 s before it pages; a restart does not begin the 60 s
  again. They are measured with a monotonic clock, so setting the time of day changes them only through a restart, and then never
  to more than 60 s. Named limit: whether a read is later than an exit is told on the host's time of day, so a clock set by some
  30 s between the two can make an old read look later (or a new one earlier: that only waits, then pages). The release that sends it goes out before this engine.
- `POST /v1/heartbeat`: `{}` every 5 s from its own thread.

## What each intent does for this engine

| Kind | Order | Notes |
|---|---|---|
| `entry` | `limit` buy, `tif: day`, `ttl_s` 1 to 600 | `protection.stop_price` 25% under the limit; the gateway rests the stop after the fill. The engine adopts the filled quantity. |
| `cancel` | none | `target_intent_id`; sent when an entry still works 30 s after its life. `ttl_s` is the backstop. |
| `protect` | `stop` sell | raise-only at the gateway; sent when the stop is missing (#716), `PROTECT`, `PROTECT_R1`, ... |
| `exit` | `limit` sell at the bid less the collar | one exit at a time; a replacement only after the earlier one ended unfilled or was refused, one collar wider (an exit that sent nothing and was replaced by a forced close widens nothing), and no sooner than `exits.exit_resend_s` after the last one went out. |
| `flatten` | the same, forced | replaced at once when it ended; on an option's last trading day `reason_code` is `DNE_EXPIRY` on every attempt (the gateway matches it exactly): the gateway sends do-not-exercise at once. |

Expiry day, measured from the close: no openings at close-90, flat at close-75, do-not-exercise at close-65 (14:30, 14:45,
14:55; on a half day 11:30, 11:45, 11:55). Other days keep the configured times.
