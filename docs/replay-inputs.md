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
