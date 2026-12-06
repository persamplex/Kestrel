# Changelog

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
