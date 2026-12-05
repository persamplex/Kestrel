# Round 9: prompt wording experiment

No engine changes. Kestrel 0.4.9 and V10 retained their existing deployments and limits (2 CPUs/1.5 GiB and 3 CPUs/2 GiB respectively). All requests used the same configured instant model and expected output PONG, verified after trimming whitespace with HTTP 200 and finish_reason stop. No automatic retries. The benchmark stops on a rate-limit response.

## Prompt variants
- baseline: Reply with exactly PONG.
- short: Say PONG.
- direct: Reply immediately with PONG only.

## Initial paired test
Three rotated blocks, each variant sent to both engines once per block. 18/18 successful.
| Prompt | V10 samples (s) | Kestrel samples (s) | V10 median | Kestrel median |
|---|---|---|---:|---:|
| baseline | 6.228, 5.114, 5.081 | 7.226, 7.022, 7.455 | 5.114 | 7.226 |
| short | 4.269, 4.655, 6.681 | 6.833, 6.170, 5.333 | 4.655 | 6.170 |
| direct | 5.943, 6.182, 4.625 | 4.537, 4.904, 7.242 | 5.943 | 4.904 |

Direct won two of three paired trials. A scheduling confound was detected: direct Kestrel samples all had queue wait below 0.1 ms, while baseline samples included two back-to-back requests. The raw comparison is not causal. Median per-request latency after subtracting measured queue time was baseline 5.542 s, short 5.333 s, direct 4.904 s.

## Follow-up with fixed idle spacing
Kestrel only; three rotated blocks, 4 seconds of idle spacing before each request (not counted in response latency). 9/9 successful, maximum observed queue wait 0.344 ms across all nine trials.

| Prompt | Samples (s) | Median (s) | Median observed verified-send to first content (ms) | Median validation (ms) |
|---|---|---:|---:|---:|
| baseline | 5.877, 5.690, 5.667 | 5.690 | 3411.606 | 750.048 |
| short | 5.433, 5.940, 4.917 | 5.433 | 3353.059 | 716.216 |
| direct | 4.748, 5.014, 5.112 | 5.014 | 2704.013 | 703.264 |

The direct prompt showed 11.9% lower median end-to-end response latency and 20.7% lower median observed verified-send to first content than baseline in this follow-up. It beat baseline in all three idle blocks; short was faster than direct in the third block. Median CDP calls remained 35 for every variant. The post-send interval includes network, upstream service, browser rendering and observation; it is not isolated model inference. Stage medians are independent and should not be added.

## Decision and limitations
This is evidence that prompt wording and/or upstream variation may affect observed latency, not proof that the word immediately accelerates model execution or that the website is the sole bottleneck. Only three observations per variant per phase, one simple expected answer, no direct measurement of upstream compute, unequal engine resources, and no V10 idle follow-up. Do not compare idle and back-to-back requests as equivalent throughput tests. Four-second spacing deliberately reduces queue contention but adds time between calls. Do not automatically rewrite user prompts or add universal directives based on this experiment. No production config or engine change.

New reproducible harness: [prompt_benchmark.py](../prompt_benchmark.py) (three unit tests passed). Uses temporary request ID correlation for numeric Kestrel timing fields; IDs, response bodies and credentials are not persisted. All 27 live responses were correct. Kestrel health confirmed after tests.

Raw samples: [paired](../benchmarks/round9/paired-combined.json), [idle follow-up](../benchmarks/round9/idle-combined.json).
