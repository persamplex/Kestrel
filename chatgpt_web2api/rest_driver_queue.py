"""Opt-in FIFO admission for the existing REST driver; one browser worker."""
import math
import time

from aiohttp import web

from .async_dispatch import Busy, Dispatcher, QueueTimeout
from .kestrel import active_trace, mark


class RestDriverQueue:
    def __init__(self, runtime):
        self.engine = Dispatcher(
            workers=1, queue_limit=runtime.limit,
            queue_timeout=runtime.queue_seconds,
        )
        self.cooldown_until = 0.0
        runtime.dispatcher_status = self.status
        runtime.execution_mode = "async-dispatch-serialized"

    async def lifecycle(self, app):
        async with self.engine:
            yield

    def status(self):
        return {**self.engine.status(),
                "rate_limit_cooldown_seconds": self.remaining_cooldown()}

    def remaining_cooldown(self):
        return max(0, math.ceil(self.cooldown_until - time.monotonic()))

    @staticmethod
    def error(status, code, message, retry_after=None):
        headers = {"x-should-retry": "false"}
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        return web.json_response(
            {"error": {"code": code, "type": "rate_limit_exceeded" if status == 429
                       else "server_error", "message": message}},
            status=status, headers=headers,
        )

    def cooldown_response(self):
        remaining = self.remaining_cooldown()
        if remaining:
            return self.error(429, "rate_limit_exceeded",
                              "Upstream rate-limit cooldown; message not submitted",
                              remaining)

    async def handle(self, request, handler):
        if (response := self.cooldown_response()) is not None:
            return response
        mark("queue_enter")

        async def run(job):
            if (response := self.cooldown_response()) is not None:
                return response
            try:
                response = await handler(request)
                if response.status == 429 or response.get("rate_limit_retry_after") is not None:
                    retry_after = response.get("rate_limit_retry_after", response.headers.get("Retry-After", "60"))
                    try:
                        seconds = max(1, int(retry_after))
                    except (ValueError, TypeError):
                        seconds = 60
                    self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)
                return response
            finally:
                trace = active_trace.get()
                if trace:
                    marks = trace["marks"]
                    if "submitted" in marks:
                        job.status = "submitted"
                    elif "send_start" in marks:
                        job.status = "unknown"

        try:
            response, _ = await self.engine.submit("single-driver", run)
            return response
        except Busy:
            return self.error(503, "queue_full",
                              "Local queue capacity reached; message not submitted")
        except QueueTimeout:
            mark("queue_expired")
            return self.error(503, "queue_timeout",
                              "Local request queue deadline exceeded; message not submitted")
