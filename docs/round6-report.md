# Round 6: CDP wire profiling

## What changed

Experimental version 0.4.8 adds opt-in CDP timing with KESTREL_CDP_TIMING=1.
It separates websocket send time, time until a response is resolved, and time until the awaiting caller resumes. The timings account for a response arriving before send returns. It records only fixed, allowlisted command categories and numeric durations; no command parameters or payloads. Mouse press and release of the final send click are measured separately. The transport also cancels an abandoned pending future on send failure or cancellation. No new submission mechanism was enabled, and normal browser checks, authentication, rate-limit behavior and no-replay semantics are unchanged.

Source: [experiment/wire-timing-048](https://github.com/persamplex/Kestrel/tree/experiment/wire-timing-048).
Build succeeded. Network-isolated test suite: 69 run, 68 passed, 1 skipped. Five new test cases.

## Live comparison

Prompt: `Reply with exactly PONG.` Five pairs across two batches, alternating endpoint order within each batch. Every response matched PONG after trimming whitespace, had HTTP 200 and finish_reason stop. Kestrel allocation: 2 CPUs and 1.5 GiB; V10: 3 CPUs and 2 GiB. Not an equal-resource experiment. V10 unchanged.

| Pair | V10 (s) | Kestrel 0.4.8 (s) | Kestrel minus V10 (s) |
|---|---:|---:|---:|
| A1 | 6.412 | 7.729 | 1.317 |
| A2 | 6.060 | 7.541 | 1.481 |
| B1 | 5.401 | 6.296 | 0.895 |
| B2 | 5.561 | 9.144 | 3.583 |
| B3 | 7.216 | 6.083 | -1.133 |

Median V10 6.060 s, Kestrel 7.541 s. Empirical p95 7.216 and 9.144 s respectively (only five observations each). Kestrel won 1/5; V10 won 4/5. Median paired gap 1.317 s. The single win is not proof of sustained advantage. The code changes primarily improve measurement and cleanup, not response latency.

## Where the dispatch delay occurs

Five candidate requests; medians in milliseconds:
- Complete final send dispatch: 1696.937
- Final mouse press: 57.159
- Final mouse release: 1639.463
- Button readiness: 30.702
- Composer total: 422.381
- Post-ack observation: 3348.601

For the three mouse-release commands per request (includes model/privacy UI actions, not just final submission), median aggregate duration is 1689.077 ms, median websocket send time 1.029 ms, median response wait 1687.940 ms, and median caller resume time 0.399 ms. The independent medians are not additive. Response wait includes browser processing, CDP transport and reader scheduling, so this is not a direct measurement of renderer CPU or model computation. It strongly motivates investigating the browser-side execution of the release operation rather than Python serialization.

Mean container CPU-seconds per request: V10 10.991, Kestrel 12.038. Mean memory.current after response: V10 826.430 MiB, Kestrel 753.404 MiB. Mean throttled time: V10 0.356 s, Kestrel 1.668 s. These include background work and are not peak-memory or isolated model measurements.

## Deployment and next step

0.4.8 is deployed experimentally, with 0.4.7 preserved for rollback. No runtime source merge to main yet. The experiment has not demonstrated a causal end-to-end speed improvement; a separate controlled candidate and repeat trials are required. No authentication, privacy, rate-limit, identity or click verification safeguards should be weakened.

Raw data: [batch A](../benchmarks/round6/a.json), [batch B](../benchmarks/round6/b.json), [combined](../benchmarks/round6/combined.json), [stage and transport timing](../benchmarks/round6/stages.json).
