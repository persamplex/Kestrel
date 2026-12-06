# 0.4.22 owned fixture candidate
Base ecf7b98e4e19f0d4d9cc859aa0146a6afede2f82. No changes to production runtime.
Changes: preserve owner reservation during expired-context disposal, prohibit
reuse past TTL, recheck pressure after preparation, add a bounded session-scoped
in-memory request registry (600 seconds after terminal result, max 1024 entries).
Duplicate IDs return HTTP 409, including after an ambiguous failure. This does
not provide durable exactly-once semantics across process restarts.
23 unit tests passed (1.006s). 38/38 fixture HTTP requests passed; 4/4 duplicate
probes returned 409. No external model was queried. Network disabled; CPU quota
2, memory and swap limits 1536 MiB. Peak sampled memory 863.6 MiB.
See dynamic-results-0422.jsonl. First content is observed server-side, not streamed.
Only one run per configuration. Prior 10-session repeat first p95 1.590s versus
new 2.203s; no speedup claimed. Wall-clock five-minute soak not performed.
Supported model API key not present in the SSH shell; real model validation
not performed. Production browser sessions and V10 untouched.
