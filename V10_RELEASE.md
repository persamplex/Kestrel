# V10 queue-fast source snapshot

Source baseline: the deployed V10 queue-fast image, dated 2026-12-05.
This branch is independent of the V12 experiments.

## Changes

- Conservatively validated warm views and visible-UI navigation.
- Queue-aware preparation and queue wait telemetry.
- Turn-correlated response rendering and completion handling.
- Persistent browser transport and timing diagnostics.
- Regression tests for draft preservation, warm navigation, request identity
  and queue scheduling.

Browser profile data, session material, local API keys and private deployment
configuration are deliberately excluded. Profile-specific draft preservation
is optional; no archived draft is distributed.

The implementation is single-tab and serialized by default. Contending
requests can still incur queue delay. Startup preparation is not guaranteed,
and the observed performance is not a service-level guarantee.

## Local verification

The V10 Python regression tests and the local Chromium fixture run without
contacting an external service. The fixture verifies that a different
conversation, prompt identity, document or pinned turn is rejected.

Run only against an authorized service and respect its usage and access
controls. No production session data is needed for the local regression tests.
