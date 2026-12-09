# Live streaming operations

[Back to README](../README.md)

## Request lifecycle

API eligibility check → CDP public updates → ContentStream projection → final validation → remaining content and validated tool calls → terminal SSE events.

## Verification

Correlate browser_input, network_reply_complete and live_content_complete by request ID. Check live_content_enabled, upstream public updates, projected frames and fallback reason. Verify multiple content deltas before completion, exact reconstructed text and terminal [DONE]. Never publish raw prompts or credentials.

## Rollback

Set KESTREL_LIVE_UNVALIDATED_JSON=0 for validation-first JSON delivery or KESTREL_LIVE_CONTENT=0 to disable incremental delivery. Apply environment changes through deployment configuration, preserving the data volume. Docker restart alone does not change configured environment.

## Regression tests

Run test_live_content, test_live_priority, test_stream_guard and test_stream_progress using unittest. Offline tests do not replace end-to-end SSE verification.
