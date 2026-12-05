# Round 10: structured answers, streaming and plain text

No production runtime/configuration change. Kestrel 0.4.9 and V10 retained their previous resource limits. Two synthetic tasks with known exact values: arithmetic and IPv4 subnetting. Four-second idle spacing is excluded from reported request latency. The benchmark checks values and types, finish reason, and for streams a DONE marker. It separately records first nonblank content rather than treating headers or role frames as a response. Six unit tests passed.

## Outcome

24 trials planned; 23 client outcomes recorded at snapshot. 22 HTTP 200 responses, seven accepted under the requested format and exact-value validator, one client timeout, 15 rejected JSON-format responses. The last planned Kestrel subnet repeat had no recorded client outcome because the SSH command exceeded its 60-second timeout. It is not counted as either success or failure.

Of 16 JSON trials, one passed the original validator (which permits one JSON code fence), 12 returned a literal escape wrapper around otherwise correct JSON, and three failed validation before synthetic answer text was retained. Their exact cause cannot be established from the records. The wrapper is invalid as raw JSON. Wrapper handling is diagnostic only; no automatic removal in production. All eight streaming trials returned one content chunk and valid stop/DONE but failed the JSON-format requirement.

## Streaming
Four streaming observations per engine across the two tasks and two wording variants.

| Metric | V10 | Kestrel |
|---|---:|---:|
| Median HTTP headers | 0.625 s | 0.600 s |
| Median first nonblank content | 4.503 s | 5.430 s |
| Content chunks per trial | 1 | 1 |

These describe delivery timing, not valid structured answers. Opening an SSE connection early does not establish faster delivery of actual content. The direct wording did not consistently accelerate these tasks.

## Plain-text alternative
Same values, explicitly requested semicolon-separated key=value format, not a substitute for JSON when that is required.

| Task | V10 | Kestrel |
|---|---:|---:|
| Arithmetic initial | 5.594 s | 4.672 s |
| Subnet initial | 5.452 s | 5.777 s |
| Arithmetic repeat | 5.067 s | client timeout at 25.068 s |
| Subnet repeat | 4.600 s | unrecorded |

Six of seven recorded plain-text trials passed; V10 4/4, Kestrel 2/3. Kestrel's initial arithmetic response was 16.5% faster than the paired V10 response, but the repeat timed out. No general speed advantage established. Different output formats and lengths preclude attributing changes solely to prompt wording. Both engines reported Docker healthy at snapshot, but one Kestrel request was still marked in flight; no further test was submitted.

## Decision
Do not silently rewrite prompts, truncate answers, remove output validation or count a premature streaming header as a successful response. The next engineering question is whether true progressive delivery and predictable structured output can be supported without sacrificing response integrity. This round is diagnostic work, not a new engine release or proven end-to-end speedup.

[Harness](../response_benchmark.py) · [Raw snapshot](../benchmarks/round10/snapshot.json)
