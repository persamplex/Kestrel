"""Experimental browser tab lifecycle, independent of site/backend logic."""
import asyncio
import logging
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)


class LazyTabPool:
    """One warm slot, at most three active leases, idle eviction for extra tabs."""
    def __init__(self, browser, capacity=3, idle_seconds=60):
        if capacity < 1 or idle_seconds <= 0:
            raise ValueError("invalid pool configuration")
        self.browser = browser
        self.capacity = capacity
        self.idle_seconds = idle_seconds
        self.condition = asyncio.Condition()
        self.admission = asyncio.Lock()
        self.leased = set()
        self.timers = {}
        self.closing = False

    async def acquire(self, timeout=30):
        async with asyncio.timeout(timeout):
            async with self.admission:
                async with self.condition:
                    await self.condition.wait_for(
                        lambda: self.closing or len(self.leased) < self.capacity)
                    if self.closing:
                        raise RuntimeError("pool is closing")
                    free = set(range(self.capacity)) - self.leased
                    slot = min(free, key=lambda x: (x not in self.browser.tabs, x))
                    self.leased.add(slot)
                    timer = self.timers.pop(slot, None)
                    if timer:
                        timer.cancel()
        return slot

    async def _evict(self, slot):
        try:
            await asyncio.sleep(self.idle_seconds)
            async with self.condition:
                if slot not in self.leased and not self.closing:
                    await self.browser.drop(slot)
                    logger.info("Closed idle browser tab slot=%s", slot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Idle tab cleanup failed for slot=%s", slot)
        finally:
            if self.timers.get(slot) is asyncio.current_task():
                self.timers.pop(slot, None)

    async def release(self, slot):
        async with self.condition:
            self.leased.remove(slot)
            if slot != 0 and slot in self.browser.tabs and not self.closing:
                self.timers[slot] = asyncio.create_task(self._evict(slot))
            self.condition.notify_all()

    @asynccontextmanager
    async def lease(self, timeout=30):
        slot = await self.acquire(timeout)
        try:
            if slot not in self.browser.tabs:
                await self.browser.create(slot)
            yield slot, self.browser.tabs[slot][1]
        except BaseException:
            await self.browser.drop(slot)
            raise
        finally:
            await self.release(slot)

    async def close(self):
        async with self.condition:
            self.closing = True
            self.condition.notify_all()
            if self.leased:
                raise RuntimeError("cannot close pool with active leases")
            tasks = list(self.timers.values())
            self.timers.clear()
            for task in tasks:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for slot in list(self.browser.tabs):
            await self.browser.drop(slot)
