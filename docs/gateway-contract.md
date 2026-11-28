# The gateway API this engine speaks (quantdesk-execution)

Execution publishes it in its own repository (`docs/engine-api.md`); this page records only how the engine uses it.
`quantdesk_options_clone.intents.HttpGateway` is the one client; paths and the key id are in `config/options_clone.yaml`
(`gateway.*`). Every call is signed with core's publish signer and the machine key `qd_publish_key`: a POST over its body,
a GET over the request line `GET <path>`; each POST is signed at a later second than the last, as an identical POST in the
same second is a replay.

| Call | Use |
|---|---|
| `POST /v1/intents` | entry, protect, exit, flatten, cancel. 202 accepted, 200 duplicate, 400/401/409/422 a refusal whose first code the engine logs. Anything else, a timeout or a lost answer is an unknown outcome (C1): the identical intent is sent again within its life. |
| `POST /v1/heartbeat` | `{}` every 5 s from its own thread (30 s of silence is kill state 1 and cancels the engine's working entries). |
| `GET /v1/intents/{id}` | the intent's lifecycle: `entering`, `open`, `exiting`, `closed`, `aborted`, `absent`. `absent` and a 404 are "not known yet", never "not placed". A `protect` leg that filled closes the trade as `broker-stop`. |
| `GET /v1/state/options_clone` | the account for this engine: `armed`, `kill_state`, `ledger_ok`, positions with `protected_at_broker`, and the reconcile verdict. A kill state keeps entries off; `armed: false` too (exits still go). |
| `GET /v1/reconcile/options_clone` | the reconcile object; the flat check at 15:20 needs `clean: true` as well as no position (#717). |

What each intent does for this engine:

| Kind | Order | Notes |
|---|---|---|
| `entry` | `limit` buy, `tif: day`, `ttl_s` the seconds to the end of the next 2-minute bar (1 to 600) | `protection.stop_price` is 25% under the limit: the gateway rests the single-leg stop after the fill (C2). The engine adopts the filled quantity, not the asked one. |
| `cancel` | none | `target_intent_id` names the entry. Sent when an entry is still working 30 s after its life; `ttl_s` is the backstop. |
| `protect` | `stop` sell | `protection.stop_price` is the level to rest (the gateway never lowers one). Sent when the stop is missing (#716). `PROTECT`, `PROTECT_R1`, ... |
| `exit` | `limit` sell at the bid less `exits.collar_pct`, widening on each resend | The gateway cancels the resting stop first. |
| `flatten` | the same sell, forced | On a contract's last trading day `reason_code` is `DNE_EXPIRY` (`DNE_EXPIRY_R1`, ...): also send the do-not-exercise instruction. |

Expiry day (Alpaca asks for the instruction before 15:00 New York): no opening on an expiring contract after 14:30, flat by
14:45, the gateway's do-not-exercise sweep at 14:55. Other days keep the configured times (flatten 15:10, check 15:20).
