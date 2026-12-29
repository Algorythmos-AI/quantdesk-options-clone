# Runbook: the options clone

- **Entries off today**: read the journal's `armed` line (`off` lists the codes) and the day's `decisions/<date>.jsonl`.
  `entries_off` in the state folder turns entries off by hand (touch it); remove it to allow them again.
- **No purchase today** (Telegram only, no alarm; only under `names.expiry: after_last_day`, which is not the shipped word).
  Nothing is asked of you: a trade that is open is managed and sold as on any other day. Each comes at most once a day, and
  a restart does not repeat it.
  - `no-name-<date>`, from 10:00: no name can be traded today. The journal's `names` line says why for each name
    (`dropped`), and its `premarket` line names those taken out after the open.
  - `too-dear-<date>`, after the last entry time (14:30, 11:30 on a half day): every entry tried was refused for its price.
    The plan files hold the codes: `limit-over-cap` is this engine's own limit, `SIZE_ZERO` and `CONCENTRATION` are the order
    service's.
    A contract above the engine's own price cap (`contract.max_ask`) is left out while the engine chooses: when every contract
    is, no plan is written and this page does not come; the day's `decisions/<date>.jsonl` holds the reason (`premium-over-cap`).
  - Neither comes on a day with a purchase, or while it is not known whether there was one.
- **Changing `names.expiry`**: never in trading hours. An entry the order service already has can still fill, whatever the
  word is by then.
- **Not flat / FLATTEN REQUIRED**: the account holds something at 15:20 or 15:25. Do not close it by hand, also
  when the order service does not answer. Call the lead. The gateway's flatten (kill 3) is the owner's. The engine never
  opens anything after that time.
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
- **How an entry ended is not known** (`entry-unknown-<trade>`): the order service has no answer about an entry, or its record
  cannot be read or has no price. **Nothing is asked of you at night.** The engine reads the record at every poll and makes
  no new entry. With no answer all day, entries stay off that day; the next session ends it once the account shows none of
  the contract twice.
  - If it filled all the same: its stop, sent with the entry, stays at the broker, and the engine does nothing that takes it
    away. The order service closes the lot itself at the end of the session. The engine's own exits (target, time, chart,
    daily loss, its close at 15:10) do **not** run for it while the record is missing, so a loss is held by the stop and a
    gain can be given back. When the account lists the lot at 15:20, `not-flat` goes out, and at 15:25 FLATTEN REQUIRED.
    Do not close it by hand, also when the order service does not answer. Call the lead.
  - When the record is back, at any hour and also after a restart, the engine takes the trade over with its true price and
    closes it like any other.
  - In the morning: `session_end` names the trade under `open` and `result_unknown`, and `day` is empty (`day_known` is what
    is known without it). Look up in the Alpaca app what it came to.
- **Entry outcome unknown** (`entry-outcome`, Telegram only, no alarm): the same, at 15:20, while a fresh read of the account shows
  nothing of it. There is nothing to close. The journal's `verify_flat` still says `flat: false`, because the entry has no end.
- **An entry was not sent** (`entry_not_sent`, code `deadline-passed`, no page): its time was over before it could be posted,
  because a read or the disk was slow. Nothing went out and it does not count as an order.
- **Whether one trade is still held is not known** (`short-list-<trade>`): the order service's list of positions misses the
  contract and is not being read anew. Look in the Alpaca app: if the contract is there, its stop should be too. The
  engine goes on by itself with the next new list; if none comes, the order service's read of the broker is what is broken.
- **A sale by an exit this engine has no record of** (`lot-taken-by-hand`): the trade is over, and its price is not known here.
  Entries are off for the rest of the day. Look up what it sold for in the Alpaca app before the next session: this engine's
  week and drawdown count it as 0.
- **Plan files unreadable** (`plans-unreadable`): the engine left each damaged `plan_*.json` in `<state>/plans` as it is (it is
  no JSON, or a value in it has a wrong type) and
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
