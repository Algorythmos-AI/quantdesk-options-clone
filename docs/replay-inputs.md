# What `OptionsCloneDecider` reads from a replay session

`SessionInputs.plan` is the day's plan as the engine recorded it (research passes it unchanged):

```json
{"names": ["SPY", "QQQ"], "marks": {"SPY": [{"name": "PDH", "price": 99.5, "strong": false}]},
 "expiry": {"SPY": "2026-12-02"}, "contracts": {"SPY261202C00100000": {"volume": 9000, "open_interest": 4000}},
 "macro": [], "earnings": [], "halts": {}, "half_day": false, "expiry_days": ["SPY"]}
```

`bars[root]` are 1-minute bars (SPY included); `quotes[OCC]` are the option quotes over the day. Execution state (an open
position, loss latches, the pause after a loss, a cooldown) is not modelled: every bar is decided as if the engine were
free to enter. Trace mapping: one candidate per name in rank order; a signal per setup, side and level (`retest_call_pdh`)
at the bar's end; one entry decision per name and bar with a signal (`enter` for the first signal that passes every gate,
else the first refusal code with underscores), `long` for a call and `short` for a put, the stop level being the stock
price that ends the trade. Execution notes use only registered codes (`option_resting_stop`, `blocking_quote_check`,
`flat_deadline`).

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
