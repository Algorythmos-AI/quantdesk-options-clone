# AGENTS.md: rules for automated contributors in quantdesk-options-clone

This repository belongs to QuantDesk, a live-money trading platform. It decides; it never trades. Read the org rules and
the approved plan first; where they conflict with this file, the org rules win.

## Hard rules

1. **No dummies in anything that ships.** No shadow mode, paper profile, simulator, fixture switch or dry-run flag in
   `src/`. Test doubles and synthetic data live only under `tests/`. CI asserts the image has no `tests/` and no file
   named `*fake*`, `*stub*`, `*shadow*` or `*sim*` in our code.
2. **Keys and arming are the owner's.** No agent, script or test reads, writes, prints or hard-codes a credential. This
   repository reads one secret file, `qd_publish_key`, through core's `read_secret`. No `.env` loading; no environment
   reads for secrets. The engine holds no broker key.
3. **Copy, never import, from `trading-lab-research`.** Source is read only through git, at a commit listed in
   `config/PORTED.txt`: the base `96b66c09`, or a later lab commit a pull request here ports (it adds the commit's
   `source` line and says so). Every copied file carries `# Ported from trading-lab-research@<commit> <path>; changes:
   <one line>`, naming the newest listed lab commit whose change the file carries. Nothing from its
   `research/specs/**`, `knowledge/**`, hypothesis or decision prose, setup names or headlines may be copied
   (RESTRICTED); config values are fine. Record ids of the paper desk (`DEC-`, `EXP-`, `HYP-`) never appear here.
4. **D-016.** No co-author trailer, no generated-with line, and no mention of an AI tool anywhere: commits, pull requests,
   code, docs. Author and committer `skalaliya <skalaliya@gmail.com>`.
5. **Python 3.12, `mypy --strict`, ruff, pytest, hypothesis.** Requirements are hash-locked with `uv pip compile
   --generate-hashes`; `quantdesk-core` is pinned by commit in `core.pin`. Tests run with the network blocked.
6. **The decision function stays pure.** `decide.py` imports no clock, file, network or environment reader;
   `tests/test_purity.py` scans it and runs it twice. Put anything that reads the world in the runner.
7. **Branches and releases.** Work on a branch from `origin/integration`; open the PR into `integration` only when
   `make ci` passes, let the `ci` checks pass, squash-merge. `main` is the release branch: it takes only a release PR
   from `integration`, merged by the owner with a merge commit, never squashed. The first release (#12, 2026-12-06) is on
   `main`. The host deploys by image digest, so `main` does not change what runs until the owner's `qd-deploy` (the
   first is the P5 go-live step); `qd-deploy-notify` in quantdesk-infra pages when `main`'s image is newer than the host's.
8. **One shared venv:** `../.venv`. Never create a venv per repository. Use `uv pip install`, never `uv pip sync`.
9. **Times.** Market logic in `America/New_York` via `zoneinfo`; storage in UTC ISO-8601 with an offset; never naive.
10. **Pages and pinged text carry no symbol, price or account number.** Logs are one JSON event per line.
11. **Execution differences are registered.** A behaviour that differs from the paper desk goes in
    `docs/differences.md` under its QD-DEC-0001 code, or is marked unregistered there until a record accepts it.

## Owner-only (D-030)

The owner alone opens and funds the account, holds and enters keys, sets dollar limits, and arms sessions. Agents never
see a key, reach the host or the cloud project, arm trading, or place an order.

## Layout

```
src/quantdesk_options_clone/   decide.py (pure) · runner.py · intents.py · marketdata.py · apiclient.py · ported analysis
config/                        options_clone.yaml, risk.yaml (section O), events/, the selection files
contracts/                     core's schemas and lock (vendored, never edited here)
docs/                          gateway, market-data and replay shapes; differences
tests/                         doubles, scenario helpers, ported/ (tests carried from the paper desk)
```
