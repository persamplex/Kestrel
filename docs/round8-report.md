# Round 8: fused verification experiment

Candidate 0.4.10, [source branch](https://github.com/persamplex/Kestrel/tree/experiment/fused-verification-0410). Adds opt-in KESTREL_FUSED_VERIFICATION=1, combining immediate reads of already-hydrated model and privacy controls while retaining fresh selected-state checks, fallback bounded waits, verification after a change, and temporary-page checks. Eight added unit tests. Full isolated suite: 80 run, 79 passed, one skipped. Image built successfully.

## Live results

Prompt: `Reply with exactly PONG.` The benchmark requires HTTP 200, exact expected output after whitespace trimming, and finish_reason stop. Kestrel retained 2 CPU and 1.5 GiB, V10 retained 3 CPU and 2 GiB. Separate sequential deployments and small samples do not establish causal improvement.

| Batch | V10 (s) | Kestrel (s) |
|---|---:|---:|
| Baseline 0.4.9 | 9.266 | 7.669 |
| Baseline 0.4.9 | 4.730 | 8.794 |
| Candidate 1 | 5.206 | 6.289 |
| Candidate 2 | 4.612 | 8.191 |
| Candidate 3 | 6.244 | 5.578 |
| Candidate 4 | 5.404 | 5.792 |
| Candidate 5 | 4.165 | HTTP 500 (4.182 s) |

Candidate succeeded 4/5 vs V10 5/5. Candidate median among successful responses 6.040 s; V10 median 5.206 s. Candidate won one of four valid pairs; V10 won three; one invalid pair. Median valid paired gap +0.736 s. Baseline Kestrel median 8.232 s, but the failed candidate sample and changing V10 latency make the before/after comparison non-causal.

| Successful-request median | Baseline n=2 | Candidate n=4 |
|---|---:|---:|
| CDP calls | 41.5 | 32.5 |
| Mode/privacy validation (ms) | 808.742 | 690.613 |
| Ready button to verified identity event (ms) | 1583.007 | 1124.222 |

## Failure and decision

Candidate request five failed before send: expected composer length 31, observed length 0 after insertion. Recovery marked the session dirty; the existing guard rejected submission, with no automatic replay. Root cause and whether it is attributable to the new code are unproven. Do not remove the composer check or retry ambiguous submissions. Candidate rejected for deployment pending investigation. 0.4.9 restored, 0.4.10 retained as stopped experiment. V10 unchanged.

Raw data: [baseline](../benchmarks/round8/before.json), [baseline stages](../benchmarks/round8/before-stages.json), [candidate](../benchmarks/round8/after.json), [repeat](../benchmarks/round8/repeat.json), [combined](../benchmarks/round8/combined.json), [candidate stages including failure](../benchmarks/round8/after-stages.json).
