# Round 7: confirmed-send timing and submission-path comparison

## Candidate
Version 0.4.9 adds monotonic timing for the existing verified identity-match event; no new request payloads or message identifiers are stored. Three tests cover timestamp eligibility, closed scopes and out-of-window timestamps. The complete isolated suite ran 72 tests: 71 passed, one skipped. Build succeeded.

Both configurations use the same candidate image and the existing guarded UI paths. Native mouse dispatch is compared against the pre-existing opt-in DOM button activation. Authentication, privacy, rate limits, identity checks and no-replay behavior remain unchanged. The DOM path is not a newly invented submission method.

Source: [experiment/observation-timing-049](https://github.com/persamplex/Kestrel/tree/experiment/observation-timing-049).

## Live benchmark
Prompt: `Reply with exactly PONG.` Two native pairs and five DOM pairs in sequential batches, alternating endpoint order within each batch. Every one of the 14 HTTP responses returned 200, matched the expected output after whitespace trimming, and finished with stop. Kestrel retained 2 CPUs and 1.5 GiB; V10 retained 3 CPUs and 2 GiB. Separate restarts, browser state, sample sizes and upstream variability prevent causal conclusions.

| Mode | V10 (s) | Kestrel (s) |
|---|---:|---:|
| Native 1 | 5.609 | 7.450 |
| Native 2 | 4.983 | 7.360 |
| DOM 1 | 5.414 | 5.984 |
| DOM 2 | 4.366 | 7.268 |
| DOM 3 | 4.696 | 6.271 |
| DOM 4 | 4.833 | 6.652 |
| DOM 5 | 6.256 | 5.032 |

Native median Kestrel 7.405 s; DOM median 6.271 s (15.3% lower observed latency). DOM V10 median 4.833 s. DOM median paired gap +1.575 s versus native +2.109 s. DOM Kestrel won 1/5; V10 won 4/5. Across both modes V10 won 6/7. The 5.032 s result was 19.6% lower latency than its paired V10 response, not evidence of sustained dominance. The comparison with earlier round 5 baseline (8.282 s) gives a 24.3% observed decrease across rounds, not a controlled speedup.

## Timing analysis
Independent medians in milliseconds:
| Stage | Native (n=2) | DOM (n=5) |
|---|---:|---:|
| Dispatch duration | 920.498 | 1116.223 |
| Ready button to verified identity event | 1351.671 | 1115.337 |
| Verified identity to dispatch return (signed) | -431.173 | 2.623 |
| Capture wait after dispatch | 431.865 | 0.120 |
| Verified identity to first observed content | 4018.456 | 2824.863 |
| Queue | 899.833 | 0.129 |

The identity event is an observed, verified matching send, not a measurement of upstream inference starting. Negative signed offsets mean the match arrived after dispatch returned. DOM mode reduced the observed ready-to-match median by 17.5%, despite increasing median dispatch duration. It does not prove that the local action caused the difference.

DOM-only median JavaScript execution 92.6 ms, button activation 91.3 ms, total round trip 1115.539 ms, and after-JavaScript delay 1015.905 ms. The latter is based on validated cross-clock measurements and includes browser/transport/event processing, not isolated renderer CPU. Independent medians must not be added.

Mean CPU-seconds in DOM batch: Kestrel 10.081 vs V10 8.116. Mean post-request memory.current: 825.28 MiB vs 888.08 MiB; mean throttled seconds: 0.974 vs 0.192. These include container background work and are not peak memory or model compute.

## Decision
0.4.9 is experimentally deployed with DOM mode enabled; native 0.4.9 and 0.4.8 are retained for rollback. Both active engines healthy and five candidate responses verified after the second deployment. Runtime source stays on the experimental branch. Next controlled test should interleave the two submission modes with comparable browser state, equal resources where possible, and larger samples. No claim that V10 has been sustainably beaten.

## Raw data
[Native](../benchmarks/round7/native.json) · [Native stages](../benchmarks/round7/native-stages.json) · [DOM batch 1](../benchmarks/round7/dom.json) · [DOM batch 2](../benchmarks/round7/dom-repeat.json) · [DOM combined](../benchmarks/round7/dom-combined.json) · [DOM stages](../benchmarks/round7/dom-stages.json) · [JS timing](../benchmarks/round7/dom-js.json)
