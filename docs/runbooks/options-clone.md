# Runbook: the options clone

- **Entries off today**: read the journal's `armed` line (`off` lists the codes) and the day's `decisions/<date>.jsonl`.
  `entries_off` in the state folder turns entries off by hand (touch it); remove it to allow them again.
- **NOT FLAT / FLATTEN REQUIRED**: the account holds something at 15:20 or 15:25. Close it by hand in the Alpaca app; the
  gateway's flatten (kill 3) is the owner's. The engine never opens anything after that time.
- **Chain broken**: the journal or the gateway's ledger fails verification. Entries stay off for the day; the owner looks
  at the break before the next arming.
- **Latch**: `reset-latch day|week|drawdown "<reason>"` after the close, owner only; refused while a session runs.
