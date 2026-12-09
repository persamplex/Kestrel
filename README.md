# Kestrel

Kestrel connects OpenAI-compatible clients to a signed-in ChatGPT browser session. It exposes **Chat Completions** and a documented subset of the **Responses API**, validates tool proposals, and can continue a verified browser conversation from the client's message history. It runs Chromium, noVNC, and the API in one container.

Use browser automation only where it is authorized. The integration depends on the ChatGPT web interface and is best suited to controlled workloads. For production inference, use a supported provider API.

**Navigation:** [Quick start](#quick-start) · [API](#api-compatibility) · [Architecture](#architecture) · [Live streaming](#live-streaming) · [Troubleshooting](#troubleshooting) · [Development](#development)

## Quick start

Docker is the only runtime requirement. The root [Dockerfile](Dockerfile) builds from Debian and installs its own dependencies. A fresh installation uses one image, one container, and one named volume.

```sh
git clone https://github.com/persamplex/Kestrel.git
cd Kestrel
docker build -t kestrel:local .

umask 077
docker run --rm --network none --entrypoint python kestrel:local \
  -c 'import secrets; print("W2A_API_KEYS=" + secrets.token_hex(32))' > .env

docker run -d --name kestrel --restart unless-stopped \
  --cpus=2 --memory=2g --shm-size=256m --env-file .env -e W2A_CHROME_NO_SANDBOX=1 \
  -p 127.0.0.1:8080:8080 -p 6080:6080 \
  -v kestrel-data:/data kestrel:local
```

Generate `.env` once for a fresh installation. Keep it private and reuse it across restarts. The named volume preserves the signed-in profile and the randomly generated noVNC password. The example runs Chromium without its own sandbox for compatibility with the standard Docker container profile. Run it unprivileged on an isolated host. Port 6080 serves password-protected noVNC over HTTP. Restrict it to trusted networks with your firewall. For Internet access, put it behind HTTPS and restrict direct access to port 6080.

1. Run `docker logs kestrel` and open the [noVNC connection link](http://127.0.0.1:6080/vnc.html?autoconnect=1). Retrieve the password locally with `docker exec kestrel cat /data/.login/password`. The same password is reused after restarts and container replacement with the same volume.
2. Sign in to ChatGPT in that browser and wait for the composer. Kestrel starts the API after sign-in.
3. Check readiness and list the available model IDs. These checks do not submit a model request.

```sh
API_KEY=$(sed -n 's/^W2A_API_KEYS=//p' .env)
curl -fsS -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8080/ready
curl -fsS -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8080/v1/models
```

For a remote installation, open `http://SERVER_ADDRESS:6080/vnc.html?autoconnect=1` from your browser. To print that link at startup, add `-e W2A_NOVNC_ORIGIN=http://SERVER_ADDRESS:6080` to `docker run`. The API remains on loopback in the example.

### Resource limits

The quick start uses these starting limits for a single browser profile. Adjust them for the workload and host capacity.

| Resource | Starting limit | Docker option |
| --- | --- | --- |
| CPU | 2 vCPUs | `--cpus=2` |
| Container memory | 2 GiB | `--memory=2g` |
| Chromium shared memory | 256 MiB | `--shm-size=256m` |

Keep an explicit memory limit in pool mode so Kestrel can plan capacity from the container's cgroup budget. Set `W2A_NOVNC_ORIGIN` to the browser-facing address if you publish noVNC on a different host or port.

### Connect a client

| Setting | Value |
| --- | --- |
| API base URL | `http://127.0.0.1:8080/v1` |
| API credential | Value of `W2A_API_KEYS` in your local `.env` |
| Example model | `GPT-6.2-instant` |
| OpenCode | Custom OpenAI-compatible provider using Chat Completions |
| Forge or LangChain | Custom OpenAI-compatible provider using the same base URL. Kestrel accepts Chat Completions and the supported Responses subset. |

The default image enables the JSON bridge and owned-tab pool. The pool accepts exactly one API key and manages a single authenticated browser profile. Treat every client with that key as the same API principal.

## API compatibility

| Route | Supported behavior |
| --- | --- |
| `POST /v1/chat/completions` | Text messages, function tools and tool history, local JSON-object or supported JSON Schema validation, JSON responses and SSE |
| `POST /v1/responses` | String input or full text and function history, function results, structured text, response objects and typed SSE events |
| `GET /v1/models` | Kestrel model IDs |
| `GET /live`, `GET /ready`, `GET /metrics` | Authenticated liveness, readiness, and request diagnostics |
| `POST /v1/conversations/prepare` | Authenticated preload of a known saved conversation without sending a message. Available in pool mode. |

Client-executed function tools are supported. The client owns execution and returns the result using the call ID. Kestrel validates the tool name, arguments, supported schemas, and tool choice before delivery. Native provider tools, file and image inputs, background Responses, and Responses retrieval or continuation through `previous_response_id` are outside the current API subset. Send the full message history for continuation. Model token usage is unavailable. Unsupported generation hints may be reported as ignored.

## Architecture

[![Kestrel request tree overview](docs/assets/request-tree-overview.svg)](docs/assets/request-tree.svg)

**[Full vector request tree (SVG)](docs/assets/request-tree.svg)** · **[Persian function-by-function guide](docs/request-tree.fa.md)**

```mermaid
flowchart TD
    Client["Forge · OpenCode · SDK"] --> API["Authenticated API and request validation"]
    API --> Chat["Chat Completions"]
    API --> Responses["Responses adapter"]
    Chat --> Pool["Bounded dispatcher and owned-tab pool"]
    Responses --> Pool
    Pool --> CDP["Verified Chromium tab and composer"]
    CDP --> Bridge["Response extraction and validation"]
    Bridge --> Wire["JSON or endpoint-specific SSE"]
    Pool --> Audit["Request ID and metrics"]
    Bridge --> Audit
```

| Component | Responsibility |
| --- | --- |
| [API server](chatgpt_web2api/api_server.py) | Authenticates requests, resolves the model, protects against repeated failed submissions, and coordinates response delivery. |
| [Responses adapter](chatgpt_web2api/responses_adapter.py) | Maps Responses input items into the common chat pipeline and emits Responses objects or typed events. |
| [Dispatcher](chatgpt_web2api/async_dispatch.py) and [owned-tab pool](chatgpt_web2api/rest_owned_pool.py) | Bound concurrency, serialize work per session, lease tabs, and manage readiness, recycling, and resource pressure. |
| [Conversation history](chatgpt_web2api/conversation_affinity.py) | Matches normalized history against a bounded process-local index keyed by API principal and model. |
| [Chromium driver](chatgpt_web2api/cdp_driver.py) and [DOM controls](chatgpt_web2api/chatgpt_dom.py) | Verify target identity and composer readiness, submit the turn, and observe browser completion. |
| [JSON bridge](chatgpt_web2api/json_bridge.py) | Uses plain text for unstructured requests with tools disabled. For structured output or function proposals, validates the completed envelope and can attempt one verified format repair. |
| [Runtime telemetry](chatgpt_web2api/kestrel.py) | Correlates request shape, browser timings, validation, and delivery with a Request ID. |

### How conversation continuation works

```mermaid
flowchart TD
    A["Full client history and new turns"] --> B["Normalize messages and resolve model"]
    B --> C{"Exact match to one verified history?"}
    C -->|Yes| D["Lease or reopen that conversation"]
    C -->|No| E["Open a new conversation"]
    D --> F["Send only new turns"]
    E --> G["Send full history"]
    F --> H["Validate response and update history index"]
    G --> H
```

An implicit match needs the full, ordered prefix and the exact previous assistant reply. Edited or ambiguous history starts a separate conversation. The bridge protects eligible idle conversation tabs from normal recycling for 300 seconds. A recycled tab can reopen the saved conversation while its index entry is still present. The index is bounded, expires entries after one hour, and is rebuilt after restart. Implicit history matching is limited to authenticated saved conversations outside projects. Temporary chats stay outside the index.

### How function calls return to the model

```mermaid
sequenceDiagram
    participant C as Client
    participant K as Kestrel
    participant B as Chromium
    participant T as Tool
    C->>K: Input history and tool definitions
    K->>B: Submit the guarded turn
    B-->>K: Completed model reply
    K-->>C: Validated call ID, name and arguments
    C->>T: Execute the function
    T-->>C: Tool result
    C->>K: History with the result and call ID
    K->>B: Continue the conversation
    B-->>K: Completed model reply
    K-->>C: Final text or another validated call
```

Eligible Chat Completions requests stream public text incrementally; tool calls remain buffered until final validation. See [Live streaming](#live-streaming). Activity and error handling during tool execution belong to the calling client. If the browser's submission state is uncertain, Kestrel avoids replaying the original turn.

## Live streaming

Eligible streaming Chat Completions requests use text response format and automatic or disabled tool choice. Structured formats, forced tools and Responses API requests remain outside this live projection path.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| KESTREL_LIVE_CONTENT | 1 | Enable incremental public content. |
| KESTREL_LIVE_UNVALIDATED_JSON | 1 | Enable early JSON bridge content; set to 0 for validation-first delivery. |

Early text is provisional and cannot be withdrawn. Tool arguments are never projected into content deltas; final tool validation remains mandatory. Upstream buffering can still prevent incremental delivery.

See [Streaming operations](docs/live-streaming.md) for verification and rollback.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| API port is not ready | Open noVNC, finish sign-in or verification, and check `docker logs kestrel`. |
| `401` | Confirm the client is sending the bearer key from the container's `.env`. |
| `404` | Check the base URL ends in one `/v1`. The client appends `/chat/completions` or `/responses`. |
| `invalid_model_json` | Find the `X-Request-ID` in the logs and inspect `reply_shape`, `json_validation`, and the SSE delivery state. |
| `pool_timeout` or `pool_not_ready` | Inspect authenticated `/metrics` for `warm_spares`, `pool_prepare_failures`, and timeout stages. |

Regular logs include request structure, browser attempt state, and JSON error offsets while masking reply boundaries. An operator can explicitly arm a private one-shot capture for the next protocol failure. It can contain full prompts, tool data, and model replies. Restrict access to the data volume and remove captures when analysis is complete. See [JSON Bridge and API diagnostics](docs/update15-json.md) for historical diagnostics and the source for current capture behavior.

## Development

For offline regression tests, reuse the runtime image. A temporary fixture supplies the browser responses. No signed-in profile or API credential is needed.

```sh
docker run --rm --network none \
  -v "$PWD:/src:ro" -w /src -e PYTHONPATH=/src:/src/tests \
  --entrypoint python kestrel:local \
  -m unittest -q test_json_bridge test_conversation_affinity test_rest_owned_pool test_api_audit
```

See the [changelog](CHANGELOG.md), [engineering notes](KESTREL.md), [owned-tab pool design](docs/0.4.25-owned-driver-pool.md), and [historical benchmarks](benchmarks/update15/observations.json).
