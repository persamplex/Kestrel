# Kestrel 0.4.24 — owned Chromium fixture release candidate

**Project goal: Chromium/CDP-based Web2API.** Kestrel is intended to expose an OpenAI-compatible API for authorized browser-based web-service integrations, with isolated conversation sessions, asynchronous dispatch, bounded browser resources and streaming. It is not a local inference engine and does not replace Chromium with Qwen or Ollama. The 0.4.24 owned HTML fixture is a development and validation environment, not the final product. Integration with the legacy Web2API runtime and a destination that explicitly permits automation remains outstanding; no production readiness or real-model performance is claimed.

**Source-only candidate, not deployed or validated.** The operational 0.4.19-lab
and V10 containers are unchanged. The inherited browser runtime is unchanged.
The new entry point serves only a deterministic local HTML fixture in a fresh
temporary Chromium profile. It cannot accept a target URL, account credentials
or a real model. It is not a full OpenAI API implementation: messages are not
used for inference, and the sole model identifier is `owned-fixture`.

## Source provenance
Base: `lab/0.4.22-verified-fixture`, commit
`4722ffbc72c300e92fcc73b8a564b361e0e132ca`. Import the three differing
owned-lab Python files from the server snapshot (dynamic pool, dynamic benchmark,
warm-spare test). No runtime profiles or benchmark results were imported.
The source comparison against the operational package found 29 byte-identical,
13 differing and 3 absent top-level Python modules; this is not a complete
repository comparison or reconciliation. The production integration remains gated
on documented authorization and a reviewed adapter preserving authentication,
identity, quota and access restrictions.

## Architecture
- Bounded asynchronous dispatcher, independent workers and FIFO scheduling for
  each session. Cancellation cancels the active job; pending jobs are removed.
- Dedicated isolated browser context per session. Idle TTL is renewed after
  successful work; active leases are not expired. Failed/ambiguous operations
  discard their context. Unknown create/cleanup state closes admission.
- Warm preparation is bounded and demand-aware. Memory hysteresis pauses new
  allocations and discards spares, not valid sessions. No automatic replay.
- Nonblocking CDP writes, serialized frames, per-command deadlines, sanitized
  errors and pipe-failure state. A broken transport requires restart.
- Single authenticated fixture principal per process. Session and request IDs
  are validated, duplicates rejected within the bounded in-memory registry.
  This is NOT a multi-tenant identity provider or persistent idempotency store.
- OpenAI-shaped JSON and SSE fixture responses; first content and first SSE
  write are separately timed. Successful streams emit a finish chunk and
  [DONE]; errors after headers use an error event instead of a success marker.
- Structured per-dispatched-job logs omit key, content, raw session identifiers
  and CDP error details. Unsupported or unavailable timing values are null.
  CPU usage is cumulative cgroup CPU time, not an instantaneous percentage.

## Configuration
All settings use the KESTREL_ prefix. The key must be read from KEY_FILE.
| Variable | Default |
|---|---:|
| WORKERS | 2 |
| QUEUE_LIMIT | 8 |
| QUEUE_TIMEOUT | 15 s |
| MAX_TABS | 4 |
| SESSION_TTL | 300 s |
| WARM_SPARES | 1 |
| WARM_DELAY | 0.8 s |
| MEMORY_HIGH | 0.8 |
| POOL_TIMEOUT | 15 s |
| ATTACH_TIMEOUT | 5 s |
| NAVIGATION_TIMEOUT | 10 s |
| VALIDATION_TIMEOUT | 3 s |
| SUBMISSION_TIMEOUT | 3 s |
| FIRST_CONTENT_TIMEOUT | 3 s |
| COMPLETION_TIMEOUT | 5 s |
| WRITE_TIMEOUT | 5 s |
| LOG_LEVEL | INFO |

Memory uses cgroup v2; a finite container memory limit is required. CPU is
bounded by the container runtime, not an adaptive CPU-based tab controller.
Preparation and cleanup deadlines are still fixed in the pool. Queue
backpressure is not a substitute for provider quotas. No provider is connected.

## Future build/deployment (NOT performed)
Run only after review, on the standalone isolated fixture. The build downloads
dependencies; running the container needs no network. Use a unique container
name, never mount any production profile or key, never publish a port.

```sh
docker build -f Dockerfile.owned-0424 -t kestrel-owned:0.4.24 .
install -d -m 0700 /opt/kestrel-0424-secrets
umask 077
openssl rand -hex 32 > /opt/kestrel-0424-secrets/key
chown 10001:10001 /opt/kestrel-0424-secrets/key
docker run -d --name kestrel-owned-0424 --network none \
  --memory 768m --cpus 1.5 --pids-limit 256 \
  --cap-drop ALL --security-opt no-new-privileges \
  --mount type=bind,src=/opt/kestrel-0424-secrets/key,dst=/run/secrets/fixture-key,readonly \
  -e KESTREL_KEY_FILE=/run/secrets/fixture-key \
  kestrel-owned:0.4.24
```

The existing fixture adapter launches Chromium with --no-sandbox. Isolation is
therefore essential; never use this container with untrusted remote pages or a
shared browser profile. Healthcheck is a loopback readiness check; it does not
submit a fixture or model request. No operational routing change is required.

## Deferred validation (do not execute during source-only work)
```sh
docker run --rm --network none --memory 768m --cpus 1.5 \
  --entrypoint python kestrel-owned:0.4.24 \
  -m unittest discover -s labs/owned_async -p 'test_*.py'
docker inspect --format '{{.State.Health.Status}}' kestrel-owned-0424
```
Only after explicit approval, exercise the loopback fixture endpoint from within
the isolated container with a distinct request_id for each request. Request
shape: model=owned-fixture, session=<opaque local conversation ID>,
request_id=<unique opaque ID>, stream=true or false. Verify 401, duplicate 409,
queue 429, per-session order, cancellation, SSE delta concatenation and [DONE],
idle TTL, cgroup pressure, resource reclamation and failure recovery. Do not
substitute live destination tests.

## Rollback
Stop/remove only the new container: `docker rm -f kestrel-owned-0424`.
Keep the operational 0.4.19-lab and V10 untouched. For source rollback use the
base commit in a separate checkout; do not reset production or force-push.
No tests, builds, benchmark requests, or deployment were executed for 0.4.24.
