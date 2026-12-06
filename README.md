# Kestrel

**Kestrel is a Chromium/CDP-based Web2API project. Its final goal is a reliable, OpenAI-compatible API for authorized browser-based web-service integrations, using the browser as the backend rather than a local inference model.**

Kestrel is an independent evolution of Web2API focused on reliability, session isolation, latency and resource efficiency. V10 is a historical performance reference. Kestrel is not Qwen, Ollama or a replacement for Chromium with a locally hosted language model.

## Current status (2026-12-06)

| Component | Status |
| --- | --- |
| Operational 0.4.19-lab | Existing browser runtime; previously observed healthy |
| 0.4.24 | Source-only, unvalidated owned Chromium fixture candidate |
| V10 | Unchanged |
| Integration of 0.4.24 with legacy Web2API | Pending |
| Real model responses through the new engine | Not implemented or verified |
| Build, deployment and new tests for 0.4.24 | Not performed |

The main branch contains the new owned-fixture engine and preserves the legacy source. It is not a claim that the legacy runtime builds the deployed 0.4.19 image or that 0.4.24 is a production replacement. The deployed containers have not been changed by this source update.

The 0.4.24 service creates a fresh temporary Chromium profile and loads a local HTML fixture. It produces deterministic fixture responses, not language-model output. This fixture is a development and validation step, **not the final product**.

## Target architecture

```mermaid
flowchart TD
    A[OpenAI-compatible Web2API] --> B[Authentication and admission control]
    B --> C[Async Dispatcher]
    C --> D[Bounded workers and per-session ordering]
    D --> E[Session Manager]
    E --> F[Browser Pool and context ownership]
    F --> G[Chromium / CDP]
    G --> H[Authorized web-service adapter]
    H --> I[JSON / SSE response]
    F --- J[Warm preparation and resource limits]
    C --- K[Structured metrics and error handling]
```

This is the target architecture. The owned fixture implements several of these components in isolation; a production adapter is not yet integrated.

### Engineering objectives

- Preserve Chromium/CDP as the browser backend; use only destinations that explicitly permit the intended automation.
- Provide independent bounded workers, backpressure, cancellation and per-conversation ordering.
- Reuse valid session-owned pages; expire idle sessions after a configurable TTL (default 300 seconds), never evicting active leases.
- Bound browser contexts and warm spares using resource pressure; preserve readiness and ownership checks.
- Support incremental SSE with separate first-content and first-write timing, no duplicated deltas, and correct termination.
- Respect authentication, access controls, provider quotas and rate limits. Do not retry an uncertain submission automatically.
- Record structured phase timing and sanitized errors without credentials, cookies, tokens or private conversation content.
- Preserve Git history and rollback options. Measure real improvements before claiming performance gains.

## What is in 0.4.24

| Path | Purpose |
| --- | --- |
| `labs/owned_async/engine.py` | Bounded async dispatch, job timing and cancellation |
| `labs/owned_async/dynamic_pool.py` | Context lifecycle, TTL, memory pressure and warm spare scheduling |
| `labs/owned_async/browser.py` | Local Chromium fixture adapter, readiness checks and incremental output |
| `labs/owned_async/local_pipe.py` | Async CDP pipe, bounded commands and failure handling |
| `labs/owned_async/idempotency.py` | Bounded in-process duplicate-request registry |
| `labs/owned_async/memory_budget.py` | cgroup memory accounting |
| `labs/owned_async/service_0424.py` | Authenticated loopback fixture HTTP/JSON/SSE service |
| `labs/owned_async/test_*.py` | Local test sources; not rerun for 0.4.24 |
| `Dockerfile.owned-0424` | Independent fixture image and health check |
| `chatgpt_web2api/` | Legacy Web2API source, not replaced by the fixture |

## Configuration

Defaults for the isolated fixture candidate, not operational performance measurements:

| Setting (KESTREL_ prefix) | Default |
| --- | --- |
| WORKERS | 2 |
| QUEUE_LIMIT | 8 |
| MAX_TABS | 4 |
| SESSION_TTL | 300 s |
| WARM_SPARES | 1 |
| WARM_DELAY | 0.8 s |
| MEMORY_HIGH | 0.8 |
| QUEUE_TIMEOUT | 15 s |
| POOL_TIMEOUT | 15 s |
| ATTACH_TIMEOUT | 5 s |
| NAVIGATION_TIMEOUT | 10 s |
| VALIDATION_TIMEOUT | 3 s |
| SUBMISSION_TIMEOUT | 3 s |
| FIRST_CONTENT_TIMEOUT | 3 s |
| COMPLETION_TIMEOUT | 5 s |
| WRITE_TIMEOUT | 5 s |
| LOG_LEVEL | INFO |

See the [release notes](labs/owned_async/RELEASE-0424.md) for the complete configuration, key-file handling, isolated deployment, deferred validation, and rollback instructions.

## Build and validate the owned fixture

These commands are provided for future approved validation; they have not been executed for 0.4.24.

```sh
docker build -f Dockerfile.owned-0424 -t kestrel-owned:0.4.24 .
docker run --rm --network none --memory 768m --cpus 1.5 \
  --entrypoint python kestrel-owned:0.4.24 \
  -m unittest discover -s labs/owned_async -p 'test_*.py'
```

The fixture service binds to loopback and uses a separate temporary profile. Follow the isolated deployment instructions in the release notes; do not mount a production browser profile, publish its endpoint or use the fixture with untrusted remote pages. The fixture accepts only the `owned-fixture` model identifier. It is not a full implementation of the OpenAI API.

## Historical evidence (not 0.4.24 results)

| Measurement | Previously reported value |
| --- | --- |
| 0.4.19 independent response | 35.388 s / 37.622 s |
| 0.4.19 navigation | Approximately 25.4–26.5 s |
| 0.4.19 operational memory | Approximately 696 MiB |
| Previous owned fixture, new conversation | 3.002 s |
| Previous owned fixture, continuation | 0.942 s |
| Previous owned fixture, peak memory | 496 MiB |
| Previous owned fixture tests / requests | 26 / 36 successful |

Fixture timings are not real model response timings, and historical observations are not equivalent controlled benchmarks. No new benchmark, model request, test, build or deployment was performed for 0.4.24. Historical reports remain available in Git history and repository documentation.

## Remaining work

- Reconcile operational source and repository source. The earlier comparison found 29 identical, 13 different and 3 absent top-level Python modules relative to the 0.4.22 base.
- Validate the candidate in the network-isolated owned fixture; verify ordering, cancellation, ownership, expiry, SSE, resource pressure and error handling.
- Integrate the reusable engine with a supported, explicitly authorized destination and review its authentication, privacy and quota semantics before deployment.
- Complete multi-principal authorization, persistent idempotency if required, transport recovery, adaptive CPU-based sizing and recovery telemetry. The existing fixture supports one authenticated principal and in-memory state.
- Confirm compatibility with the legacy runtime before replacing any operational container. Maintain a rollback path and publish measured results only after approved validation.

## Documentation

- [0.4.24 release and deployment notes](labs/owned_async/RELEASE-0424.md)
- [Changelog](CHANGELOG.md)
- [Owned async fixture](labs/owned_async/README.md)
- [0.4.22 historical fixture report](labs/owned_async/REPORT-0422.md)
- [0.4.19 handoff](docs/0.4.19-lab-handoff.md)
- [Engineering notes](KESTREL.md)

The project goal is Web2API, not local model inference. The current fixture is an intentionally isolated development environment; final operational integration remains outstanding.
