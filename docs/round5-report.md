# Round 5: send readiness and stage-level profiling

## Experimental implementation
Branch: [experiment/send-observer-047](https://github.com/persamplex/Kestrel/tree/experiment/send-observer-047).

0.4.7 adds an opt-in, read-only readiness observer (KESTREL_SEND_READY_OBSERVER=1). The actual click still requires the existing fresh hit test; disabled, covered, wrong-form and stop-button guards remain intact. No automatic replay. Ten additional timing fields describe local send stages without storing prompts, responses, session IDs or credentials.

The candidate built successfully. Network-isolated tests: 64 run, 63 passed, 1 skipped, 0 failed. Five added tests cover revalidation, stale observer state, timeout, immediate readiness and no replay after uncertain click.

## Local Chromium fixture
Ten trials per mode, with a disabled button enabled after controlled delays. Every trial produced exactly one click.
| Measure | Polling | Observer |
|---|---:|---:|
| Median ready-to-click delay | 117.1 ms | 10.8 ms |
| Empirical p95 | 277.8 ms | 14.7 ms |
| Median CDP calls | 4 | 5 |

The 90.8% reduction is for readiness latency only. This is not a model benchmark. The observer adds a call in the median case. The first fixture attempt failed due to a test-page JavaScript error, corrected before collecting the above samples.

## Live comparison
Prompt: `Reply with exactly PONG.` Two pairs per batch, alternating endpoint order. Same Kestrel resource limits (2 CPUs, 1.5 GiB); V10 retained 3 CPUs and 2 GiB. All eight responses passed exact expected output after whitespace trimming, HTTP 200 and stop finish reason.

| Batch | V10 samples (s) | Kestrel samples (s) | Kestrel median (s) |
|---|---|---|---:|
| Baseline 0.4.4 | 5.562, 4.575 | 8.917, 7.647 | 8.282 |
| Candidate 0.4.7 | 5.771, 5.012 | 7.776, 7.541 | 7.659 |

Observed Kestrel median decreased by 0.623 s (7.5%). V10 won all four pairs; the candidate batch's median paired difference was 2.267 s. A restart, different browser state and upstream latency variations confound this sequential comparison. It does not establish that the observer caused the full improvement.

## Newly measured stages
Candidate samples, milliseconds:
| Stage | Request 1 | Request 2 |
|---|---:|---:|
| Queue | 0.090 | 2106.365 |
| Navigation | 5.082 | 15.221 |
| Mode/privacy validation | 722.338 | 811.211 |
| Composer total | 612.997 | 310.013 |
| Send readiness | 40.674 | 15.446 |
| Send dispatch | 1681.138 | 1314.411 |
| Capture/ack | 1.400 | 2.458 |
| Post-ack observation | 4639.591 | 2909.712 |

Stages are wall-time observations, not internal model compute. The send-dispatch stage is much larger than send readiness in this sample. Its measurement includes waiting for the browser to acknowledge CDP input and is not proof of a specific browser internal cause. Future analysis should distinguish browser input handling and command transport from upstream work without bypassing any verification or rate limits.

The experiment stays on a separate branch because the observed end-to-end improvement is not yet a controlled, reproducible advantage.

## Raw data
[Local fixture](../benchmarks/round5/fixture.json) · [Baseline](../benchmarks/round5/before.json) · [Candidate](../benchmarks/round5/after.json) · [Stage timing](../benchmarks/round5/stages.json)
