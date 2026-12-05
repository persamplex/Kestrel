# Kestrel

**Kestrel is an independent performance-focused evolution of web2api, built to compete with and eventually outperform Sam's V10.**

The goal is to build a better version than Sam's V10 while preserving the original engine, valid answers, and compatibility. This is a measurable engineering challenge, not a claim that Kestrel is already faster.

## Live baseline (2026-12-05)

| Run | V10 | Kestrel 0.4.0 | HTTP |
| --- | ---: | ---: | --- |
| Original | 6.227 s | 10.397 s | Both 200 |
| Follow-up | 6.828 s | 12.217 s | Both 200 |

Prompt: `Explain what a Docker container is in one short sentence.`

Current leader: V10. The follow-up validates nonempty responses and a stop finish reason, not semantic equivalence. There are only two observations per engine. No claim of statistically significant speedup is made. Raw reports: `benchmark-live-existing.json`, `benchmark-round-current.json`.

A configuration audit found V10 runs with warm preparation enabled and 3 CPU cores / 2 GiB RAM; Kestrel 0.4.0 had warm preparation disabled and 2 CPU cores / 1.5 GiB RAM. Its follow-up navigation took 3.571 s and validation took 2.997 s, versus V10's 0.027 s and 0.949 s. Future comparisons must report those confounders. No guards should be removed to improve speed.

## Source and build

Kestrel 0.4.4 source, tests, and deployment files are imported from the server snapshot; 72 tracked files matched by Git blob hash (other paths were deliberately modified documentation, benchmark formatting, or a redundant empty marker). See `KESTREL.md` for design notes. The original standalone Dockerfile builds the runtime; `Dockerfile.kestrel` expects the existing V10 base image.

```bash
docker build -t kestrel:0.4.4 .
python -m unittest discover -s tests -v
```

The original test suite was independently rerun inside the existing 0.4.4 image in a network-isolated container: 50 passed, 1 skipped. Two new benchmark-statistics tests passed on the host. This is not a live 0.4.4 speed measurement.

## Paired benchmarking

Set `BENCH_KEY_A` and `BENCH_KEY_B` in the local environment, then run `paired_benchmark.py --a URL_A --b URL_B --model MODEL --prompt 'PROMPT' --pairs 10 --output report.json`.

The benchmark alternates the order, reports success/failure counts and p50/p95 only for valid responses, and does not store keys or response content. Use `--expect PONG` for a deterministic output check. It measures full HTTP response latency, not internal model inference.

## Engineering principles

1. Preserve authentication, privacy and identity checks, valid response semantics, and streaming.
2. Optimize only measured overhead.
3. Compare equivalent configurations and repeat trials.
4. Keep credentials, cookies, and runtime profiles off GitHub.
5. Release changes only with reproducible tests and disclose failed attempts.
