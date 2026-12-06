# Kestrel 0.4.25 — Update 15.1

## Scope and status

This source release consolidates the deployed changes through Update 15.1. The
package version remains 0.4.25. The runtime exposes `runtime_update: 15` and
`runtime_revision: "15.1"` in authenticated metrics. The release also includes a
small legacy TTL cleanup fix identified by the owned-fixture suite; it is not a
change to the active recycling path. The live sample predates that fix.

The integration is experimental. Use supported provider APIs for production
model workloads, and exercise browser automation only where explicitly
authorized. Do not circumvent login, verification, rate limits or access controls.

## Lifecycle and request safety

- An owned page is reserved before navigation or reuse. A clean, verified
  composer and correct mode/route are required; old turns must not be accepted.
- The background recycling path uses same-target full navigation instead of
  trusting the SPA's route alone. Failed readiness checks can quarantine a live
  target, with bounded same-target recovery. Exhausted quarantine is degraded
  capacity, not a usable page.
- Up to two workers and four owned pages; the normal warm target is two with
  additional idle reserve where resources permit. Maintenance adapts between
  zero, one and two concurrent resets. Request submission takes priority over
  nonessential maintenance starts. Short pressure spikes need not cause eviction;
  critical pressure may still require retiring idle pages.
- A submission with an unknown outcome is not automatically repeated. Active
  leases are not evicted. Account guards and circuit breakers remain in place.
- Stage deadlines bound local operations independently of model generation.
  Owned REST response observation has no fixed generation deadline; transport,
  identity, cancellation and authorization checks still apply.

## API boundary

Supported: text-only `POST /v1/chat/completions`, JSON and SSE, model listing and
lookup, authenticated health/metrics, and conversation preparation in pool mode.
Conversation preparation does not submit a message. The contract rejects
unsupported fields rather than silently pretending to implement them. Usage
accounting is not fabricated. Tools, image input, structured JSON output, multiple
choices, sampling parameters and the Responses API are not implemented.

The pool is for exactly one authenticated API principal and one browser profile,
not multi-tenant isolation. Conversation affinity is best-effort. No fixed
generation timeout is imposed by the owned REST path; acquisition remains bounded
at 20 seconds, dispatcher queue at 30 seconds.

## Operational configuration

The tested deployment used the existing local login container, 4 CPU cores,
3.5 GiB RAM, two workers and four owned tabs. Local defaults and image mode files
can differ; explicit environment settings take precedence. Keep API and noVNC
published only on a trusted interface, normally loopback with an authenticated
tunnel. Protect the persistent profile and API key; never commit them. The
legacy path remains available, and background mode is opt-in:

```text
KESTREL_ASYNC_DRIVER_QUEUE=pool
KESTREL_UI_EXECUTION_MODE=background
W2A_DOM_FUNCTION_SEND=1
KESTREL_MAX_INFLIGHT=8
KESTREL_QUEUE_SECONDS=30
W2A_REQUIRE_API_KEY=1
```

Set the single API key privately and use a finite cgroup memory limit. Manual
login/verification remains through the existing noVNC flow. Do not share the
profile between uncoordinated containers.

`/live` reports process liveness, `/ready` reports fresh-request readiness,
and `/health` and `/metrics` provide capacity and guard diagnostics. A healthy
Docker container is not a throughput guarantee. Monitor warm reserve,
`maintenance_parallel_limit`, `capacity_degraded`, pool acquisition timeouts,
recycle/quarantine counters, evictions and cgroup memory events. Resource
profiles measure container deltas during operations; overlapping phases must
not be summed or interpreted as exclusive per-tab consumption. Heap estimates
are browser-reported JS heap estimates.

## Reproducible source validation

Build with an existing compatible local base image using the overlay Dockerfile:

```sh
docker build --network none --pull=false -f Dockerfile.kestrel \
  -t kestrel:update15.1 .
```

The default base is the historical local `chatgpt-web2api:v10-queue-fast-20261205`
image. It is not assumed to be available on public registries. A different
compatible base can be supplied with `--build-arg KESTREL_BASE_IMAGE=...`.
The root Dockerfile is the separate clean Debian build route (requires package
repositories); it is not an offline build. Keep the existing deployment image
and persistent data available for rollback. Do not overwrite or recreate the
active login container just to run these tests.

From the checkout, run with no external network, no production credentials,
and an isolated temporary profile:

```sh
docker run --rm --user 0:0 --network none --cap-drop ALL \
  --memory 1g --cpus 2 --pids-limit 256 --shm-size 128m \
  --tmpfs /data:rw,mode=1777 -v "$PWD:/stage:ro" -w /stage \
  --entrypoint sh kestrel:update15.1 -c '
    export PYTHONPATH=/stage:/stage/tests
    python -m unittest discover -s tests -p "test_*.py" -q &&
    python -m unittest discover -s labs/owned_async -p "test_*.py" -q &&
    python tests/test_update15_tuning_chromium.py
  '
```

Expected results: 188 passing REST tests, one optional Chromium-path test
skipped, 32 passing owned-fixture tests, 17 standalone Chromium checks.
The fixture uses local HTML and never sends an external model request.

## Observed live results (one operator-run sample)

| Revision | Successful requests | Wall time | Pool timeouts |
| --- | ---: | ---: | ---: |
| 13 | 7/10 | 100.071 s | 3 |
| 14 | 7/10 | 102.149 s | 3 |
| 15 | 9/10 | 105.403 s | 1 |
| 15.1 | 10/10 | 117.578 s | 0 |

All ten Update 15.1 answers were correct. The final live sample retained two
parallel workers and returned to four verified warm spares during recovery.
There were two pressure-driven evictions, zero new tabs during the measured
request load, and six completed recycles during load (eight after recovery).
The longest successful acquisition was 19.951 s, close to the 20 s deadline.
The observed wall time increased compared with Update 15; changes in destination
response latency and small sample size limit performance attribution.

See [sanitized observations](../benchmarks/update15/observations.json).
No raw prompt, conversation ID, profile, credential or server address is included.

## Remaining production gates

The ten-request result is a smoke/load milestone, not proof of sustained
availability. Before claiming production readiness, validate sustained load,
SSE and disconnect behavior, long responses, continuation and session isolation,
controlled restart and rollback, and multi-hour soak under authorized conditions.
Investigate maintenance oscillation and the ~22-second observed mean recycle
cycle while preserving all safety checks. No extra live messages were submitted
as part of source synchronization.
