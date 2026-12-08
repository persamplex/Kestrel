"""Bounded async dispatcher. No automatic replay. Python 3.11+."""
import asyncio
import collections
import contextvars
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from pathlib import Path

log = logging.getLogger("owned_async")
clock = time.monotonic

class Busy(Exception): pass
class StageTimeout(Exception): pass
class QueueTimeout(TimeoutError): pass

def resources():
    def read(name):
        try: return Path("/sys/fs/cgroup", name).read_text().strip()
        except OSError: return ""
    def number(name):
        v = read(name)
        return int(v) if v.isdigit() else None
    cpu = dict(line.split() for line in read("cpu.stat").splitlines() if len(line.split()) == 2)
    return {"ram_bytes": number("memory.current"), "ram_limit_bytes": number("memory.max"),
            "cpu_usage_usec": int(cpu["usage_usec"]) if "usage_usec" in cpu else None}

@dataclasses.dataclass
class Job:
    session: str
    run: object
    future: asyncio.Future
    request_id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    created: float = dataclasses.field(default_factory=clock)
    phase: str = "queue"
    status: str = "not_submitted"
    started: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    task: object = None
    metrics: dict = dataclasses.field(default_factory=dict)
    timeouts: dict = dataclasses.field(default_factory=dict)
    context: contextvars.Context = dataclasses.field(default_factory=contextvars.copy_context)

    async def stage(self, name, timeout, fn):
        self.phase = name
        t = clock()
        try:
            async with asyncio.timeout(self.timeouts.get(name,timeout)):
                return await fn()
        except TimeoutError:
            raise StageTimeout(name) from None
        finally:
            self.metrics[name + "_ms"] = round((clock()-t)*1000, 3)

    def first(self):
        self.metrics.setdefault("time_to_first_content_ms", round((clock()-self.created)*1000,3))

class Dispatcher:
    def __init__(self, workers=2, queue_limit=10, queue_timeout=30, *,
                 min_workers=None, pressure=None, high=.8, low=.65):
        if workers < 1 or queue_limit < 1 or queue_timeout <= 0:
            raise ValueError("invalid limits")
        if min_workers is not None and not 1 <= min_workers <= workers:
            raise ValueError("invalid minimum workers")
        if not 0 < low < high < 1:
            raise ValueError("invalid pressure thresholds")
        self.workers, self.queue_limit, self.queue_timeout = workers, queue_limit, queue_timeout
        self.min_workers = workers if min_workers is None else min_workers
        self.pressure_probe, self.high, self.low = pressure, high, low
        self.pressure = False
        self.peak_active_workers = 0
        self.pending = collections.deque()
        self.active = set()
        self.condition = asyncio.Condition()
        self.tasks = []
        self.closed = False
        self.salt = secrets.token_bytes(32)

    async def __aenter__(self):
        self.tasks = [asyncio.create_task(self._worker(i)) for i in range(self.workers)]
        return self

    def _record(self, job, worker=None, failure=None):
        data = {"request_id":job.request_id, "worker_id":worker,
                "session_id":hmac.new(self.salt,job.session.encode(),hashlib.sha256).hexdigest()[:16],
                "queue_wait_ms":None,"lock_acquisition_ms":None,"navigation_ms":None,
                "cdp_latency_ms":None,"time_to_first_content_ms":None,
                "pool_acquisition_ms":None,"validation_ms":None,"submission_ms":None,
                "streaming_ttft_ms":None,"active_tabs":None,"warm_spares":None,
                "warm_preparing":None,"memory_pressure":None,
                "total_response_ms":round((clock()-job.created)*1000,3),
                "failure_phase":job.phase if failure else None,
                "exception_type":type(failure).__name__ if failure else None,
                "submission_status":job.status,**self.status(),
                "recovery_events":[], **resources(), **job.metrics}
        log.info(json.dumps(data, separators=(",",":")))

    async def submit(self, session, run):
        if not isinstance(session,str) or not session or len(session)>256: raise ValueError("session")
        from .kestrel import active_trace
        trace = active_trace.get()
        job = Job(session,run,asyncio.get_running_loop().create_future(),request_id=trace["id"] if trace else uuid.uuid4().hex)
        async with self.condition:
            if self.closed or len(self.pending)>=self.queue_limit:
                exc=Busy("queue full or closed")
                self._record(job,failure=exc)
                raise exc
            self.pending.append(job)
            self.condition.notify_all()
        try:
            try:
                async with asyncio.timeout(self.queue_timeout):
                    await job.started.wait()
            except TimeoutError as exc:
                raise QueueTimeout("queue deadline exceeded") from exc
            return await asyncio.shield(job.future)
        except (QueueTimeout, asyncio.CancelledError) as exc:
            task = None
            async with self.condition:
                if job in self.pending:
                    self.pending.remove(job)
                    self._record(job,failure=exc)
                elif job.task and not job.task.done():
                    task = job.task
                    task.cancel()
                if job.future.done() and not job.future.cancelled():
                    job.future.exception()
                else:
                    job.future.cancel()
                self.condition.notify_all()
            # Let the operation's recovery and lock cleanup finish before
            # returning control to the cancelled request owner.
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            raise

    def target_workers(self):
        if self.pressure_probe is not None:
            try:
                ratio = self.pressure_probe()
            except Exception:
                ratio = 1.0
            if ratio >= self.high: self.pressure = True
            elif ratio <= self.low: self.pressure = False
        if self.pressure:
            return self.min_workers
        demand = len(self.active) + len({j.session for j in self.pending if j.session not in self.active})
        return min(self.workers, max(self.min_workers, demand))

    def status(self):
        return dict(max_workers=self.workers,min_workers=self.min_workers,
                    target_workers=self.target_workers(),active_workers=len(self.active),
                    peak_active_workers=self.peak_active_workers,queue_depth=len(self.pending),
                    queue_limit=self.queue_limit,worker_pressure=self.pressure,
                    blocked_session_jobs=sum(j.session in self.active for j in self.pending),
                    eligible_session_count=len({j.session for j in self.pending if j.session not in self.active}))

    def _eligible(self):
        return next((j for j in self.pending if j.session not in self.active),None)

    async def _worker(self, worker):
        while True:
            async with self.condition:
                while True:
                    if self.closed:
                        return
                    job = self._eligible() if len(self.active) < self.workers else None
                    if job is None:
                        # Only admission or release can make a job eligible.
                        await self.condition.wait()
                        continue
                    if len(self.active) < self.target_workers():
                        break
                    # Pressure may recover without a queue or lease event.
                    try:
                        async with asyncio.timeout(.25):
                            await self.condition.wait()
                    except TimeoutError:
                        pass
                self.pending.remove(job)
                self.active.add(job.session)
                self.peak_active_workers=max(self.peak_active_workers,len(self.active))
                job.metrics["queue_wait_ms"] = round((clock()-job.created)*1000,3)
                job.metrics["lock_acquisition_ms"] = 0.0 # reservation is atomic; contention is included in queue wait
                job.task = asyncio.create_task(job.run(job), context=job.context)
                job.started.set()
            failure = None
            try:
                result = await job.task
                if not job.future.done(): job.future.set_result((result,job.metrics))
            except asyncio.CancelledError as exc:
                failure = exc
                if not job.future.done(): job.future.cancel()
            except Exception as exc:
                failure = exc
                if not job.future.done(): job.future.set_exception(exc)
            finally:
                if job.status == "submitting": job.status = "unknown"
                try:
                    self._record(job,worker,failure)
                finally:
                    async with self.condition:
                        self.active.remove(job.session)
                        self.condition.notify_all()

    async def __aexit__(self,*args):
        async with self.condition:
            self.closed = True
            for j in self.pending: j.future.cancel(); j.started.set()
            self.pending.clear()
            self.condition.notify_all()
        # Graceful shutdown: active operations retain their phase-specific deadlines.
        await asyncio.gather(*self.tasks)
