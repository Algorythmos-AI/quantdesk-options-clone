# The gateway shapes this engine expects (quantdesk-execution)

The engine talks to execution's intent server only through `quantdesk_options_clone.intents.HttpGateway`. Base URL and
paths are in `config/options_clone.yaml` (`gateway.*`). Nothing else in this repository reaches the gateway.

## POST {intents_path}  (default `/intents`)

Body: one intent document of core's `intent` contract (`contracts/intent.schema.json`), `asset_class: option`, `occ` set,
`account_ref: live-main`, `engine: options_clone`. The id is `ids.intent_id_for(intent, session_date)`. Sent once, never
retried by the client.

| Kind | Order | Notes |
|---|---|---|
| `entry` | `limit` buy, `tif: day`, `ttl_s` = seconds to the end of the next 2-minute bar | `protection.stop_price` is 25% under the limit: the gateway rests a single-leg stop at the broker once the entry fills (C2). |
| `protect` | `stop` sell for the open quantity | Sent when the resting stop is missing (#716). `reason_code` `PROTECT`, then `PROTECT_R1`, `PROTECT_R2`. |
| `exit` | `limit` sell, priced at the bid less `exits.collar_pct` (3%); `exits.blind_collar_pct` (10%) when no fresh bid exists | The gateway cancels the resting stop first. A resend after `exits.exit_resend_s` has `reason_code` `..._R<n>`. |
| `flatten` | the same sell, for the flatten deadline, a stop that cannot rest, an operational exit | On a contract's last trading day `reason_code` is `DNE_EXPIRY`: also send the do-not-exercise instruction (H8). |

Answers: `200/201/202 {"status": "accepted"|"duplicate"}`; `400/403/409/422 {"code": "<REASON>"}` is a refusal (the engine
logs the code and opens nothing); anything else, a timeout or a lost answer is an unknown outcome (C1). An intent that
arrives again with the same id and the same terms is a duplicate; with other terms it is refused (H3).

## GET {intents_path}/{intent_id}

```json
{"state": "unknown|pending|working|filled|partially_filled|cancelled|expired|rejected|unresolved",
 "filled_qty": 1, "avg_fill_price": 1.52, "filled_at": "2026-12-02T15:31:04+00:00", "code": null,
 "protection": {"state": "none|resting|missing|filled|given_up", "filled_qty": 0, "avg_fill_price": null, "filled_at": null}}
```

`404` means "not known yet", never "not placed": the engine sends the identical intent again within its time to live and
otherwise keeps it pending. For an `entry`, `protection` describes the stop that rode on it; `filled` means the stop closed
the position. `partially_filled` is not acted on: the engine waits for `filled` or a terminal state with `filled_qty > 0`.

## GET {reconcile_path}  (default `/reconcile`)

```json
{"as_of": "2026-12-02T15:31:04+00:00", "armed": true, "ok": true, "ledger_ok": true,
 "positions": [{"symbol": "SPY261202C00100000", "asset_class": "option", "qty": 1, "mark": 1.42, "ours": true}],
 "unknown_positions": []}
```

The account's own word, read from the broker by the gateway. The engine uses it for the flat check at 15:20 (#717): flat
means no position at all and no unknown position, and an answer that cannot be read is not flat. `armed: false` turns new
entries off (exits still go). `ledger_ok: false` is the gateway's journal chain verification failing: entries off (the
engine also verifies its own journal with `quantdesk_core.ledger.verify_chain` at arm). `unknown_positions` and any stock
position at arm turn entries off and page (C5). `mark` is the position's price per share, used only when no fresh quote
exists.
