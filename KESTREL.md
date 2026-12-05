# Web2API Kestrel

Kestrel aims to become a faster, more reliable version of Sam's V10, without replacing the underlying browser-based engine.

## Existing functionality

- Bounded HTTP request admission and queue deadlines
- Request latency breakdown and CDP call counts
- Authenticated metrics and separate health/readiness semantics
- Optional reflex completion detection, behind `KESTREL_REFLEX=1`
- Privacy-aware telemetry that does not intentionally store API keys, prompts, or replies

## Baselines

- V10: 6.227s
- Kestrel 0.4.0: 10.397s
- One valid request per variant. No statistical confidence yet.
- 0.4.4 correctness tests: 50 passed, 1 skipped, 0 failed (prior recorded run; not independently reproduced on GitHub Actions).

## Roadmap

1. Profile browser initialization, validation and submission on identical prompts.
2. Reduce repeated CDP calls and reuse warmed page state where safe.
3. Benchmark at least ten paired requests per version, with p50 and p95 and raw observations.
4. Release only after correctness, authentication, and streaming regression checks.

Never publish session cookies, API keys, browser profiles, or Docker runtime volumes.
