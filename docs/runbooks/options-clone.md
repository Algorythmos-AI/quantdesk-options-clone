# Runbook: the options clone

- **Entries off today**: read the journal's `armed` line (`off` lists the codes) and the day's `decisions/<date>.jsonl`.
  `entries_off` in the state folder turns entries off by hand (touch it); remove it to allow them again.
- **Positions no plan holds**: the account holds something the clone does not know, so nothing manages it. In the Alpaca
  app: what is open, and does it have a stop? Close it by hand, or with the gateway's flatten (kill 3, the owner's).
- **Not known whether the account is flat** / **the flat check failed**: the check at 15:20 (12:20 on a half day) had no
  answer. In the Alpaca app: is any position open? None: note it, and look for the cause after the close.
- **The account does not reconcile**: no open position was seen, but the gateway and the broker do not agree. In the
  Alpaca app: any position or working order? Then the gateway's evening reconcile says what differs.
- **Not flat / FLATTEN REQUIRED**: the account holds something at 15:20 or 15:25. Close it by hand in the Alpaca app; the
  gateway's flatten (kill 3) is the owner's. The engine never opens anything after that time.
- **Chain broken**: the journal or the gateway's ledger fails verification. Entries stay off for the day; the owner looks
  at the break before the next arming.
- **Latch**: `reset-latch day|week|drawdown "<reason>"` after the close, owner only; refused while a session runs.
- **Account file** (`account_not_configured`, page "Options clone did not start: the account file"): the session read
  no valid `/data/owner/account.yaml` (host `/srv/quantdesk/owner/options-clone/account.yaml`) and did not start. The
  journal line's `codes` says which: `ACCOUNT_FILE_MISSING`, `ACCOUNT_FILE_UNREADABLE` (a folder, or not UTF-8),
  `ACCOUNT_FILE_MALFORMED` (not exactly one key `account_ref`), `ACCOUNT_REF_INVALID` (not core's `account_ref` shape:
  lower case, 2 to 32 characters, no run of four digits). The owner fixes the file; the ref must equal execution's
  `QD_ACCOUNT_REF`. The rejected value is never logged or paged.
