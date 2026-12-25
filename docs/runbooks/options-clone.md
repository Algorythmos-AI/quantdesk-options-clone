# Runbook: the options clone

- **Entries off today**: read the journal's `armed` line (`off` lists the codes) and the day's `decisions/<date>.jsonl`.
  `entries_off` in the state folder turns entries off by hand (touch it); remove it to allow them again.
- **Not flat / FLATTEN REQUIRED**: the account holds something at 15:20 or 15:25. Close it by hand in the Alpaca app; the
  gateway's flatten (kill 3) is the owner's. The engine never opens anything after that time.
- **Disk full** (page `trade-error-<trade>`, and `manage_error` lines with an `OSError`): free space at once. Exits
  go on, with a bid for the contract or without one, by the same rules. The best and the worst bid and the breakeven mark are
  kept in memory and saved at the next poll that can. The engine saves an exit before it sends it, so one whose save failed
  is not sent in that poll; a later poll posts it though it could not be saved, on purpose (as a rule the second poll after
  the one that decided it), always under one id, and the order service works one sell of a trade at a time. Until then the stop at
  the broker is the protection. A stop that is missing there is not sent again while the disk is full: the trade is closed
  instead, a minute after it was first missed. No entry goes out while a save fails, nor is one whose outcome is unknown posted again;
  three failed polls in a row keep entries off for the rest of the session (page `loop-error`).
  An entry that could not be saved was not sent: it ends as `rejected` at the next poll, or, when only its second save failed,
  goes out if the disk is back within its time to live and ends if not. A trade that closes on a full disk is in the journal
  and paged at once, and its plan file is written when the disk takes it: the engine saves again at every poll.
  A loss latch reached on a full disk is in force from that poll on, also when the loss has recovered since: `latched` is
  journaled and paged once, and the latch file is written when the disk takes it, with the time the limit was reached.
- **Restart while the disk is full**: free space, and let the running engine finish one good poll before you stop it. If
  it has stopped already and the journal has a `latched` row or a `latched` page went out, keep entries off by hand (the
  entries-off file, `entries_off` in the state folder) until the owner has looked. What was only in memory is lost, and
  the trade goes on from its last saved plan: a breakeven mark that could not be saved is gone, so its stop level is the
  first one again (`premium_stop_pct` under the fill) until a bid reaches `breakeven_after_pct` once more. The stop at the
  broker and every other exit are as before. The engine does not know of an exit it could not save: if that one sold, the
  lot is booked as unresolved (note `lot-taken-by-hand`, page "a sale by an exit this engine has no record of") and entries
  stay off for the rest of that day; if it did not, the engine sends an exit of its own under a new id, and the order
  service, which works one sell of a trade at a time, is what keeps the two from selling twice. A loss latch that is not
  on disk yet can be lost although the loss is real: such a lot has no price and counts as 0 in the day, the week and the
  drawdown. From the next day on entries are on again, so set the entries-off file until the owner has looked at what the
  order service's record says it sold for. The order service has loss latches of its own.
- **How an entry ended is not known** (`entry-unknown-<trade>`): the order service has no answer about an entry. Nothing has to
  be sent: the engine reads it at every poll, makes no new entry, and takes a late fill over by itself. If the account shows
  the contract and the engine does not take it over within a few minutes, look at it in the Alpaca app. With no answer all
  day, entries stay off that day; the next session ends it once the account shows none of the contract twice.
- **Whether one trade is still held is not known** (`short-list-<trade>`): the order service's list of positions misses the
  contract and is not being read anew. Look in the Alpaca app: if the contract is there, its stop should be too. The
  engine goes on by itself with the next new list; if none comes, the order service's read of the broker is what is broken.
- **A sale by an exit this engine has no record of** (`lot-taken-by-hand`): the trade is over, and its price is not known here.
  Entries are off for the rest of the day. Look up what it sold for in the Alpaca app before the next session: this engine's
  week and drawdown count it as 0.
- **Plan files unreadable** (`plans-unreadable`): the engine left each damaged `plan_*.json` in `<state>/plans` as it is and
  makes no entry until it starts with none. Every other trade goes on. A trade in a damaged file has its stop at the broker
  and the order service's own close at the session's end, but none of the engine's exits: look at the account first.
- **Chain broken**: the journal or the gateway's ledger fails verification. Entries stay off for the day; the owner looks
  at the break before the next arming.
- **Latch**: `reset-latch day|week|drawdown "<reason>"` after the close, owner only; refused while a session runs.
- **Account file** (`account_not_configured`, page "Options clone did not start: the account file"): the session read
  no valid `/data/owner/account.yaml` (host `/srv/quantdesk/owner/options-clone/account.yaml`) and did not start. The
  journal line's `codes` says which: `ACCOUNT_FILE_MISSING`, `ACCOUNT_FILE_UNREADABLE` (a folder, or not UTF-8),
  `ACCOUNT_FILE_MALFORMED` (not exactly one key `account_ref`), `ACCOUNT_REF_INVALID` (not core's `account_ref` shape:
  lower case, 2 to 32 characters, no run of four digits). The owner fixes the file; the ref must equal execution's
  `QD_ACCOUNT_REF`. The rejected value is never logged or paged.
