# Security

quantdesk-options-clone is decision logic only. It reads market data and the day's focus names, decides, and posts
order intents to the execution gateway (quantdesk-execution); the gateway alone talks to the broker. The engine holds
no broker key, has no order route and places, cancels or changes no order itself.

- **One secret:** the machine key in the secret file `qd_publish_key`, read through core's `read_secret`. It signs the
  gateway calls, the api reads and the page relay. No `.env` file and no environment variable is read; endpoints and
  the key id come from `config/options_clone.yaml`.
- **Egress:** only the gateway, quantdesk-market-data and quantdesk-api, by name on the engines network. The engine has
  no internet access; pages go out through the api's relay.

This repository is proprietary (see LICENSE). Its visibility is the owner's decision: it is temporarily public while the
desk is built, so nothing PRIVATE or RESTRICTED (host details, account facts, balances, key ids, course-derived text)
may be committed.

Report a vulnerability privately to the repository owner (`skalaliya`) through GitHub's private vulnerability
reporting, not in an issue or pull request. Include no key, account number or symbol in the report.

Supported: the `integration` and `main` branches.

Controls:

- Engine side, before any entry intent (`limits.py`, `config/risk.yaml` section O): caps on contracts, premium, limit
  price, entries, attempts per name, orders per day and open positions; the local `entries_off` file (its presence
  turns new entries off); and the day, week and drawdown loss latches, written as files and fsynced before anything
  else happens (an unreadable latch file counts as in force; the drawdown latch ends only when the owner removes it).
  Entries also wait while the gateway reports a kill state, while an intent's outcome is unknown, and while the clock
  skew is over its limit. None of these ever blocks an exit.
- The gateway applies its own dollar limits and owns the desk's kill states; the engine does not read or change them.
- One session at a time (a lock; a second session exits 3), and a hash-chained journal of every intent, fill and latch.
- Build and supply chain: hash-locked requirements; gitleaks in pre-commit and CI; a CI check that shipped code holds
  no test double, shadow mode, paper profile or dry-run switch; Trivy and an SBOM on every image; the image runs as a
  non-root user (uid 10031) and is deployed by digest.
