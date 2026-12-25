# Runbook: the options clone

- **Entries off today**: read the journal's `armed` line (`off` lists the codes) and the day's `decisions/<date>.jsonl`.
  `entries_off` in the state folder turns entries off by hand (touch it); remove it to allow them again.
- **Not flat / FLATTEN REQUIRED**: the account holds something at 15:20 or 15:25. Close it by hand in the Alpaca app; the
  gateway's flatten (kill 3) is the owner's. The engine never opens anything after that time.
- **Disk full** (page `trade-error-<trade>`, and `manage_error` lines with an `OSError`): free space at once. The engine saves
  the plan before it sends, so an exit whose save failed is not sent in that poll; a later poll posts it though it could not
  be saved, on purpose, always under one id, and the order service works one sell of a trade at a time. That happens only in
  a poll that has no bid for the contract: with one, the poll's work on the trade ends when it cannot save the bid, and no
  exit goes out until the disk takes writes again. Until then the stop at the broker is the protection. An engine that
  restarts does not know of an exit it could not save: if that one sold, the lot is booked as taken by hand.
- **Chain broken**: the journal or the gateway's ledger fails verification. Entries stay off for the day; the owner looks
  at the break before the next arming.
- **Latch**: `reset-latch day|week|drawdown "<reason>"` after the close, owner only; refused while a session runs.
- **Account file** (`account_not_configured`, page "Options clone did not start: the account file"): the session read
  no valid `/data/owner/account.yaml` (host `/srv/quantdesk/owner/options-clone/account.yaml`) and did not start. The
  journal line's `codes` says which: `ACCOUNT_FILE_MISSING`, `ACCOUNT_FILE_UNREADABLE` (a folder, or not UTF-8),
  `ACCOUNT_FILE_MALFORMED` (not exactly one key `account_ref`), `ACCOUNT_REF_INVALID` (not core's `account_ref` shape:
  lower case, 2 to 32 characters, no run of four digits). The owner fixes the file; the ref must equal execution's
  `QD_ACCOUNT_REF`. The rejected value is never logged or paged.
