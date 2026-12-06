# Kestrel

**Kestrel is an independent performance-focused evolution of web2api, built to compete with and eventually outperform Sam's V10.**

## Current Status — v0.4.19-lab (2026-12-06)

- The deployed browser-based 0.4.19-lab runtime is healthy; Chromium and CDP are connected.
- A live independent request returned HTTP 200 in 35.388 s. Observed navigation: 25.424 s; submission: 2.079 s; response observation: 7.271 s; first observed content: 35.003 s.
- The separate 0.4.23 local-Qwen experiment was stopped because it is not the browser runtime. Its latency is not comparable.
- V10 remains unchanged.
- The server source and GitHub main source are not yet reconciled. This status update does not claim that main builds the deployed 0.4.19 runtime.
- The global request lock, full navigation fallback, and queue timeouts remain unresolved. The isolated 0.4.22 fixture is not deployed.

### Target lifecycle for authorized browser integrations

Each independent conversation owns a separate page; follow-ups reuse that conversation's page while it is valid. Idle lifetime is 300 seconds after the last completed request, with active requests protected from eviction. Test isolated asynchronous dispatch, per-session locking, cancellation, bounded resource usage, and warm preparation against an owned fixture before deployment. Keep authentication, privacy, rate limits, and ownership checks intact. No speedup is claimed without comparable measured results.

## Live results (2026-12-05)

| Run | V10 | Kestrel | HTTP |
| --- | ---: | ---: | --- |
| Original (0.4.0) | 6.227 s | 10.397 s | Both 200 |
| Follow-up (0.4.0) | 6.828 s | 12.217 s | Both 200 |
| Warm deployment (0.4.4) | 5.874 s | 8.290 s | Both 200 |

Prompt: `Explain what a Docker container is in one short sentence.`

Kestrel 0.4.4 completed the request in 32.1% less time than the immediately preceding Kestrel 0.4.0 observation. V10 remains faster by 2.416 s in the latest pair. These are individual observations, not a statistically established speedup. The paired harness checks nonempty content and stop finish reason, not semantic equivalence unless an expected exact output is specified.

## Configuration and deployment

V10 had warm preparation enabled and 3 CPU cores / 2 GiB RAM. Kestrel 0.4.0 had warm preparation disabled and 2 CPU cores / 1.5 GiB RAM. Kestrel 0.4.4 retains the smaller resource limits, with the existing warm preparation enabled. Observed Kestrel navigation: 3.571 s -> 0.006 s; validation: 2.997 s -> 0.862 s; submission: 1.975 s -> 1.224 s. The latest CDP call count was 34 versus 80. The comparison combines version and configuration changes, so causal attribution requires further controlled trials. The initial upgrade failed due to the Chromium profile hostname lock; rollback restored service, and a second deployment preserving the original hostname succeeded without deleting the profile lock or session data. The old container is retained for rollback.

## Source and build

Kestrel 0.4.4 source, tests, and deployment files are imported from the server snapshot; 72 tracked files matched by Git blob hash (other paths were deliberately modified documentation, benchmark formatting, or a redundant empty marker). See `KESTREL.md` for design notes. The original standalone Dockerfile builds the runtime; `Dockerfile.kestrel` expects the existing V10 base image.

```bash
docker build -t kestrel:0.4.4 .
python -m unittest discover -s tests -v
```

The full GitHub source snapshot was tested inside the existing 0.4.4 image in a network-isolated container: 53 passed, 1 skipped, 0 failed (54 total).

## Paired benchmarking

Set `BENCH_KEY_A` and `BENCH_KEY_B` in the local environment, then run `paired_benchmark.py --a URL_A --b URL_B --model MODEL --prompt 'PROMPT' --pairs 10 --output report.json`.

The benchmark alternates order, reports success/failure counts and p50/p95 only for valid responses, and does not store keys or response content. Use `--expect PONG` for a deterministic output check. It measures full HTTP response latency, not internal model inference.

Raw reports: `benchmark-live-existing.json`, `benchmark-round-current.json`, `benchmark-round-warm-044.json`.

## Engineering principles

1. Preserve authentication, privacy and identity checks, valid response semantics, and streaming.
2. Optimize only measured overhead.
3. Compare equivalent configurations and repeat trials.
4. Keep credentials, cookies, and runtime profiles off GitHub.
5. Release changes only with reproducible tests and disclose failed attempts.

## Round 3: paired resource profiling

Six paired PONG trials, twelve correct responses. The latest evidence is in [the Round 3 report](docs/round3-report.md). Kestrel remains behind V10; matching CPU limits temporarily reduced observed throttling. Production limits were restored. The new `profiled_benchmark.py` records cgroup CPU and memory snapshots and failure-aware paired statistics. Full suite: 58 passed, one skipped.

## Round 4: warm scheduling experiments

Two experimental versions were built, deployed and measured in six paired PONG trials (12/12 correct responses). Neither improved observed end-to-end latency over 0.4.4, so the baseline was restored. The source branches, raw measurements and rejected hypotheses are documented in the [Round 4 report](docs/round4-report.md). The main runtime remains 0.4.4.

## Round 5: send-readiness and stage timing

0.4.7 experimental branch: local readiness median 117.1 → 10.8 ms; live candidate median 7.659 s versus 0.4.4 baseline 8.282 s (two pairs per batch, not a causal speedup). V10 remains ahead. 63 tests passed, one skipped. See [Round 5 report](docs/round5-report.md) for all measurements and limitations.

## Round 6: CDP wire profiling

Experimental 0.4.8: 10/10 correct live responses, Kestrel wins 1 of 5 pairs, V10 wins 4. Medians 7.541 s vs 6.060 s. Final mouse release median 1.639 s; transport timing locates most measured delay before the browser response arrives. 68 tests passed, one skipped. This is diagnostic work rather than a proven speedup. See [Round 6 report](docs/round6-report.md).
