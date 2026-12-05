# Kestrel

**Kestrel is an independent, performance-focused evolution of web2api, built to compete with and eventually outperform Sam's V10.**

The goal is to build a better version than Sam's V10 while preserving the original engine, valid answers, and compatibility. This is a measurable engineering challenge, not a claim that Kestrel is already faster.

## Verified baseline (2026-12-05)

| Engine | End-to-end latency | HTTP | Result |
| --- | ---: | --- | --- |
| V10 | 6.227 s | 200 | Correct |
| Kestrel 0.4.0 | 10.397 s | 200 | Same correct answer |

**Current leader: V10** (4.170 seconds, ~67% faster relative to Kestrel's excess time over V10). These results are one request per engine, so they are not statistically conclusive.

Prompt: `Explain what a Docker container is in one short sentence.`

Kestrel 0.4.4 includes reliability/health and request validation changes; it has **not yet demonstrated a faster live response**.

## Engineering principles

1. Keep the existing browser/CDP architecture and authenticated profile intact.
2. Optimize only measured overhead: warm navigation, validation, message submission, and completion detection.
3. Preserve security checks, request/response semantics, streaming, and answer correctness.
4. Benchmark identical prompts over repeated runs, including warm and cold scenarios, reporting p50/p95, errors, and raw measurements.
5. Never commit session data, browser profiles, cookies, or API keys. Never describe a fixture benchmark as a live model benchmark.

## Target

Beat V10's 6.227s baseline in reproducible A/B tests, then improve sustained latency and reliability. No invented measurements.

## Source publishing

This repository is being initialized. Runtime profile data must stay on the deployment server. Subsequent commits will include scrubbed source code, build instructions, tests, and reproducible benchmark reports.
