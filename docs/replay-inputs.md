# What `OptionsCloneDecider` reads from a replay session

`SessionInputs.plan` is the day's plan as the engine recorded it (research passes it unchanged):

```json
{"names": ["SPY", "QQQ"], "marks": {"SPY": [{"name": "PDH", "price": 99.5, "strong": false}]},
 "expiry": {"SPY": "2026-12-02"}, "contracts": {"SPY261202C00100000": {"volume": 9000, "open_interest": 4000}},
 "macro": [], "earnings": [], "halts": {}, "half_day": false, "expiry_days": ["SPY"]}
```

`bars[root]` are 1-minute bars (SPY included); `quotes[OCC]` are the option quotes over the day.

**Execution state.** A replay has no fills, so the blocks the runner derived from its state come in with the plan as
`state_blocks`: `{root: {"HH:MM": {block: value}}}`, keyed by the New York bar end, holding what the runner's decision
line recorded at that bar (`kill`, `entries-off-file`, `latch`, `off`, `open-position`, `loss-pause`, `cooldown`,
`stalled`). Each refuses its bar with production's reason (`open_position`, `kill`, ...). A bar with no recorded block is
decided as if the engine were free to enter.

**When a bar is decided.** A 2-minute bar is decided at its end plus 15 s (`LAST_MINUTE_GRACE`), on each contract's
latest quote stamped at or before that instant; a quote stamped after it, even by half a second, is not read. `now = bar
end + 15 s` is an upper bound on production's decision instant, so a quote's age in a replay is at least what it was
when production decided: quote-age refusals (`stale_quote`) and `quote_max_age` labels are timing-sensitive near the
5 s limit.

**Trace mapping.** One candidate per name in rank order. Signals are those `decide_bar`'s decision line records: a
signal per setup, side and level (`retest_call_pdh`) at the bar's end, stopping at the signal entered (a later one on
the same bar was never weighed). One entry decision per name and bar with a signal: `enter` for the first signal that
passes every gate, else the first refusal code in `REASON_ORDER` with underscores; `long` for a call and `short` for a
put; the entry level always, and the stop level (the stock price that ends the trade) and target only when it entered.

**Execution notes** use only QD-DEC-0001 codes, keyed by the name:
- execution differences: `option_resting_stop` on an entry, `blocking_quote_check` on a `stale_quote` refusal,
  `flat_deadline` on an `expiry_day_cutoff` refusal;
- decision changes, each only when it altered the bar's decision: the bar is decided again with that one change undone
  and the change is named when its trace rows (signals, `enter`, reason, side, levels) differ. A change whose gate
  refused after another had decided (a recorded block such as `open-position`, or an earlier gate in `REASON_ORDER`)
  is not named, nor is a quote limit under which the same decision is reached on another contract.
  - `shock_pause`: the pause after a shock bar refused (undone: a pause of no length; the shock bar's own gate stays).
  - `halt_pause`: a halt, an unknown halt state or a recent resumption refused (undone: the name open).
  - `expiry_cutoff`: no opening after the expiry-day cutoff (undone: not an expiry day).
  - `quote_max_age`: the 5 s quote-age limit (undone: production's 60 s limit).
  - `macro_row_fail_closed`: the event gate refused on a row it cannot read, `macro-malformed:*` or
    `earnings-malformed` (undone: that row dropped, as the paper desk skipped it; every readable row still applies).

The harness reads a decision-change note as "a registered change was in play" on that name for the whole session; it
labels a difference and never excuses one (QD-EXP-0002).

## Where the plan's marks come from, and how the harness finds the decider

Production never persisted its marks: the journal's `premarket` row keeps the pre-market high and low, nothing keeps
the named levels. Per name, production's `names` row says where its levels came from (`level_source`): `edition`, the
dashboard's options edition for the session, which the converter reads again from the session's edition copies; or
`tape`, its own daily-bar levels. For the `tape` names (and for every name of a session with no edition copy)
`scripts/replay_marks.py --session D --raw <restored>` rebuilds the marks from the daily bars the owner fetched
(`fetched/D/daily/<ROOT>.json`, 1Day, split-adjusted, 420 calendar days back as the runner loads them) and the
session's 1-minute bars (`fetched/D/bars/<ROOT>.json`, the converter's file) into `marks/D.json`, using
`levels.levels_for`, `session.premarket_range` and `session.marks` with the names and `strong` set of
`config/options_clone.yaml`. quantdesk-research's converter reads that file and refuses a session whose PMKH or PMKL
is more than 1e-4 from the recorded pre-market high and low.

`quantdesk_options_clone.replay:factory` returns `OptionsCloneDecider` on the package's configuration, so the harness
runs with the plain argument:

```bash
cd ~/Code/quantdesk/quantdesk-research && PYTHONPATH=src:../quantdesk-options-clone/src:../quantdesk-core/src \
  ../.venv/bin/qd-research --data <replay-inputs> --out <reports> --root . replay --engine options_clone \
  --decider quantdesk_options_clone.replay:factory
```
