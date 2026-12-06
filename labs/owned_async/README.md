# 0.4.20 owned async laboratory (not production)

Base: lab/0.4.19-handoff, b1d42bbaa9920447a687a7ee43388e3ee769642d.
Server directory is not a Git checkout. Byte comparison against this base:
74 identical, 17 changed, 38 missing tracked files. No server deployment or V10
changes were made. A Git bundle of the base was created before editing.

## Architecture
- Standalone dispatcher: 2 workers, 10 pending requests, 30 s queue deadline.
- One active operation per session, eligible-session scheduling prevents a blocked
  session at the head of the queue from blocking independent work.
- Local HTTP fixture with ephemeral bearer authentication and bounded request
  body; no external endpoint, no production auth/rate limiter changes.
- Session-owned Chromium browser contexts; adaptive pool recovered from the
  0.4.18 experimental patch, isolated from production code. Capacity 3, TTL
  300 s, idle LRU, pressure thresholds 80% and 65%, no active eviction.
- Attach/navigation/submission/first-content/completion deadlines independent;
  request cancellation; no automatic retry after uncertain submission.
- JSON request logs use process-local HMAC session aliases and exception types,
  not exception messages, user content, cookies, credentials or URLs.
  CPU counter is cumulative cgroup usage; lock wait is included in queue wait.
  Recovery events field reserved, not yet populated; detach and pool cleanup
  require additional fault injection. CDP latency excludes target creation and
  attach/detach. No durable idempotency ledger across processes.

## Reproduce (run from repository root)
```sh
docker run --rm --network none --user 0:0 --cpus=2 --memory=1536m \
  --memory-swap=1536m -v "$PWD:/lab:ro" -w /lab \
  --entrypoint python chatgpt-web2api:kestrel-0.4.19-lab \
  -m unittest labs.owned_async.test_engine labs.owned_async.test_pool -v

docker run --rm --network none --user 0:0 --cpus=2 --memory=1536m \
  --memory-swap=1536m -v "$PWD:/lab:ro" -w /lab \
  --entrypoint python chatgpt-web2api:kestrel-0.4.19-lab \
  -m labs.owned_async.benchmark
```

Local test image reused; isolated container with no external network, no
production profile, credentials, or mounted runtime directories. Use only
trusted checkout files in this root-run disposable fixture.

## Measured server results, 2026-12-06

15/15 unit tests passed (9 pool, 6 dispatcher). 38/38 loopback HTTP calls
completed correctly through real Chromium in two waves at each concurrency.
Raw aggregate results in benchmark-results.jsonl.

| Concurrency | Success | Cold p95 total | Repeat p95 total | Cold first-content p95 | Repeat first-content p95 | Sampled peak RAM |
|---|---|---|---|---|---|---|
| 1 | 2/2 | 2.158 s | 0.307 s | 1.958 s | 0.117 s | 253.7 MiB |
| 3 | 6/6 | 5.769 s | 0.720 s | 5.509 s | 0.502 s | 390.4 MiB |
| 5 | 10/10 | 7.974 s | 8.391 s | 7.747 s | 8.195 s | 382.7 MiB |
| 10 | 20/20 | 16.201 s | 15.880 s | 15.985 s | 15.703 s | 380.9 MiB |

38 structured request records, max 2 active workers. Across all waves,
median queue wait 2715.89 ms, pool wait 887.89 ms, navigation 1081.56 ms,
measured CDP command time 1294.66 ms (overlaps navigation). Maximum queue
wait 14104.30 ms. Cold/repeat p50 and CPU seconds are in the JSONL. CPU
seconds include teardown; RAM is 50 ms samples after browser startup, not
a guaranteed lifetime peak. Percentiles use nearest rank, tiny samples.

The fixture uses 100/250 ms scripted first/final content. First-content is
observed server-side, NOT first client streaming byte (HTTP response is
returned after completion). At 5 and 10 sessions the 3-context pool churns,
so repeat workloads are not warm. Only retained session reuse was validated;
proactive prewarming was not implemented. No comparison to production speed
is valid. No supported model API live call was made; no authorized provider
credential was established. No claim of sub-2 s real model performance.

## Next acceptance gates
- Measure actual client streaming via a supported model API, with separately
  reported upstream TTFT, network and local overhead.
- Production authorization, per-principal rate limits, durable idempotency,
  bounded shutdown and recovery logging are mandatory integration gates.
- Run repeated cold/warm waves, full five-minute TTL soak, fault injection,
  and tune capacity based on measured memory headroom and churn.
- Reconcile exact server source before any production integration.
