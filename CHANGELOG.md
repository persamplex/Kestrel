# Changelog

## 0.4.24 (owned fixture, unvalidated source candidate)
- Clarified the final Chromium/CDP-based Web2API objective; the owned fixture is a development step, not a local model or a completed production integration.
- Imported the latest server-side owned warm-spare changes.
- Added a standalone authenticated loopback fixture service with bounded dispatch,
  session context leases, SSE and JSON response paths, and configurable stage limits.
- Added nonblocking CDP frame writes and fail-closed handling of uncertain context creation.
- Added fixture-only Dockerfile, health check, deployment and rollback instructions.
- No production browser runtime changes. No tests, builds, model calls, or
  performance measurements executed for this candidate.
