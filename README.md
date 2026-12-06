# Kestrel

**Chromium/CDP-based Web2API with bounded asynchronous dispatch, conversation affinity, and structured latency diagnostics.**

Kestrel is an independent evolution of Web2API, not a local inference engine. Use supported provider APIs for production model workloads and only use browser integrations where the destination explicitly authorizes the intended automation. Respect authentication, access controls, quotas, and rate limits.

## Status — 0.4.25 (2026-12-06)

| Component | Status |
| --- | --- |
| Shared async dispatcher and dynamic pool | Implemented and regression tested |
| Single-driver async admission | Available; legacy route retained |
| Experimental owned-page pool | Integrated; one authenticated principal, bounded to two workers |
| Conversation affinity | Verified in earlier live samples and fixture tests |
| Conversation preload and five-minute idle retention | Implemented; readiness and reuse measured |
| Foreground input coordination | Implemented; two recent equivalent-request tests succeeded sequentially |
| Event-driven Send readiness | Implemented and tested in isolated Chromium |
| Real parallel throughput with current code | Not established; equivalent new requests serialize |
| Request-to-Send target below 2 seconds | Not yet achieved in live observations |
| Isolated fixture | Deterministic local HTML, no external model or account |

The runtime is an experimental integration, not a production-ready guarantee. Browser account access alone does not establish authorization for automated use. Deployment observations and historical snapshots are recorded separately from repeatable fixture results.

## Architecture

```mermaid
flowchart TD
    A[Authenticated API request] --> B[Bounded async dispatcher]
    B --> C[Session ordering and resource admission]
    C --> D[Owned page pool]
    D --> E[Target ownership and readiness checks]
    E --> F[Browser input coordination]
    F --> G[Authorized destination adapter]
    G --> H[Response observation and JSON or SSE]
    D --- I[Conversation affinity and idle expiry]
    B --- J[Sanitized metrics and error handling]
```

The original login target is excluded from pool leases. Owned pages in the experimental REST pool share a single profile, not separate identities. Equivalent new requests and messages in the same conversation remain serialized. Uncertain submissions are not automatically replayed. Account guards and circuit breakers stop unsafe admissions. Pressure hysteresis bounds resource use; active leases are not evicted. The isolated fixture has its own temporary browser profile and request identity registry, and never invokes an external model.

## Source layout

| Path | Purpose |
| --- | --- |
| `chatgpt_web2api/async_dispatch.py` | Bounded dispatcher, cancellation and session ordering |
| `chatgpt_web2api/dynamic_pool.py` | Owned leases, FIFO allocation, retention, verified cleanup |
| `chatgpt_web2api/pool_scaling.py` | Resource-aware capacity planning |
| `chatgpt_web2api/rest_driver_queue.py` | Single-driver asynchronous admission |
| `chatgpt_web2api/rest_owned_pool.py` | Experimental REST pool, affinity, readiness and foreground coordination |
| `chatgpt_web2api/dom_wait.py` | Bounded event-driven readiness observation |
| `chatgpt_web2api/chatgpt_dom.py` | Composer verification and single-click submission |
| `chatgpt_web2api/kestrel.py` | Request-level timing and authenticated metrics |
| `labs/owned_async/` | Network-isolated Chromium fixture, duplicate-request registry and tests |
| `labs/owned_async/benchmark_session_isolation.py` | Reproducible paired session benchmark |

## Configuration and operational boundaries

The default legacy execution route is retained. The source also contains an opt-in single-driver queue and experimental pool; see the engineering notes for scope and known limitations. Experimental settings are not permission to bypass provider controls. The pool supports a single authenticated API principal, at most two workers, bounded admission, 300-second idle retention and resource pressure thresholds of 80% / 65%. Retention is best-effort: an idle page may be reclaimed earlier under demand or resource pressure.

The fixture uses the `KESTREL_` settings described in its [release notes](labs/owned_async/RELEASE-0424.md). Fixture identity, idempotency and resource controls are distinct from production authorization. The current account cooldown and fixture duplicate registry are process-local, not distributed or durable.

## Validation

Latest regression suites: **151 passing tests** (119 REST and 32 owned-fixture), one skipped. The paired benchmark was run in a disposable, network-disabled Chromium container after both synthetic contexts were ready.

| Isolated paired benchmark | Shared session | Independent sessions |
| --- | ---: | ---: |
| Median two-operation wall time | 606.028 ms | 354.914 ms |
| Peak workers / leased contexts | 1 / 1 | 2 / 2 |
| Successful measured operations | 6 / 6 | 6 / 6 |

The benchmark also completed two warmups, rejected a duplicate request ID with HTTP 409, created exactly two contexts, and performed no evictions during measurements. The independent-session median was 41.4% shorter. These are deterministic fixture operations, not real model response times.

A separate synthetic delayed-button experiment measured 317.729 ms median polling versus 137.732 ms event-driven readiness and click. Five verified foreground reuses had a 16.916 ms median with no additional tab switches.

### Recent operational observations

| Measurement | Observed value |
| --- | ---: |
| Single new request, total | 10.343 s |
| Single new request, request-to-Send | 3.888 s |
| Two equivalent new requests, wall time with two ready pages | 19.997 s |
| Second request, dispatcher wait | 10.245 s |
| Second request, page acquisition | 0.612 ms |
| Peak workers for equivalent requests | 1 |

Both equivalent requests returned correct responses in that sample. This is serialized execution, not a successful live parallel benchmark. The earlier 37.127-second sample had a 13.618-second acquisition delay for the second request; the samples started with different available-page states. Do not attribute the entire difference to source changes. The below-two-second live target remains open.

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

Authenticated metrics distinguish `dispatcher_wait_ms`, `pool_acquire_ms`, `post_pool_queue_ms`, `foreground_activation_ms`, `send_ready_ms`, `send_dispatch_ms` and `request_to_send_ms`. The legacy `queue_ms` is inclusive and must not be added to its constituent waits. The dispatcher also reports blocked session jobs, eligible sessions, idle owned tabs, preparation state, resource pressure, and guard status. Sensitive prompt text, cookies and tokens should never be included in diagnostic reports.

## Remaining work

- Validate current behavior across authorized destinations and controlled workloads.
- Keep same-conversation ordering, duplicate protection and bounded admission intact.
- Establish reproducible end-to-end live latency distributions where automation is explicitly permitted; the current small samples cannot establish stable throughput.
- Improve fault-injection coverage, durable idempotency where appropriate, and operational recovery.
- Reconcile source, reproducible image builds and deployment artifacts. In-place runtime patches require a separate image rebuild to survive container recreation.

## Documentation

- [0.4.25 owned REST pool engineering history](docs/0.4.25-owned-driver-pool.md)
- [0.4.25 initial single-driver admission integration](docs/0.4.25-async-driver-integration.md)
- [0.4.24 fixture release notes](labs/owned_async/RELEASE-0424.md)
- [Owned async fixture](labs/owned_async/README.md)
- [Changelog](CHANGELOG.md)
- [Engineering notes](KESTREL.md)

Historical documents describe the state at their respective measurement dates; the status and validation sections above summarize the current source.
