# quantdesk-options-clone

The Options Clone robot of QuantDesk, the owner's live-money trading platform. It buys one single-leg call or put at a
time by registered rules and sells it the same day. **It holds no key, talks to no broker and places no order.** It
reads market data and the day's focus names, decides, and posts order intents to the execution gateway.

Data class: RESTRICTED. Nothing from the paper desk's specs, knowledge base, hypothesis or decision prose is copied; code
and numbers are ported from `trading-lab-research@96b66c09`, plus the later lab fixes listed in `config/PORTED.txt`;
every ported file names its lab commit on its first line.

## What is in it

| Path | What |
|---|---|
| `src/quantdesk_options_clone/decide.py` | The pure decision function (a bar, the exit rules) and `OptionsCloneDecider`, the `SessionDecider` that quantdesk-research replays. No clock, file, network or environment. |
| `runner.py`, `intent_book.py`, `plan.py`, `limits.py`, `journal.py` | The session loop; the engine's record of what it asked for; its loss latches and counts; its hash-chained journal. |
| `intents.py` | Builds intents (core `intent` contract, `asset_class: option`) and posts them (`POST /intents`). Reads an intent's status and the account (`GET /reconcile`). |
| `marketdata.py`, `apiclient.py` | The only readers of quantdesk-market-data and quantdesk-api. |
| `levels`, `regime`, `setups`, `chain`, `session`, `bs`, `intraday`, `rules`, `events`, `clone_names` | Pure ports of the paper desk's analysis. |
| `select*`, `radar_*`, `universe`, `pipeline_check` | The scheduled selection and checks (06:45, 08:55 and 18:30 New York). |
| `config/`, `jobs.yaml` | The registered numbers; the schedule `quantdesk-infra` renders into timers. |
| `contracts/` | Core's schemas, vendored with their lock. `core.pin` is the core commit this repository builds on. |
| `docs/` | The gateway, market-data and replay shapes this engine expects; the list of differences from the paper desk. |
| `replay.py` | `factory()`, the decider on the shipped configuration, for `qd-research replay --decider quantdesk_options_clone.replay:factory`: the one file read of a replay, outside `decide.py`. |
| `scripts/replay_marks.py` | Writes `marks/<date>.json` for one golden-replay session from fetched daily and pre-market bars, with the engine's own level code (the marks production never persisted). Read-only; prints counts. |

## Run

```
make install     # into the shared ../.venv: hash-locked requirements, then core and research at their pinned commits
make ci          # ruff, mypy --strict, pytest (network blocked), contract lock, no-test-doubles check
make VENV=/path/to/pinned ci   # the same against a venv built exactly as ci.yml builds it, when the shared one has drifted
make image-check # docker build (needs ../quantdesk-core at core.pin), then the check that the image holds no test double
```

Commands (the image's entry point): `init-journal` (once: writes the journal's genesis line; a session refuses to start without it), `session`, `review`, `reset-latch KIND REASON`, `radar-select`,
`pipeline-check pre-open|after-close`. Exit codes: 0 done or no session today, 2 could not start, 3 another session holds
the lock. A job that finds an input missing never exits 0.

## How it is deployed

One machine key id, `options-clone-1`, serves the gateway and the api's page relay (secret `qd_publish_key`). The owner registers it in
execution's `qd_engine_keys` and in the api's `scopes.json` with the `alerts` scope plus the ingest scopes.

The account label every intent carries is the owner's, not the image's: the session reads `/data/owner/account.yaml`
(one line, `account_ref: <ref>`, core's `account_ref` shape: a name, never an account number), mounted read-only from
`/srv/quantdesk/owner/options-clone/`. It must equal execution's `QD_ACCOUNT_REF` (the gateway refuses any other ref,
`ACCOUNT_REF_MISMATCH`). Without a valid file the session does not start (exit 2, a priority-5 page, the code in the
journal). The pipeline jobs do not read it.

An image, `ghcr.io/algorythmos-ai/quantdesk-options-clone`, built by CI and pinned by digest in the job summary.
At P5, `quantdesk-infra` will render `jobs.yaml` into systemd timers; until then the schedule is parked there
(`jobs/parked/options-clone.yaml`) and no unit runs. It will run the image with the mounted data folder `/data` and the
one compose secret, `qd_publish_key` (the machine key: it signs the gateway calls, the api reads and the page relay). The image runs as uid 10031. The engine has no internet: it reaches the gateway,
market-data and the api, by name. Deploys are refused while a session runs.

No environment variables: the gateway, market-data and api endpoints and the key id come from `config/options_clone.yaml`;
the one secret is the file `qd_publish_key`.

## Branches and releases

`integration` is the default branch: branch from `origin/integration`, open the PR into `integration`, let the `ci`
checks pass, squash-merge. `main` is the release branch: it takes only a release PR from `integration`, merged by the
owner with a merge commit, never squashed. The first release PR (#12, 2026-12-06) was merged as `c4f2d8d`. The host
has not deployed this engine: the first deploy is the P5 go-live step, by digest, so `main` does not change what runs
until then; quantdesk-infra's `qd-deploy-notify` compares the host against the `:main` tag.

## What it never does

- Place, cancel or change an order, hold or read a broker key, or reach a broker host.
- Name a data feed: market-data names SIP for stocks and OPRA for options, and the engine refuses an answer that is not
  stamped with one of them.
- Read the kill switches of the desk (execution owns them); it keeps one local `entries_off` file.
- Ship a shadow mode, a paper profile, a simulator, a dry-run flag or a fixture switch. Test doubles are under `tests/`.
- Put a symbol, a price or an account number in a page or a log line that is paged.

## Status

Core is pinned at `3285dcd` (tag `v0.3.1`).

GitHub Actions runs on every push and pull request: the `ci` workflow (jobs `test` and `image`) is the required check.
Not deployed (P5-gated): its jobs are parked in quantdesk-infra `jobs/parked/options-clone.yaml` until P5. Golden
replays begin at 20 sessions; the first clone replay is on 2026-12-18. The gateway, market-data and api shapes in
`docs/` are what this engine expects; the owning repositories provide them.
