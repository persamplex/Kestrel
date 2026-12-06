# 0.4.21 dynamic owned-fixture lab
Parent a4832f1f648901cefe3c38aef00c54593c8a5ae6. A Git bundle backup was
created before editing. Production HTTP engine and V10 are unchanged.

DynamicPool is independent of any external website. It retains each owned
fixture context for 300 seconds after successful release and refreshes the
expiry on reuse. A maintenance task prepares one unused fixture context,
including navigation/readiness, and replenishes it after allocation. Spare
availability is best effort, not instantaneous: at capacity or high memory
pressure the spare is unavailable, and new sessions wait within a deadline.
Maximum 12 contexts including spare, 2 dispatcher workers, 10 queued requests.
Memory hysteresis 80%/65% stops new admissions and drops only the unused
spare; unexpired successful sessions and active leases are not evicted.
Failed/ambiguous operations destroy their context rather than replay.
An unresolvable cleanup closes admission. No real account integration.

## Test results
20/20 unit tests (5 new), including 10 retained contexts plus spare, duplicate
session serialization, cancellation, failure cleanup, pressure and simulated
monotonic clock crossing 299, 301, 598 and 600 seconds. Full wall-clock
five-minute soak not performed.

38/38 real loopback HTTP calls through actual Chromium with scripted fixture
content (100 ms first / 250 ms final). Two waves per concurrency. No external
network. Peak sampled RAM below 1.5 GiB, CPU quota 2. First-content is
server-side observation, not streamed client byte.

| sessions | cold first p95 s | repeat first p95 s | repeat total p95 s | peak sampled MiB | retained + spare |
|---|---:|---:|---:|---:|---:|
|1|1.316|0.217|0.404|273.9|2|
|3|4.442|0.724|0.901|397.2|4|
|5|7.549|0.909|1.182|531.9|6|
|10|16.997|1.590|1.789|856.8|11|

Compared with earlier 3-tab fixture run, repeat first-content p95 for 10
sessions fell from 15.703s to 1.590s (89.9%); cold 10-session p95 increased
from 15.985s to 16.997s. Prewarm startup is excluded from request timing.
Only one run per configuration, small samples, no production/model speed
claim. Memory increases as sessions are retained. For 10 sessions, 11
navigations (10 contexts + spare) versus previous 20; no pre-shutdown
evictions, 10 session hits. End-of-test shutdown closes all fixture contexts.
See dynamic-results.jsonl.

Reproduce from repository root with existing trusted lab image:
```sh
docker run --rm --user 0:0 --network none --cpus=2 --memory=1536m \
 --memory-swap=1536m -v "$PWD:/lab:ro" -w /lab \
 --entrypoint python chatgpt-web2api:kestrel-0.4.19-lab \
 -m unittest labs.owned_async.test_dynamic labs.owned_async.test_pool labs.owned_async.test_engine -v

docker run --rm --user 0:0 --network none --cpus=2 --memory=1536m \
 --memory-swap=1536m -v "$PWD:/lab:ro" -w /lab \
 --entrypoint python chatgpt-web2api:kestrel-0.4.19-lab \
 -m labs.owned_async.dynamic_benchmark
```
Remaining: real-time TTL soak, fault injection during preparation/cleanup,
multiple repeated measurements, safe resource admission calibration,
supported-model-API streaming integration. No account multi-chat test was
performed in this iteration.
