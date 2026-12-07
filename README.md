# Kestrel

**Chromium/CDP-based Web2API with bounded asynchronous dispatch, conversation affinity, and structured latency diagnostics.**

Kestrel is an independent evolution of Web2API, not a local inference engine. Use supported provider APIs for production model workloads and only use browser integrations where the destination explicitly authorizes the intended automation. Respect authentication, access controls, quotas, and rate limits.

## Status — 0.4.25 / Update 15.2.6 (2026-12-07)

The optional JSON protocol bridge is now available (enabled by default in the overlay image). It translates textual history and function definitions to a JSON prompt, validates the completed model output, and maps it to JSON or buffered SSE. Function calls are suggestions for the client to validate and execute, not native provider tool calls. See [JSON Bridge and API diagnostics](docs/update15-json.md). The Update 15.1 live benchmark below remains historical; live model compliance for the JSON bridge has not been validated successfully; live no-send recovery of an extended draft was verified.

| Component | Status |
| --- | --- |
| Bounded dispatcher and dynamic owned-page pool | Up to two workers, four owned tabs, adaptive recycling and resource-aware admission |
| Conversation isolation | Verified fresh composer, owned target checks, same-session serialization, no uncertain-send replay |
| Stage deadlines and recovery | Independent acquisition, navigation, validation, input, send and finalization budgets; no fixed generation deadline in the owned REST pool |
| Tab recycling | Same-target full navigation, bounded recovery and quarantine; no assumption that SPA route changes clear old turns |
| Health and metrics | Authenticated liveness/readiness, starvation/timeout degradation, operation-level resource observations |
| Chat Completions | Explicit text-only JSON/SSE subset; unsupported parameters rejected |
| Latest operator-reported live sample | 10/10 HTTP 200, 10/10 correct answers, zero pool acquisition timeouts; 117.578 s across five paired rounds |
| Validation | 223 REST tests passed, one skipped; 32 owned-fixture tests passed; 17 existing Chromium checks and an extended-draft fixture passed |

**Experimental integration; not a production-ready guarantee.** The latest sample reached 100% success, but one acquisition took 19.951 s against a 20 s deadline, two tabs were evicted under pressure, and reserve capacity temporarily reached zero. Longer authorized load, SSE, continuation and fault-recovery validation remain necessary. Use supported provider APIs for production model workloads. Browser account access alone does not establish authorization for automation.

See [Update 15.1 engineering and validation notes](docs/update15.md) and [sanitized benchmark observations](benchmarks/update15/observations.json).

## Update 09 and Update 10

Update 09 replaces unnecessary fixed waits with bounded DOM observation, verifies actual control state after actions, avoids redundant selection or menu toggles, and refuses to replay an uncertain submission. Update 10 adds an optional owned-page background execution mode using a page-scoped Chromium DevTools feature rather than a global physical foreground lease. Target and WebSocket identity, per-target mutation locks, account guards and fail-closed checks remain required.

## Architecture

```mermaid
flowchart TD
    A[Authenticated API request] --> B[Bounded dispatcher]
    B --> C[Session ordering and resource admission]
    C --> D[Owned page pool]
    D --> E[Target ownership and readiness checks]
    E --> F{UI execution mode}
    F -->|Default| G[Global foreground coordination]
    F -->|Opt-in background| H[Independent owned-page leases]
    G --> I[Guarded UI submission]
    H --> I
    I --> J[Response observation and JSON or SSE]
    D --- K[Conversation affinity and idle expiry]
    B --- L[Sanitized metrics and error handling]
```

The original login target is excluded from pool leases. Owned pages share a single profile, not separate identities. Equivalent new requests and messages in the same conversation remain serialized. Uncertain submissions are not automatically replayed. Account guards and circuit breakers stop unsafe admissions. Pressure hysteresis bounds resource use; active leases are not evicted. The isolated fixture uses a temporary browser profile and never invokes an external model.

## Source layout

| Path | Purpose |
| --- | --- |
| `chatgpt_web2api/async_dispatch.py` | Bounded dispatcher, cancellation and session ordering |
| `chatgpt_web2api/dynamic_pool.py` | Owned leases, FIFO allocation, retention, verified cleanup |
| `chatgpt_web2api/pool_scaling.py` | Resource-aware capacity planning |
| `chatgpt_web2api/rest_driver_queue.py` | Single-driver asynchronous admission |
| `chatgpt_web2api/rest_owned_pool.py` | Experimental REST pool, affinity, readiness and foreground/background coordination |
| `chatgpt_web2api/dom_wait.py` | Bounded event-driven readiness observation |
| `chatgpt_web2api/chatgpt_dom.py` | Composer verification and single-click submission |
| `chatgpt_web2api/kestrel.py` | Request-level timing and authenticated metrics |
| `labs/owned_async/` | Network-isolated Chromium fixture, duplicate-request registry and tests |
| `labs/owned_async/benchmark_session_isolation.py` | Reproducible paired session benchmark |

## Configuration and operational boundaries

The default legacy execution route is retained. The source also contains an opt-in single-driver queue and experimental pool; see the engineering notes for scope and known limitations. Experimental settings are not permission to bypass provider controls. The pool supports a single authenticated API principal, at most two workers, up to four owned pages and bounded admission. In the background recycling mode, idle affinity is best-effort: an owned tab may be safely reset to a verified blank page or reclaimed under critical pressure. The non-recycling path retains the 300-second idle expiry. Current pool pressure thresholds are 80% / 75%, with critical protection at 90%; see the Update 15.1 notes for worker admission and maintenance details.

The opt-in background mode is selected through the existing deployment configuration; the default is still physical foreground coordination. A session or ownership change invalidates a background lease rather than silently switching tabs. See the [Update 10 notes](docs/update10.md) for mode semantics, failure handling and metrics.

The fixture uses the `KESTREL_` settings described in its [release notes](labs/owned_async/RELEASE-0424.md). Fixture identity, idempotency and resource controls are distinct from production authorization. The current account cooldown and fixture duplicate registry are process-local, not distributed or durable.

## Validation

Current source validation: **255 passing unit tests** (223 REST and 32 owned-fixture), one skipped, plus 17 existing Chromium checks plus the extended-draft fixture. The following fixture and deployment measurements are historical Update 09/10 observations. They are not measurements of Update 15.1. The paired fixture benchmark used a disposable, network-disabled Chromium container.

| Isolated paired benchmark | Shared session | Independent sessions |
| --- | ---: | ---: |
| Median two-operation wall time | 606.028 ms | 354.914 ms |
| Peak workers / leased contexts | 1 / 1 | 2 / 2 |
| Successful measured operations | 6 / 6 | 6 / 6 |

The benchmark also completed two warmups, rejected a duplicate request ID with HTTP 409, created exactly two contexts, and performed no evictions during measurements. The independent-session median was 41.4% shorter. These are deterministic fixture operations, not real model response times.

A separate synthetic delayed-button experiment measured 317.729 ms median polling versus 137.732 ms event-driven readiness and click. Five verified foreground reuses had a 16.916 ms median with no additional tab switches.

### Historical Update 09/10 deployment benchmarks (2026-12-06)

Two independent requests were issued with two already-ready owned pages for each update. Both completed correctly in each run, with distinct conversations.

![Parallel latency comparison](docs/assets/update10/parallel-latency.svg)

| Metric | Update 09 | Update 10 |
| --- | ---: | ---: |
| Worker 1 total | 10.038 s | 10.313 s |
| Worker 2 total | 15.591 s | 10.745 s |
| Two-request wall time | 15.629 s | **10.776 s** |
| Request-to-Send p95 | 9,068.342 ms | 5,065.865 ms |
| Foreground wait p95 | 4,139.516 ms | 0.049 ms |
| Model validation p95 | 1,398.879 ms | 1,006.421 ms |
| Composer input p95 | 443.937 ms | 752.529 ms |
| Successful responses | 2/2 | 2/2 |

![Foreground queue comparison](docs/assets/update10/foreground-wait.svg)

Update 10 reported `background_activations=2`, `peak_background_leases=2`, `foreground_activations=0`, `foreground_failures=0` and no `Page.bringToFront` calls in the two-request window. The wall time was 4.853 seconds lower (31.05%); the observed pair throughput was 45.04% higher. These are small operational samples, not a stable throughput estimate.

### Same-conversation continuation

![Conversation reuse comparison](docs/assets/update10/conversation-reuse.svg)

| Metric | Observation |
| --- | ---: |
| New conversation | 9.107 s |
| Follow-up in the same conversation | 4.417 s |
| End-to-end time saved | 4.690 s (51.50%) |
| Same conversation identifier / retained context | Verified |
| Affinity reuse / acquisition | 1 / 0.578 ms |
| Affinity failures / foreground activations | 0 / 0 |

The second request did not repeat the first response's code in its prompt. The identical response and returned conversation identifier supported context continuity. The prompts and destination response times differ, so the entire 4.690-second improvement cannot be attributed to page affinity.

### Local overhead versus destination latency

![Stage latency](docs/assets/update10/stage-latency.svg)

The observed `send_to_first_content_ms` includes destination/model response, network and browser observation delay. It is not purely local processing time. Stages overlap; their p95 values must not be added. Future work should focus on measured local overhead rather than shorten response observation or weaken verification.

The [sanitized benchmark observations](benchmarks/update10/observations.json) retain aggregate numerical values and conditions, not prompts, account data or conversation identifiers. The source revision and deployment samples are documented separately; sample size is insufficient for a population p95 claim.

## Reproduce the isolated tests

Build the fixture image using its documented dependencies, then run with networking disabled. No production browser profile, credentials, or remote URL is needed.

```sh
docker build -f Dockerfile.owned-0424 -t kestrel-owned:0.4.24 .
docker run --rm --network none --memory 768m --cpus 1.5 \
  --entrypoint python kestrel-owned:0.4.24 \
  -m unittest discover -s labs/owned_async -p 'test_*.py'
```

From a compatible local development image containing Chromium and the Python dependencies, run the current checkout's benchmark:

```sh
docker run --rm --network none --memory 768m --cpus 1.5 \
  -v "$PWD:/lab:ro" -w /lab --entrypoint python YOUR_LOCAL_TEST_IMAGE \
  -m labs.owned_async.benchmark_session_isolation
```

Replace `YOUR_LOCAL_TEST_IMAGE` with the compatible local image name. The benchmark uses a temporary profile, fixed local HTML, and an ephemeral fixture key; it does not call an external service. For setup details see the [owned fixture documentation](labs/owned_async/README.md).

## Diagnostics

Update 15.1 adds `runtime_revision`, `maintenance_parallel_limit`, `cpu_utilization_ratio`, `capacity_degraded`, `warm_starvation_seconds`, quarantine and recycling counters, per-operation container resource deltas and estimated renderer JS heap. Container resource deltas are not measurements of exclusive per-tab RSS or CPU.

Update 10 introduced `ui_execution_mode`, `background_activations`, `peak_background_leases`, `active_background_leases`, physical `foreground_activations`, and per-method CDP timing aggregates. In background mode, the retained `foreground_hold_ms` metric describes the duration of a target-scoped UI lease rather than time holding a global foreground lock. The reported `foreground_wait_ms` likewise measures lease admission, not physical focus contention.


Authenticated metrics distinguish `dispatcher_wait_ms`, `pool_acquire_ms`, `post_pool_queue_ms`, `foreground_activation_ms`, `send_ready_ms`, `send_dispatch_ms` and `request_to_send_ms`. The legacy `queue_ms` is inclusive and must not be added to its constituent waits. The dispatcher also reports blocked session jobs, eligible sessions, idle owned tabs, preparation state, resource pressure, and guard status. Sensitive prompt text, cookies and tokens should never be included in diagnostic reports.

## Remaining work

- Validate current behavior across authorized destinations and controlled workloads.
- Keep same-conversation ordering, duplicate protection and bounded admission intact.
- Establish reproducible end-to-end live latency distributions where automation is explicitly permitted; the current small samples cannot establish stable throughput.
- Improve fault-injection coverage, durable idempotency where appropriate, and operational recovery.
- Validate clean builds and deployment/rollback on a separate authorized environment; the running deployment has not been recreated for this publication.
- Reduce recycling latency and maintenance-limit oscillation without weakening readiness or account guards.
- Validate sustained load, SSE, long responses, continuation and recovery in authorized live testing; the ten-request sample is not a production SLA.

## Documentation

- [Update 15.1 engineering notes, validation and image build](docs/update15.md)
- [Update 09/10 engineering notes and observed benchmarks](docs/update10.md)

- [0.4.25 owned REST pool engineering history](docs/0.4.25-owned-driver-pool.md)
- [0.4.25 initial single-driver admission integration](docs/0.4.25-async-driver-integration.md)
- [0.4.24 fixture release notes](labs/owned_async/RELEASE-0424.md)
- [Owned async fixture](labs/owned_async/README.md)
- [Changelog](CHANGELOG.md)
- [Engineering notes](KESTREL.md)

Historical documents describe the state at their respective measurement dates; the status and validation sections above summarize the current source.
