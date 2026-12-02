# otpu-server: the card behind an HTTP API

`otpu-chat` runs a model on the card from one terminal. This serves the same model to
anything that speaks HTTP: an OpenAI SDK, LangChain, OpenWebUI, a curl script, another
service.

```sh
otpu-server --model lfm2                      # the card, on 127.0.0.1:8080
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"hello"}]}'
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="unused")   # no auth by default
client.chat.completions.create(model="LFM2.5-230M",
                                messages=[{"role": "user", "content": "hello"}])
```

On Windows: `win_test\scripts\start_server.ps1` (see below). Nothing in `opentpu/` is
modified; the Windows shims are installed before `opentpu.host` is imported, as every other
otpu-win tool does.

## Why a queue and not a pool

The card is the constraint, and it is a hard one:

- one model image in its 4 GiB of DRAM, and a second model means reloading the first
  (seconds to minutes: the weights are quantized and the image assembled);
- one KV cache, and **nothing exports it** -- there is no way to copy a context off the card
  and back, so a second conversation cannot take over while the first keeps its memory.

So two inferences cannot overlap. What the server adds over a plain `otpu-chat` is the
scheduling around that fact, and the HTTP surface:

| | |
|:--|:--|
| **Serial execution** | one turn on the card at a time; others wait in a queue |
| **Sessions** | a `session_id` keeps its KV cache pinned, so a conversation continues without re-reading its history |
| **Fairness** | FIFO within a session, so one client's long stream does not starve another's short request |
| **Idle eviction** | a session idle past `--session-ttl` gives up its cache; the next turn to it replays its history into a fresh one |
| **Backpressure** | `--max-queue` waiting requests, then HTTP 429 -- the honest answer when the card is the bottleneck |
| **Cancellation** | a client that disconnects mid-reply stops the turn at the next device run, keeping what was generated |
| **Safety** | the card's exclusive lock (`opentpu.host.runstate.DeviceLock`, the one `otpu-lock` takes) is held for the life of the process |

A turn that had to rebuild its session's cache pays a prefill of the whole history -- the
same cost `otpu-chat` pays when its chat template rewrites the history. Sending the full
message list every request (what OpenAI clients do) is what makes the cache usable: only the
new turns are prefilled.

## API

### OpenAI-compatible

| Route | |
|:--|:--|
| `GET /v1/models` | the served model |
| `POST /v1/chat/completions` | messages in, a reply out; `stream: true` gives SSE |
| `POST /v1/completions` | a prompt in, a completion out (the same path) |
| `DELETE /api/v1/tpu/sessions/<id>` | forget a session |

Request fields honoured: `messages`, `max_tokens` / `max_completion_tokens`, `temperature`,
`top_p`, `top_k`, `seed`, `repetition_penalty`, `stream`. Anything else is ignored, as
OpenAI's own servers ignore what they do not implement.

**The session** is the one thing that is not in the OpenAI schema: put the id in the
`X-Session-Id` header, or in the body's `user` field. Without one a request carries no handle
of its own -- but it is not re-prefilled from scratch either: the prompt is rendered from its
`messages` (`system`, `user` and `assistant` all reach the model's chat template, in order) and
compared against the tokens the card already holds, so a client that re-sends its conversation
pays only for what it added.

Two things follow from that, and both bite an agent harness:

- **`--cap` is the whole conversation, not the reply budget.** A 4 KB system prompt plus a few
  turns is already ~2,000 tokens; at the default `--cap 2048` the reply is cut after a dozen
  tokens (`finish_reason: "length"`). Use `-Cap 8192` for a harness (`--cap` costs ~10 KiB of
  DRAM per token: 8,192 is ~63 MiB more than 2,048).
- **Prefill is quadratic on this card**: 700 tokens ≈ 2 s, 2,000 ≈ 20 s. Reuse is what keeps a
  turn under a second, which is why the cache rewinds to the common prefix instead of resetting
  when a re-render does not continue it token for token (LFM2.5 opens a reply with
  `<|startoftext|>`, which the template never writes back).

### The board's own numbers

| Route | |
|:--|:--|
| `GET /health` | liveness, no auth |
| `GET /api/v1/tpu/status` | the model, the image, the board (temperature, power, DRAM bandwidth, per-unit utilization), the queue, every session, and the journal. On Windows the board block also carries `dma_retries` and, once one happens, `sample_errors` / `sample_last_error` |
| `GET /api/v1/tpu/sessions` | the same queue view |
| `GET /api/v1/tpu/logs?limit=N` | the last N turns' input and output, from memory |

`dma_retries` is the link-health number: transfers the XDMA driver dropped and the transport
repeated (1359 `ERROR_INTERNAL_ERROR`). It is normal for it to be a small nonzero number -- the
board's baseline is about one in 8,000 transfers, all recovered by a single retry, so a turn is
never lost to it. Watch its *rate*: if it drops below ~1 in 1,000, the driver is degrading.
`win_test/scripts/card_diag.py` separates card, link and driver in one run.
| `GET /metrics` | Prometheus: `otpu_requests_total`, `otpu_queue_depth`, `otpu_tokens_total`, `otpu_board_temperature_celsius`, `otpu_board_dram_bandwidth_gbs`, `otpu_sessions_pinned`, ... |

### In Postman

`postman/` holds the same routes as a collection that judges itself: 6 folders, 16 requests,
53 `pm.test` assertions. Import `otpu-server.postman_collection.json` and
`otpu-server.postman_environment.json`, pick the environment, then run 00 → 15 in order
(05 → 06 are the two halves of the session test: 06 rebuilds its history from 05's real reply).
`{{model}}` is filled in by request 01, so it can be left empty -- the server falls back to
`--model` anyway. See [postman/README.md](postman/README.md) for the per-request expectations,
and for the five things that look like bugs and are not: the concurrency staircase, a rebuilt
KV cache on a template that has no stable prefix, Postman's own request timeout, a system proxy
eating `127.0.0.1`, and what an SSE body actually looks like in the response pane.

### What was asked and what was answered

An access log says a request happened. It cannot answer "what did that client actually send,
and what did the card actually reply", which is the question you have when a user reports a
bad answer. So every turn is recorded in the **journal**: one JSON object per line, appended,
in `win_test/logs/otpu-server.jsonl` (or `--log-file`).

```json
{"id":"chatcmpl-74dc28af36f94cefb9fd89a0","ts":"2026-10-12T17:40:21.094",
 "endpoint":"/v1/chat/completions","session":"1ab39cc0…","model":"LFM2.5-230M",
 "stream":true,"client":"127.0.0.1",
 "input":[{"role":"user","content":"Count: one two three"}],
 "output":"It seems like your question is a bit unclear or","status":"ok","error":null,
 "queue_s":0.0,"tokens":{"prompt":14,"completion":10,"total":24},
 "timing":{"prefill_s":0.056,"ttft_s":0.057,"decode_s":0.144,"tok_per_s":69.435},
 "finish_reason":"length","context":23}
```

- Every turn passes through one place (`Api.chat`), so streaming and plain turns are recorded
  alike, and a turn that raised or was cut short is on the record with its reason and
  whatever partial reply it produced.
- `status` is `ok`, `cancelled`, `empty` or `error`. `empty` is its own state on purpose: a
  turn that returned nothing looks like a success in an access log, and that is exactly the
  sort of thing the journal exists to make visible.
- Each text field is cut to `--log-max-chars` (4000) with a `...(+N chars)` marker, and the
  file is rotated once past `--log-max-bytes` (32 MiB). The console gets a two-line preview
  per turn instead, so a long run stays readable:

```
otpu-server: [a31d15b1] /v1/chat/completions sid=623a5b62…  in: The capital of France is
otpu-server: [a31d15b1] out: The capital of France is **Paris**.  (9tok 0.06s prefill ttft 0.06s 69.4/s stop)
```

- `--no-log-console` keeps stdout to the access log; `--log-file off` keeps it on the
  console. `/api/v1/tpu/logs?limit=50` serves the in-memory tail (the last `--log-keep`,
  200, turns) for a running server, which is enough for a dashboard without reading the file.

## Serving beyond this machine

```sh
otpu-server --host 0.0.0.0 --api-key "$(openssl rand -hex 24)"
```

`--api-key` is repeatable; a client sends `Authorization: Bearer <key>`. **Without a key the
server is open** -- fine on 127.0.0.1, not fine on a network. An empty `--api-key` is
refused at startup rather than silently opening the port.

A long reply is a long-held connection; put a reverse proxy in front of it if you need TLS,
and give the proxy a read timeout above your slowest prefill (a 512-token prompt is seconds
on the card).

## Options

Anything in the table can also come from `OTPU_SERVER_<NAME>` (upper case) or from
`otpu_server.json`; the command line wins.

| Option | Default | |
|:--|:--|:--|
| `--model` | `qwen3` | a short name, or a checkpoint directory |
| `--backend` | `board` | `board`, `board-sim`, `isa`, `rtl` |
| `--dev` | `0` | the XDMA device (`/dev/xdma0` on the card host) |
| `--host` `--port` | `127.0.0.1` `8080` | |
| `--api-key` | none | repeatable; bearer auth |
| `--cap` | `2048` | KV cache capacity in tokens |
| `--max-new` | `512` | the ceiling on a reply's length |
| `--session-ttl` | `900` | seconds an idle session keeps its cache |
| `--max-sessions` | `8` | how many may hold a cache |
| `--max-queue` | `64` | waiting requests before 429 |
| `--lock-wait` | `0` | seconds to wait for the card if a tool holds it |
| `--timeout` | `1800` | a request's ceiling (prefill + decode) |
| `--greedy` `--temperature` `--top-p` `--top-k` `--seed` | the model's `generation_config.json` | sampling defaults a request may override |
| `--think` | off | Qwen3 / Qwen3.5 thinking mode |
| `--log-file` | `win_test/logs/otpu-server.jsonl` | the journal; `off` for console only |
| `--log-console` / `--no-log-console` | on | echo each turn's input and output on stdout |
| `--log-max-chars` | `4000` | cut each recorded text field here |
| `--log-max-bytes` | `33554432` | rotate the journal past this |
| `--log-keep` | `200` | turns kept in memory for `/api/v1/tpu/logs` |

`OTPU_SERVER_DEBUG=1` logs why a turn stopped (client gone, deadline) to stderr.

## Windows

```powershell
# the card, on this machine
.\win_test\scripts\start_server.ps1 -Model lfm2 -Port 8080

# serve the network with a token
.\win_test\scripts\start_server.ps1 -Model qwen3 -Bind 0.0.0.0 -ApiKey my-secret

# record every turn somewhere else, and keep stdout to the access log
.\win_test\scripts\start_server.ps1 -Model lfm2 -LogFile D:\logs\tpu.jsonl -NoLogConsole

# start it, check it end to end, stop it
.\win_test\scripts\start_server.ps1 -Model lfm2 -Backend isa -SmokeTest
```

The script finds the interpreter that has numpy and transformers, puts the repository,
`otpu_server` and `win_test` on `PYTHONPATH`, points `OTPU_MODELS_DIR` at
`win_test\models`, and passes the rest through. Run it as Administrator if the card's device
interface needs it.

Short names resolve against `OTPU_MODELS_DIR`, then `win_test\models`, then the
repository's `models\`; a path is always taken as given.

## Checks

With a server running:

```sh
python otpu_server/tests/test_api_live.py --url http://127.0.0.1:8080
```

29 checks over HTTP, the way a client sees it: a completion, usage and finish reasons, a
second turn on a session (asserting the second prefill stays small, which is what proves the
KV cache is being reused), streaming to `[DONE]`, three concurrent requests all answered, the
status, metrics and logs routes -- including that the journal's recorded input and output are
the exact text that was sent and returned, and that a refused request is on the record with
its reason -- and the 400 / 404 on bad input.

Two more, neither needing a card:

```sh
python otpu_server/tests/test_session_logic.py    # 18 checks: the session bookkeeping
python otpu_server/tests/test_journal.py          # 49 checks: what a record must contain
python otpu_server/tests/test_turn_shape.py       # 10 checks: what the model is actually fed
```

`test_turn_shape.py` is the one that would have caught the harness bug: it asserts that a
request's `system` prompt and earlier `assistant` replies reach the chat template with their
roles, that the turn to answer is only the client's last `user` message, and that a new
session takes the cache over instead of resetting the engine eagerly.

`test_session_logic.py` covers the decision that makes a served conversation cheap -- given
what the cache holds and what a client sends, does the request continue that conversation
(feed one turn) or rewrite it (rebuild)? It is pure logic, so it runs in a second instead of
a model load.

`test_journal.py` covers the record itself: input and output survive a round trip, long text
is clipped instead of filling the disk, an error and a cancellation are on the record with
their reason, an empty reply is marked as such rather than passing for a success, the file is
appended to across a restart and rotated past its cap, and an unwritable path disables the
journal instead of taking the server down.

## Measured on the card

YPCB-00338, build B (`79c5707a`), 133.33 MHz, LFM2.5-230M int8, `--backend board`:

| | |
|:--|:--|
| model load | ~24 s (LFM2.5-230M), ~54 s (Qwen3-0.6B) |
| decode, 3-turn conversation | 55-61 tok/s end to end |
| TTFT | 0.08-0.11 s |
| 5 concurrent requests | 0.63 / 1.04 / 1.41 / 1.82 / 2.27 s -- the even staircase of one card taking them in turn |
| KV cache across a session | prefill 14 -> 15 -> 17 prompt tokens over three turns |
| telemetry while decoding | 58-60 °C, 2.1 GB/s DRAM, RUNNING 13% / MXU_BUSY 13% / MXU_MAC 12% / DRAM_WAIT 0% |
| with the journal on | 51-73 tok/s over 20 turns, no turn dropped, 0 records lost |

**Not every model can reuse the KV cache across turns.** `Chat` re-renders the whole history
through the model's chat template on every turn, and the cache is only reused when that
rendering starts with the tokens already on the card. Measured here:

| model | thinking off | thinking on |
|:--|:--|:--|
| LFM2.5-230M | prefix stable, cache reused (11 -> 15 tokens) | same |
| Qwen3-0.6B | **prefix changes** after the assistant turn, cache rebuilt (14 -> 29) | prefix stable, cache reused (10 -> 25) |
| Qwen3.5-0.8B | **prefix changes**, cache rebuilt | **prefix changes**, cache rebuilt |

A rebuild is correct behaviour, not a bug -- the reply is still coherent, because `Chat`
feeds the whole rendered history into a fresh cache -- but it costs a prefill of the
conversation instead of one new question, which is why Qwen3 multi-turn feels slower than
LFM2.5 on the same card. The journal records which happened per turn in `kv_rebuilt`, so
this is visible in `/api/v1/tpu/logs` rather than something to guess at.

On the ISA simulator the same 29 checks take 83 s for the three concurrent requests where the
card takes 0.4 s -- which is why the simulator is for correctness and the card for speed.

The journal earned its keep on the card run: it showed a turn recorded as `ok` with an empty
output and no tokens -- a client re-asking a question it had already asked got an empty 200.
`_pending` treated "no new user turn" as "nothing to do", which is right for a client
replaying the conversation but wrong for a client asking again. It now decides by the last
message: a list ending on the assistant turn we produced is a replay and feeds nothing, a
list ending on the user's own question is a re-ask and is fed again.

## Limits

- **One model per process.** A different `--model` is a restart: the card holds one image.
- **One turn at a time.** Not a bug in the queue -- two turns cannot run on this card.
- **No batching.** `Engine` has a `batch` interface, but a batched run waits for its slowest
  sequence and does not fit the card-side decode loop the resident path uses.
- **No embeddings.** The card does not run an embedding pass.
- **The load is slow.** Seconds for a small model, minutes for a big one (4-bit
  quantization is ~20 min for Qwen3.5-4B the first time). `opentpu/qcache.py` caches the
  quantization on disk, so a warm cache is much faster. Serve one model and leave it up.
