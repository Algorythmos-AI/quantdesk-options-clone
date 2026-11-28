# The market-data and api shapes this engine expects

`HttpMarketData` (and `PipelineGet` for the scheduled jobs) never send a `feed` parameter and refuse any answer whose
`x-qd-feed` header is not `sip` or `opra`. Routes in the task's list are marked (listed); the others are what the engine
needs and are not in market-data's listed API yet.

| Route | Answer |
|---|---|
| `GET /bars?symbols=&timeframe=1Min\|1Day&start=&end=&adjustment=&page_token=` (listed) | `{"bars": {"SPY": [{"t","o","h","l","c","v","vw"?}]}, "next_page_token"}` stamped `x-qd-feed: sip` |
| `GET /quote/{symbol}` (listed) | `{"symbol","bp","ap","t"}` stamped `sip` |
| `GET /option/quote/{occ}` (listed) | `{"snapshots": {OCC: {"latestQuote": {"bp","ap","t"}, "greeks", "impliedVolatility", "dailyBar"}}}` stamped `opra` |
| `GET /halt/{symbol}` (listed) | `{"symbol","halted": bool,"halted_at","resumed_at"}` (times with an offset or null) |
| `GET /calendar` (listed) | `{"as_of","broker_time","start","end","days":[{"date","open","close"}]}`; `broker_time` is the broker's own clock, used for the skew check |
| `GET /option/chain/{root}?expiry=` (not listed) | the option snapshots of one expiry, same shape as `/option/quote`, paged, stamped `opra` |
| `GET /option/contracts/{root}?expiry=&last=` (not listed) | `{"open_interest": {OCC: n}}` |
| `GET /snapshots`, `/corporate_actions`, `/news` (not listed) | the selection jobs' inputs, the broker's shapes |

market-data listens on port 8081. An option snapshot carries `usable: bool` (market-data's quality verdict); the engine enters
only on `usable: true`.

quantdesk-api: `GET /api/focus` `{"session","items":[{"symbol","rank","bias"}],"as_of"}`; `GET /api/edition/{date}`; `GET
/api/editions/{radar|options}` (not listed) `{"edition": {...}}`, used by the pipeline check. Reads are signed with core's headers
over the request line `GET /path?query` (key id `api.key_id`, secret file `qd_publish_key`). Pages: `POST /internal/alerts` through
core's relay mode (`api.alert_relay_url`).
