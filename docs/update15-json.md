# Kestrel Update 15.2.6 — JSON bridge and diagnostics

The package remains 0.4.25. The authenticated metrics endpoint reports runtime
revision 15.2.6 and json_bridge_enabled. The JSON bridge is an experimental
text adapter, not native provider tool calling or guaranteed structured output.
Use only with authorized browser access; use supported APIs for production.

## Configuration

Set KESTREL_JSON_BRIDGE=1 before starting the process. If the variable is
absent, /app/kestrel-json-bridge-mode containing 1 enables it. The overlay image
uses build argument KESTREL_JSON_BRIDGE_MODE=1 by default; set it to 0 for the
legacy strict text path. Explicit environment settings take precedence. Change
mode only while idle. Preserve existing authentication and owned-tab guards.

The bridge preserves text conversation history (including tool results), and
uses a JSON envelope with caller-supplied task context and function definitions.
It does not elevate caller system/developer roles to actual platform roles.
Output must parse as a single object with content and tool_calls. Function names
must be declared and permitted by tool_choice. Arguments must parse as an
object; supported schemas are validated locally. Strict tool and response
schemas are limited to a bounded local subset (no external references).
The client is responsible for validating and authorizing any actual tool action.

## Chat Completions message compatibility

The request contract follows the supported text/function subset of the official
[Chat Completions create reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
Replayed assistant response objects may include annotations, null audio, or
client-only extensions. The bridge normalizes input by role, retaining
text, participant names, refusals, historical function calls and tool-result
linkage. Other nonsemantic metadata is omitted from the model prompt.
Omitted message paths (up to 32, filtered for common secret patterns) are
reported in X-Kestrel-Ignored-Message-Fields and authenticated metrics.
Use documented content and tool-call fields for task-critical data; do not
put instructions in extension fields. Nonempty media fields, unsupported
content-part types and malformed historical calls are rejected explicitly.
The adapter accepts tool-result text without an ID for legacy clients, but
does not invent linkage. Custom tools and deprecated top-level functions/
function_call remain unsupported.

The response includes nullable logprobs and refusal; annotations is an empty
array unless supported citation information is available (this adapter does
not create citations). An explicit model refusal is accepted as a terminal
result even when a tool choice or JSON response schema was requested. See
[streaming events](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events).
For include_usage=true the adapter sends null usage in stream chunks but
does not send a fabricated final usage-total chunk. Stream obfuscation is
not implemented. This is intentionally a compatible subset, not the
complete OpenAI API contract.

Known engine-control fields such as max_completion_tokens, reasoning_effort,
temperature and stream_options.include_usage are accepted but not implemented.
They are listed in X-Kestrel-Ignored-Parameters; token usage is never fabricated.
Unsupported image/audio input, non-function tools and multiple choices remain
rejected. Streaming is buffered SSE: keepalive comments while collecting,
then validated content/tool call chunks and a terminal finish reason. An SSE
error can occur after HTTP 200; no success [DONE] is emitted on error.

A malformed completed response can trigger one format-only correction in
the same verified owned chat, under account, identity and composer guards.
No correction after incomplete/uncertain submission, no retry loop, and no
automatic tool execution. Actual model compliance is not guaranteed.

## API diagnostics

Read the container log on the host:

```sh
docker logs -f --tail 50 <container> 2>&1 | grep --line-buffered -E 'API request|API event|API result|API rejected|API access'
```

Filter by the X-Request-ID returned by Chat Completions:

```sh
docker logs --since 30m <container> 2>&1 | grep -F '<request-id>'
```

API request records bounded field names/types, aggregate role counts, aggregate message field counts, tool
counts and allowed boolean flags. API event records receipt, validation,
model attempts and JSON validation. API result records every admitted
completion's final status, actual HTTP status, elapsed time, submission state,
ignored fields, attempt durations/outcomes, finish reason, tool call count
and fixed error labels. Authentication and queue rejections receive separate
request IDs without reading the request body. Recent authenticated metrics are
bounded to 32 entries. Legacy latency metrics retain first-attempt timestamps;
per-attempt bridge timings are separate. No prompt, response body, API key,
tool arguments or raw metadata values are recorded by these structured events.
Untrusted field names are bounded and filtered for common secret patterns;
avoid putting secrets in field names. Other existing browser logs are not
a comprehensive privacy audit.

## Private diagnostic capture

Capture is off unless an operator explicitly arms it. For one authenticated,
parsed chat request within five minutes, as the container service user:

```sh
docker exec <container> sh -c 'umask 077; mkdir -p /data/.api-capture; chmod 700 /data/.api-capture; touch /data/.api-capture/capture-next; chmod 600 /data/.api-capture/capture-next'
```

Files are private (0700 directory, 0600 files), capped at five files and
10 MiB each. Capture saves parsed JSON, not the original wire bytes or auth
headers. An authenticated request from any client may consume the marker;
arm only in a controlled single-client window. Captured payloads can contain
sensitive conversation/tool data; delete them explicitly when no longer
needed. Never commit or publish captures, browser profile data or credentials.
The five-minute limit applies to arming, not retention.

## Reply format and draft recovery

The JSON output contract appears before the caller history and again as a
short trailing reminder. These are instructions inside the submitted text,
not an actual provider-enforced response schema. For buffered JSON requests,
prefer the correlated terminal text snapshot over intermediate DOM fragments.
The JSON decoder accepts a single complete JSON code fence as well as a raw
object, normalizes known standalone JSON labels, and removes only recognized
exterior Unicode formatting controls. It does not change JSON string values. It still rejects arbitrary prose, concatenated objects, and invalid
function calls. Reply shape diagnostics report bounded shape categories, prefix/suffix lengths
and formatting flags, not response text. The final SSE payload is written
after owned-worker cleanup and lease release; aiohttp finalizes EOF. Metrics
separate model attempts from bridge_delivery_state and bridge_sse_done_written.
A local write is not proof of client receipt. Plain text that fails the strict
protocol after the single correction remains an error; no implicit downgrade
or tool-call inference is enabled. A
duplicate rejection retains the original error code, request ID and remaining
cooldown; this does not authorize an automatic replay.

On a dedicated API browser profile, explicitly enable
W2A_AUTO_ARCHIVE_DRAFT=1 to allow archive-first draft recovery. Extended
recovery requires a verified owned target and the same document, fresh idle
home view, signed-in editable composer and no attachments or active turns.
Rendered text, raw text and HTML are each bounded to two million characters;
serialized archives are capped at 16 MiB. Only supported textual markup and
inline decorative SVG elements are eligible. Actual files, embedded media
and unknown structures fail closed.

Private archives are stored in /data/.draft-recovery with a 0700 directory and
0600 files. The extended archive uses content-addressed, atomic publication;
identical archives are verified before reuse. The archived HTML is data only,
not safe-to-render HTML. Archive failures, changed text or selection failure
prevent deletion. After archive verification, the native editor edit must
produce a strictly verified blank composer before the tab is leased. No
message is submitted by this operation. The adopted login tab is not directly
edited, although browser-persisted draft state can be shared across tabs.
Archives remain until the operator explicitly removes them.

Check warm_draft_recoveries and last_prepare_probe in authenticated metrics,
and look for Archived extended draft or Warm preparation flags in container
logs. Live maintenance recovered a formatted 22,794-character draft with
no model submission and restored four warm spares. This does not establish
a live end-to-end OpenCode or model-output success rate.

## Verification

Run the offline regression, lab and Chromium fixture commands from
[Update 15.1 notes](update15.md), substituting the new image tag. With the
bridge marker disabled in the fixture runtime, the tests exercise both
legacy and explicitly enabled JSON modes. Expected: 223 REST passes,
one skip, 32 lab passes, the 17 existing Chromium checks and the extended-draft fixture. Fixtures include 136 messages,
function calls, invalid output, one same-chat repair, uncertain-send refusal,
SSE failure, request correlation, capture limits, response-object replay, text content parts and explicit refusals. No live model calls
were performed during this maintenance release. Production suitability
requires an authorized live integration and sustained-load validation.

The server's public HTTP proxy is deployment-local and is not included in
the source release. Use TLS or a private tunnel for credentials.
