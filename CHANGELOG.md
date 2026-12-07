# Changelog

## Current source

- Route Chat Completions and the supported Responses subset through the same authenticated browser pipeline. Translate client-executed function calls and results in both directions.
- Use ordinary browser text for unstructured requests with tools disabled. Validate structured responses and tool calls before delivery, including JSON in recognized complete wrappers.
- Match complete normalized history and the previous assistant reply to continue a verified conversation. Protect eligible idle tabs for 300 seconds.
- Correlate browser input, submission, response extraction, parser offsets and SSE delivery by request ID. Add an explicitly armed one-shot private failure capture.
- Build the default runtime from the root Dockerfile and document local sign-in, readiness, integration and troubleshooting in the README.

## 0.4.25 — Update 15.2.5–15.2.6 (2026-12-07)

- Put the JSON output contract before caller history and repeat the format reminder after it. Normalize recognized JSON language labels and exterior formatting controls without changing string contents or accepting arbitrary prose.
- Preserve the concurrent buffered-final-text fix: prefer the correlated terminal text snapshot over intermediate rendered fragments; keep legacy delta streaming behavior separate.
- Buffer the terminal SSE payload until the owned worker has returned and released its lease. Record delivery state separately from model completion; let aiohttp finish EOF. A successful local write is not a client receipt acknowledgment.
- Preserve strict function-name, arguments, tool-choice and schema validation and the one-repair/no-replay guards. No plain-text fallback is enabled.
- Add privacy-preserving reply-shape counts and tests for Persian text, final-snapshot reconciliation, lease release and early client closure after DONE.
- Offline validation: 223 REST passes, one skip, 32 lab passes and the Chromium fixture suite. Live JSON compliance and OpenCode integration are not yet established.

## 0.4.25 — Update 15.2.3–15.2.4 (2026-12-06)

- Accept one complete JSON code fence, preserve strict semantic validation, and report reply-shape categories without logging model text. Keep the one-repair limit and original failure code on duplicate rejection.
- Extend explicitly enabled archive-first draft recovery on verified owned tabs to bounded large and formatted text, including inline rich-link icons. Preserve rendered text, raw text and HTML as private JSON before a guarded native edit; never render or execute archived HTML.
- Deduplicate identical extended archives with atomic publication and verified contents. Refuse attachments, embedded media, active turns, changed content, authentication challenges and unverified targets. Keep the original strict empty-composer guard.
- Add warm preparation readiness diagnostics. Live no-send recovery preserved a 22,794-character formatted draft and restored all four warm spares. No live model response was generated during this maintenance.
- Offline fixtures cover a 520,000-character draft, rich content, deduplication, changed snapshots, and unsafe recovery refusal. 217 REST passes, one skip, 32 lab passes, and the Chromium fixture suite.

## 0.4.25 — Update 15.2.2 (2026-12-06)

- Normalize replayed message objects by role. Preserve text, assistant refusals and historical function-call IDs/arguments. Omit response-only and client metadata (e.g. annotations or reasoning_content) from browser prompts; report bounded omitted paths in headers and metrics.
- Accept text content parts with optional cache metadata, text modalities and stream_options.include_obfuscation. Reject unsupported non-text modalities with an exact field path. Support up to 128 function definitions.
- Align Chat Completions response and SSE choice fields with the official schema: nullable logprobs, refusal, empty annotations when no citations are available, and null usage on requested stream chunks. Do not invent token counts or a final usage-total chunk. Refusals are valid results even under structured-output/tool-choice constraints.
- Regression: 214 REST passes, one skip, 32 lab passes and 17 isolated Chromium checks. Offline response replay covered; live model compliance and SDK integration remain unverified.

## 0.4.25 — Update 15.2.1 (2026-12-06)

- Add opt-in JSON protocol bridge for text conversations and client-side function call proposals. Validate output before returning JSON or buffered SSE; allow at most one format-only repair after verified completion in the same owned conversation. Never replay an uncertain send.
- Accept known unsupported control hints without fabricating usage or enforcing unavailable generation settings; expose ignored parameters in response headers. Support a bounded local JSON Schema subset.
- Correlate request, validation, model-attempt, repair and result diagnostics by request ID. Record final HTTP status, submission state, tool-call counts, aggregate input shape and fixed error categories, not message content.
- Add operator-armed private one-shot parsed JSON capture (five-minute arming window, maximum five retained files, explicit operator cleanup).
- Declare JSON Schema dependency; build the overlay image with selectable bridge mode. Synchronize runtime and prior legacy TTL fix.
- Offline validation: 208 REST tests passed, one skipped; 32 lab tests and 17 isolated Chromium checks passed. Live JSON bridge behavior remains unverified.

## 0.4.25 — Update 11–15.1 (2026-12-06)

- Synchronize the verified deployed Python runtime through Update 15.1, including text-only API contract, stage deadlines, unbounded generation observation with transport checks, and authenticated health endpoints.
- Add strict warm-blank verification, owned-target recycling, bounded same-target recovery/quarantine and guarded supervisor restart budgeting.
- Prioritize request admission and submission, adapt maintenance concurrency to CPU/RAM and demand, coalesce reset readiness observation, and combine guarded DOM activation without replaying uncertain sends.
- Report capacity starvation, maintenance limits and resource observations without treating shared container metrics as per-tab attribution.
- Fix a legacy non-recycling TTL deadlock: an expired idle owner is retired even when the same session is waiting, while active leases remain protected.
- Refresh old SPA mocks for the combined readiness snapshot; add Update 12–15.1 regression and Chromium fixture tests.
- Record sanitized live observations and limitations; 10/10 correct responses in one operator-run sample, but near-deadline acquisition and pressure evictions remain.
- Package version stays 0.4.25; runtime revision is 15.1. No production-readiness guarantee or live model test is implied by source publication.

## 0.4.25 — Update 09 / Update 10 (2026-12-06)

- Reconcile runtime source through Update 10, including dispatcher wakeups, owned-pool readiness, lifecycle diagnostics and per-method CDP timings.
- Replace unnecessary waits with bounded event-driven DOM checks; verify selection, privacy, navigation and send acknowledgment; avoid redundant UI actions.
- Add opt-in target-scoped background UI leases with verified ownership, unchanged CDP session, bounded focus checks and fail-closed behavior; retain the physical foreground mode as the default.
- Keep per-target mutation locks, same-session ordering, account guards, rate-limit handling and no automatic replay of uncertain submissions.
- Refresh regression fixtures and add background lease tests. Record sanitized operational measurements and charts; distinguish local overhead from destination response latency.
- Package version remains 0.4.25; Update 10 is a source milestone, not a newly built deployment image.

## 0.4.24 (owned fixture, unvalidated source candidate)
- Clarified the final Chromium/CDP-based Web2API objective; the owned fixture is a development step, not a local model or a completed production integration.
- Imported the latest server-side owned warm-spare changes.
- Added a standalone authenticated loopback fixture service with bounded dispatch,
  session context leases, SSE and JSON response paths, and configurable stage limits.
- Added nonblocking CDP frame writes and fail-closed handling of uncertain context creation.
- Added fixture-only Dockerfile, health check, deployment and rollback instructions.
- No production browser runtime changes. No tests, builds, model calls, or
  performance measurements executed for this candidate.
