"""Session-keyed leases for controlled browser workloads; no site-specific logic."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

class LazyTabPool:
    def __init__(self, browser, capacity=3, idle_seconds=300, memory_ratio=None,
                 pressure_high=.80, pressure_low=.65):
        if capacity < 1 or idle_seconds <= 0 or not 0 < pressure_low < pressure_high < 1:
            raise ValueError("invalid pool configuration")
        self.browser, self.capacity, self.idle_seconds = browser, capacity, idle_seconds
        self.memory_ratio = memory_ratio or (lambda: 0)
        self.high, self.low = pressure_high, pressure_low
        self.condition = asyncio.Condition()
        self.leased = set()
        self.owners = {}
        self.last_used = {}
        self.closing = False
        self.limit = capacity
        self.worker = None
        self.evictions = 0
        self.eviction_ms = 0.0

    async def _drop(self, slot):
        if slot in self.leased:
            raise RuntimeError("active slot cannot be evicted")
        started = time.monotonic()
        await self.browser.drop(slot)
        self.owners.pop(slot, None)
        self.last_used.pop(slot, None)
        self.evictions += 1
        self.eviction_ms += (time.monotonic()-started)*1000

    async def _maintain(self):
        ratio = self.memory_ratio()
        if ratio >= self.high:
            self.limit = max(1, min(self.limit-1, len(self.owners)-1))
        elif ratio <= self.low:
            self.limit = min(self.capacity, self.limit+1)
        now = time.monotonic()
        idle = sorted((s for s in self.owners if s not in self.leased),
                      key=lambda s: self.last_used.get(s, 0))
        for slot in idle:
            if len(self.owners) > self.limit or now-self.last_used.get(slot, now) >= self.idle_seconds:
                await self._drop(slot)

    async def _sweep(self):
        while True:
            await asyncio.sleep(min(2, self.idle_seconds))
            async with self.condition:
                if self.closing:
                    return
                try:
                    await self._maintain()
                except Exception:
                    logger.exception("idle cleanup failed")
                self.condition.notify_all()

    async def acquire(self, timeout=30, session=None):
        # Session IDs must originate from a trusted caller-scoped identity.
        # Anonymous calls receive unique owners and never inherit prior page state.
        owner = session if session is not None else object()
        async with asyncio.timeout(timeout):
            async with self.condition:
                if self.worker is None:
                    self.worker = asyncio.create_task(self._sweep())
                while True:
                    if self.closing:
                        raise RuntimeError("pool is closing")
                    await self._maintain()
                    matches = [s for s,o in self.owners.items() if o == owner]
                    if matches:
                        slot = matches[0]
                        if slot not in self.leased and len(self.leased) < self.limit:
                            self.leased.add(slot)
                            return slot
                    elif len(self.leased) < self.limit:
                        if len(self.owners) >= self.limit:
                            idle = [s for s in self.owners if s not in self.leased]
                            if idle:
                                await self._drop(min(idle,key=lambda s:self.last_used.get(s,0)))
                        if len(self.owners) < self.limit:
                            slot = min(set(range(self.capacity))-set(self.owners))
                            self.owners[slot] = owner
                            self.leased.add(slot)
                            return slot
                    await self.condition.wait()

    async def release(self, slot):
        async with self.condition:
            self.leased.remove(slot)
            self.last_used[slot] = time.monotonic()
            self.condition.notify_all()

    @asynccontextmanager
    async def lease(self, timeout=30, session=None):
        slot = await self.acquire(timeout, session)
        failed = True
        try:
            if slot not in self.browser.tabs:
                await self.browser.create(slot)
            yield slot, self.browser.tabs[slot][1]
            failed = False
        finally:
            async with self.condition:
                self.leased.remove(slot)
                self.last_used[slot] = time.monotonic()
                try:
                    if failed:
                        await self._drop(slot)
                finally:
                    self.condition.notify_all()

    async def close(self):
        async with self.condition:
            self.closing = True
            self.condition.notify_all()
            if self.leased:
                raise RuntimeError("cannot close pool with active leases")
            task, self.worker = self.worker, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.condition:
            for slot in list(self.owners):
                await self._drop(slot)
