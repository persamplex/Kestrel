# Round 4: removing warm queue contention without hiding regressions

## Method
Two paired requests per configuration, alternating V10/Kestrel and Kestrel/V10. Prompt: `Reply with exactly PONG.` Each accepted response matched the expected output under the benchmark's whitespace-trimming comparison, returned HTTP 200, and ended with stop. Kestrel used 2 CPUs and 1.5 GiB RAM throughout; V10 used its unchanged 3 CPU/2 GiB allocation. Experimental deployments required restarts; upstream model and browser timing may vary, so these small batches do not establish causal speedups.

| Configuration | V10 samples (s) | Kestrel samples (s) | Kestrel median (s) |
|---|---|---|---:|
| Baseline 0.4.4 | 6.512, 5.034 | 7.033, 7.245 | 7.139 |
| Priority 0.4.5 | 6.007, 5.240 | 7.928, 7.741 | 7.835 |
| Navigation-only 0.4.6 | 5.471, 5.004 | 7.302, 7.778 | 7.540 |

All 12 requests passed; V10 won all six pairs.

## Experiment 1: foreground-priority scheduling (0.4.5)
Branch: [experiment/warm-priority-045](https://github.com/persamplex/Kestrel/tree/experiment/warm-priority-045).
Adds a 300 ms idle grace before speculative work, rejects warm tasks when foreground work is queued, and cooperatively abandons read-only preflight if a request arrives. Actual mutation remains guarded and foreground privacy/model verification remains intact.
In a network-disabled fixture with a synthetic 200 ms warm job and a request arriving after 20 ms, ten trials each gave median queue wait 180.669 ms (0.4.4) vs 0.013 ms (0.4.5). This is a local scheduling fixture, not a live upstream response benchmark.
Second consecutive live request: queue wait 2500.807 -> 0.135 ms, but navigation 10.095 -> 2403.164 ms. Full latency 7.245 -> 7.741 s. The work moved rather than disappearing. Rejected for production. 65 passed, 1 skipped.

## Experiment 2: navigation-only warm work (0.4.6)
Branch: [experiment/warm-nav-only-046](https://github.com/persamplex/Kestrel/tree/experiment/warm-nav-only-046).
Opt-in flag KESTREL_WARM_NAV_ONLY=1 removes speculative preference changes; the real request still verifies and applies both model and privacy settings before sending. Baseline scheduler retained.
Second consecutive request: queue 2415.624 ms, navigation 4.135 ms, total 7.778 s. Both samples returned valid responses but the batch median was worse than baseline. Rejected for production. 62 passed, 1 skipped.

## Decision
Both candidate images built and answered real requests, but neither established a latency advantage. Roll back to 0.4.4, retain the two candidate images and source branches. No browser profile or API credential is published. Next research should measure the actual work in a navigation stage, rather than only the location where the client waits. All authentication, rate-limit and identity checks must be preserved.

## Raw data
[Baseline](../benchmarks/round4/baseline.json) · [0.4.5](../benchmarks/round4/priority-045.json) · [0.4.6](../benchmarks/round4/nav-only-046.json)
