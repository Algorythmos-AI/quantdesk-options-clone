# The market-data and api shapes this engine expects

`HttpMarketData` (and `PipelineGet` for the scheduled jobs) never send a `feed` parameter and refuse any answer whose
`x-qd-feed` header is not `sip` or `opra`. Routes in the task's list are marked (listed); the others are what the engine
needs and are not in market-data's listed API yet.

| Route | Use |
|---|---|
| `GET /bars?symbols=&timeframe=&start=&end=&adjustment=raw\|split` | minute and daily bars; `{"bars": {SYM: [...]}, "quality": {"ok", "codes", "symbols": {SYM: {"ok", "codes"}}}, "notes": [CODE], "next_page_token": null}`; stamped `x-qd-feed: sip`. The engine reads `quality.symbols` only: a symbol not named with `ok: true` and no code is "bars not ok" and is treated as a stalled stock feed for that root (no entry; an open position exits `stock-feed-stalled`). `notes` are journaled as codes only. Bars that are no list under a symbol, or not under symbols at all, make the whole answer a failed read (every root stalled); one bar that cannot be read, or whose time no calendar holds, is left out |
| `GET /option/quote/{occ}` | the contract's latest quote, stamped `opra`, with the top-level `usable` flag; read once more just before an entry. When that read refuses the entry, the decision log keeps from the same answer `quality.codes` as received, the quote's time `t` (as its age) and `halt.state` with `halt.market_wide.halted` (as `halted`); only `usable` decides |
| `GET /option/chain/{root}?expiry=&page_token=` | Alpaca's snapshots plus `quality_failures: {OCC: [codes]}`; the engine marks a quote it failed `usable: false` and keeps its codes as received for the decision log |
| `GET /option/contracts/{root}?expiry=` or `?expiry_gte=&expiry_lte=` | `{contracts, open_interest, next_page_token}` (an execution relay) |
| `GET /halt/{symbol}` | `halted` is true for halted and unknown, with `halted_at` and `resumed_at` |
| `GET /calendar?start=&end=` | `days`, `start`, `end`, `broker_time` (null refuses the skew check); the engine asks for 7 days back and 21 ahead of today (market-data holds only 10 back and refuses a range before that) |
| `GET /snapshots`, `/corporate_actions`, `/news` | the selection jobs' inputs; Alpaca's bodies. News is internal-only: never into a page or a log line |

The engine names no feed and refuses a SIP or OPRA answer that is not stamped. `usable: true` is the only "may enter" word:
the entry needs it on the contract's own quote.

quantdesk-api: `GET /api/focus` `{"session","items":[{"symbol","rank","bias"}],"as_of"}`; `GET /api/edition/{date}?kind=options|radar`
`{"kind","session","edition"}`. Reads are signed with core's headers over the request line `GET /path?query` (key id
`api.key_id`, secret `qd_publish_key`). Pages: `POST /internal/alerts` through core's relay mode, signed with the same key.
