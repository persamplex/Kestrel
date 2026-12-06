# Kestrel 0.4.25 — Update 09 and Update 10

## Scope

This source synchronization captures the runtime code observed in the existing deployment on 2026-12-06. It includes earlier post-0.4.25 runtime refinements to dispatcher scheduling, pool readiness and lifecycle diagnostics. The package version remains 0.4.25. No deployment image rebuild is implied.

## Update 09: bounded observation and single attempt

- Use event-driven DOM observation with bounded fallback checks; observe actual readiness instead of assuming a fixed delay succeeded.
- Validate visible, enabled, hit-testable controls, confirmed radio and slider state, and menu closure. Avoid unnecessary actions when current state is already correct.
- Confirm the requested route and editable, blank, idle composer for scoped navigation.
- Observe composer selection before insertion and acknowledge a send by correlated request identity, a confirmed DOM transition or an independently anchored turn. Unknown outcomes stop rather than resubmit.
- Necessary network deadlines, account guards, circuit breakers, recovery behavior and legacy paths remain in place.

## Update 10: target-scoped UI leases

The experimental REST pool can select either physical foreground coordination (default) or an explicitly configured background mode. The background mode uses Chromium's supported page-scoped focus emulation only for uniquely owned worker targets; it is not evidence that the physical browser window is active. The original login page is excluded. It verifies the page target on the CDP connection, requires the same socket throughout the lease and checks account readiness before submission. A failure stops the request; it does not switch to a different target or replay a send. No provider authentication, verification, quotas or account controls are disabled.

The mode is controlled by the local deployment setting `KESTREL_UI_EXECUTION_MODE` (accepted values: `foreground`, `background`). If present, the container's local UI-mode file supplies a default; an explicit environment setting takes precedence. The legacy and single-driver routes are unchanged. This option is experimental and must only be used for authorized browser integrations; supported provider APIs are preferred for production.

A page's emulation is confined to its owned CDP session and each UI lease is independently verified. Existing per-target mutation locks and session ordering remain necessary. Background lease telemetry is distinct from physical foreground activations. On rollback, use the default foreground mode and restart through the normal deployment process; do not retry an uncertain request.

## Validation

Source regression: 133 REST tests (132 passed, one skipped) and 32 isolated-lab tests passed. Background gate tests verify simultaneous leases, exclusion of the login target and duplicate owners, rejection of CDP target mismatch, socket drift, emulation errors, unconfirmed focus and guard failure. Separate local Chromium experiments verified two independent tabs with one click each and Update 09 model/privacy state transitions. Deployment observations were supplied by the operator; no new external benchmark was executed as part of this source synchronization.

| Observed deployment sample | Result |
| --- | ---: |
| Update 09 parallel pair wall time | 15.629 s |
| Update 10 parallel pair wall time | 10.776 s |
| Same-conversation follow-up | 4.417 s |
| New conversation in same pair | 9.107 s |

See the [README](../README.md) for charts and [aggregate observations](../benchmarks/update10/observations.json) for exact values, conditions and limitations. The live samples are small, include destination response latency and do not establish population percentiles, long-term reliability or performance guarantees.

## Remaining work

Separate per-request overhead from destination response latency, validate longer controlled workloads and resource pressure, and test clean image builds. Keep the existing safety checks intact. No secrets, account data, raw production logs or live conversation identifiers are published.
