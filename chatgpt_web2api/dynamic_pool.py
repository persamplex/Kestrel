"""Adaptive pool with isolated leases and fail-closed cleanup."""
import asyncio
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager

logger=logging.getLogger(__name__)

class DynamicPool:
    def __init__(self,browser,*,capacity=12,idle_seconds=300,memory_ratio=lambda:0,
                 high=.80,low=.65,clock=time.monotonic,poll=.1,warm_spares=1,prepare_delay=0,evict_idle_on_demand=False,create_timeout=12,drop_timeout=5,fail_on_prepare=False,evict_idle_under_pressure=False):
        if capacity<2 or idle_seconds<=0 or not 0<low<high<1 or not 1<=warm_spares<=capacity or prepare_delay<0 or create_timeout<=0 or drop_timeout<=0: raise ValueError("limits")
        self.browser=browser; self.capacity=capacity; self.idle_seconds=idle_seconds
        self.memory_ratio=memory_ratio; self.high=high; self.low=low; self.clock=clock; self.poll=poll
        self.cv=asyncio.Condition(); self.owners={}; self.last_used={}; self.leased=set()
        self.spares=[]; self.warm_spares=warm_spares; self.prepare_delay=prepare_delay
        self.last_activity=time.monotonic()-prepare_delay; self.waiters={}; self.next_slot=0; self.worker=None; self.closed=False
        self.evict_idle_on_demand=evict_idle_on_demand; self.create_timeout=create_timeout; self.drop_timeout=drop_timeout; self.fail_on_prepare=fail_on_prepare
        self.evict_idle_under_pressure=evict_idle_under_pressure
        self.pressure=False; self.evictions=0; self.created=0; self.hits=0; self.warm_hits=0
        self.peak_tabs=0; self.peak_leased=0; self.prepare_failures=0; self.cleanup_failures=0
        self.creating=False; self.retiring=set()
        self.lifecycle_counts=Counter()
        self.lifecycle_timings={}
        self.last_prepare_failure=None
    def _record_timing(self, name, started):
        elapsed=max(0.0,(time.monotonic()-started)*1000)
        row=self.lifecycle_timings.setdefault(name,{"n":0,"total_ms":0.0,"max_ms":0.0,"last_ms":0.0})
        row["n"]+=1
        row["total_ms"]+=elapsed
        row["max_ms"]=max(row["max_ms"],elapsed)
        row["last_ms"]=elapsed
    def diagnostics(self):
        return {"last_prepare_failure":self.last_prepare_failure,"counts":dict(self.lifecycle_counts),"timings":{
            name:{k:round(v,3) if isinstance(v,float) else v for k,v in row.items()}
            for name,row in self.lifecycle_timings.items()}}
    @property
    def spare(self):
        return self.spares[0] if self.spares else None
    def _oldest_new_waiter(self):
        # dict insertion order is the acquisition arrival order.
        return next((session for session in self.waiters
                     if session not in self.owners.values()), None)
    def _prepare_allowed(self):
        demand=sum(s not in self.owners.values() for s in self.waiters)
        return (not self.prepare_delay or demand>len(self.spares) or
                (not self.leased and time.monotonic()-self.last_activity>=self.prepare_delay))
    def _pressure(self):
        ratio=self.memory_ratio()
        if ratio>=self.high: self.pressure=True
        elif ratio<=self.low: self.pressure=False
    async def start(self):
        async with self.cv:
            if self.closed: raise RuntimeError("closed")
            if self.worker is None: self.worker=asyncio.create_task(self._maintain())
            self.cv.notify_all()
    async def wait_ready(self,timeout=15):
        await self.start()
        async with asyncio.timeout(timeout):
            async with self.cv:
                await self.cv.wait_for(lambda:self.closed or (len(self.spares)>=min(self.warm_spares,self.capacity-len(self.owners)) and bool(self.spares) and not self.pressure))
                if self.closed: raise RuntimeError("closed")
    async def _maintain(self):
        while True:
            action=None
            async with self.cv:
                if self.closed: return
                self._pressure()
                now=self.clock()
                expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                              if s not in self.leased and s not in self.retiring and now-self.last_used[s]>=self.idle_seconds),None)
                reason="idle_ttl"
                if expired is None and self.evict_idle_on_demand and self._oldest_new_waiter() is not None and not self.spares and not self.creating and len(self.owners)>=self.capacity:
                    expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                                  if s not in self.leased and s not in self.retiring
                                  and self.owners[s] not in self.waiters),None)
                    if expired is not None: reason="demand"
                # For long-lived REST conversation affinity, reclaim an idle
                # owner under pressure after spare tabs have been exhausted.
                # Never retire an active lease or a conversation with a waiter.
                if (expired is None and self.evict_idle_under_pressure and self.pressure
                        and not self.spares):
                    expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                                  if s not in self.leased and s not in self.retiring
                                  and self.owners[s] not in self.waiters),None)
                    if expired is not None: reason="pressure_owner"
                if expired is not None:
                    self.lifecycle_counts["retire_"+reason]+=1
                    self.retiring.add(expired)
                    action=("drop",expired)
                elif self.pressure and self.spare is not None:
                    self.lifecycle_counts["retire_pressure_spare"]+=1
                    action=("drop",self.spares.pop())
                elif not self.pressure and len(self.spares)<self.warm_spares and len(self.owners)+len(self.spares)<self.capacity and self._prepare_allowed():
                    slot=self.next_slot; self.next_slot+=1; self.creating=True
                    action=("create",slot)
                else:
                    try:
                        async with asyncio.timeout(self.poll): await self.cv.wait()
                    except TimeoutError: pass
                    continue
            kind,slot=action
            if kind=="create":
                created=False
                lifecycle_started=time.monotonic()
                self.lifecycle_counts["prepare_started"]+=1
                try:
                    async with asyncio.timeout(self.create_timeout):
                        started=time.monotonic()
                        try:
                            await self.browser.create(slot)
                        finally:
                            self._record_timing("create",started)
                        created=True
                        started=time.monotonic()
                        try:
                            await self.browser.prepare(slot)
                        finally:
                            self._record_timing("prepare",started)
                except Exception as exc:
                    self.prepare_failures+=1
                    self.lifecycle_counts["prepare_failed"]+=1
                    self.last_prepare_failure={"stage":"prepare" if created else "create",
                                               "type":type(exc).__name__}
                    logger.warning("Pool preparation failed: stage=%s type=%s",
                                   self.last_prepare_failure["stage"],self.last_prepare_failure["type"])
                    if not created:
                        # A create timeout may have allocated an unknown context. Stop admission.
                        async with self.cv:
                            self.closed=True
                            self.cv.notify_all()
                    else:
                        await self._drop(slot)
                        if self.fail_on_prepare:
                            async with self.cv:
                                self.closed=True
                                self.cv.notify_all()
                    await asyncio.sleep(.2)
                else:
                    async with self.cv:
                        self._pressure()
                        self.created+=1; self.spares.append(slot)
                        self.lifecycle_counts["prepare_succeeded"]+=1
                        self.peak_tabs=max(self.peak_tabs,len(self.browser.tabs))
                finally:
                    async with self.cv:
                        self._record_timing("create_prepare_cycle",lifecycle_started)
                        self.creating=False; self.cv.notify_all()
            else:
                await self._drop(slot)
                async with self.cv:
                    if slot in self.retiring:
                        self.retiring.discard(slot); self.owners.pop(slot,None); self.last_used.pop(slot,None)
                    self.cv.notify_all()
    async def _drop(self,slot):
        started=time.monotonic()
        try:
            async with asyncio.timeout(self.drop_timeout): await self.browser.drop(slot)
            self.evictions+=1
        except Exception:
            # Unknown browser state: stop accepting new contexts rather than leak indefinitely.
            self.cleanup_failures+=1
            async with self.cv:
                self.closed=True; self.cv.notify_all()
        finally:
            self._record_timing("drop",started)
    async def acquire(self,session,timeout):
        started=time.monotonic()
        if session is None: raise ValueError("trusted session required")
        await self.start()
        async with asyncio.timeout(timeout):
            async with self.cv:
                self.waiters[session]=self.waiters.get(session,0)+1
                self.cv.notify_all()
                try:
                    waited=False
                    while True:
                        if self.closed: raise RuntimeError("closed")
                        self._pressure()
                        match=next((s for s,o in self.owners.items() if o==session),None)
                        if match is not None:
                            if match not in self.leased and match not in self.retiring:
                                if self.clock()-self.last_used[match]<self.idle_seconds:
                                    self.leased.add(match); self.peak_leased=max(self.peak_leased,len(self.leased)); self.hits+=1; self.last_activity=time.monotonic(); self._record_timing("acquire_affinity",started); return match
                                self.cv.notify_all()
                        elif (not self.pressure and self.spare is not None
                              and self._oldest_new_waiter()==session):
                            slot=self.spares.pop(0)
                            self.owners[slot]=session; self.leased.add(slot); self.peak_leased=max(self.peak_leased,len(self.leased)); self.warm_hits+=1
                            self.last_activity=time.monotonic(); self._record_timing("acquire_spare",started); self.cv.notify_all(); return slot
                        if not waited:
                            self.lifecycle_counts["acquire_waited"]+=1
                            waited=True
                        await self.cv.wait()
                finally:
                    if waited:
                        self._record_timing("acquire_waited",started)
                    self.waiters[session]-=1
                    if not self.waiters[session]: del self.waiters[session]
                    self.cv.notify_all()
    async def rebind(self, slot, old_session, new_session):
        """Atomically bind a leased slot to a verified new identity.
        No second owner of the same identity, including an in-flight owner.
        """
        if not new_session:
            raise ValueError("trusted session required")
        async with self.cv:
            if (self.closed or slot not in self.leased or slot in self.retiring
                    or self.owners.get(slot)!=old_session):
                return False
            if any(s!=slot and owner==new_session for s,owner in self.owners.items()):
                return False
            self.owners[slot]=new_session
            self.cv.notify_all()
            return True

    @asynccontextmanager
    async def lease(self,*,session,timeout=30):
        slot=await self.acquire(session,timeout)
        failed=True
        try:
            yield slot,self.browser.tabs[slot][1]
            failed=False
        finally:
            async with self.cv:
                if not failed:
                    self.leased.remove(slot); self.last_used[slot]=self.clock(); self.last_activity=time.monotonic(); self.cv.notify_all()
            if failed:
                # Keep owner reserved while destroying ambiguous state.
                await self._drop(slot)
                async with self.cv:
                    self.leased.discard(slot); self.owners.pop(slot,None)
                    self.last_used.pop(slot,None); self.cv.notify_all()
    async def close(self):
        async with self.cv:
            if self.leased: raise RuntimeError("active leases")
            self.closed=True; self.cv.notify_all()
        if self.worker: await self.worker
        for slot in list(self.browser.tabs): await self._drop(slot)
