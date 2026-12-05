# Round 3: paired latency and resource limits

Date: 2026-12-05 UTC (server clock).
Both deployed services were healthy. Prompt: `Reply with exactly PONG.` Every measured response returned HTTP 200, finish_reason=stop, and matched the expected output under the harness's whitespace-trimming comparison. No automatic retries.

## Production resource limits (four pairs)

| Pair | V10 (3 CPU, 2 GiB) | Kestrel 0.4.4 (2 CPU, 1.5 GiB) | Kestrel - V10 |
|---|---:|---:|---:|
| A1 | 5.808 s | 7.185 s | +1.377 s |
| A2 | 6.518 s | 8.741 s | +2.223 s |
| B1 | 5.433 s | 5.779 s | +0.346 s |
| B2 | 4.957 s | 7.581 s | +2.624 s |
| Median | 5.620 s | 7.383 s | +1.800 s (median paired difference) |
| Empirical p95 | 6.518 s | 8.741 s | |

V10 won all four pairs. Small samples and unequal resources prevent general claims.

## Temporary equal-CPU experiment (two additional pairs)

Kestrel was temporarily assigned three CPU cores, matching V10's CPU limit. Its memory limit remained 1.5 GiB; V10 was untouched. Kestrel's CPU limit was restored to two afterward, and both containers were confirmed healthy.

| Pair | V10 | Kestrel | Kestrel - V10 |
|---|---:|---:|---:|
| C1 | 5.618 s | 5.816 s | +0.198 s |
| C2 | 5.260 s | 6.343 s | +1.083 s |
| Median | 5.439 s | 6.080 s | +0.640 s (median paired difference) |

The two profiled batches B and C showed mean Kestrel throttled time of 1.197605 s and 0.0128935 s per measured request, respectively (about 98.9% lower). Median paired gap narrowed from 1.485 s to 0.640 s. This supports investigating CPU scheduling, but does not establish a causal or sustained latency improvement. Throttling counters are cgroup totals and are not directly additive to end-to-end wall time.

## Resource observations, two requests per batch

| Measure | V10, B | Kestrel 2 CPU, B | V10, C | Kestrel 3 CPU, C |
|---|---:|---:|---:|---:|
| Mean CPU-seconds/request | 9.613 | 11.059 | 9.439 | 9.790 |
| Mean post-request memory (MiB) | 812.12 | 745.47 | 836.38 | 737.09 |
| Mean throttled seconds/request | 0.518 | 1.198 | 0.399 | 0.013 |

CPU-seconds include container background tasks, memory.current includes cgroup-accounted cache and the snapshots are not peak usage. They do not measure upstream model compute. The first batch A lacks resource counters.

## Engineering findings and changes

- One back-to-back Kestrel request spent 2.699 s waiting for a background warm preparation to release the request queue. Further controlled tests should distinguish idle and immediately consecutive requests.
- Added `profiled_benchmark.py` with exact expected-output checks, paired deltas, cgroup CPU/memory snapshots and atomic report writes. No response content or credentials are persisted.
- Five new tests added for pair validation, resource units, counter resets and atomic output. Full source suite: 59 run, 58 passed, 1 skipped, 0 failed, using the existing 0.4.4 runtime image and network-disabled test container.
- Production engine code unchanged this round; CPU configuration restored. This round establishes measurement infrastructure and identifies resource and queue contention, not a new engine release.

## Raw data

- [Batch A](../benchmark-round3-a.json)
- [Batch B](../benchmark-round3-b.json)
- [Batch C (equal CPU)](../benchmark-round3-c-equal-cpu.json)

The PONG task differs from the earlier Docker explanation prompt and must not be used to claim a direct speedup over those earlier response times.
