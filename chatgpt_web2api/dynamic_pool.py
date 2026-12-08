"""Adaptive pool with isolated leases and fail-closed cleanup."""
import asyncio
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager

logger=logging.getLogger(__name__)

class CleanCreateFailure(Exception):
    """Readiness failed after verified removal of an owned target."""


class TransientPrepareFailure(Exception):
    """A known owned tab failed a readiness check before any send."""


class RecycleDeferred(Exception):
    """The idle tab contains unsent state or is temporarily unavailable."""

class RecycleQuarantined(Exception):
    """Owned target remains live but cannot safely be allocated or destroyed."""

class DynamicPool:
    def __init__(self,browser,*,capacity=12,idle_seconds=300,memory_ratio=lambda:0,
                 high=.80,low=.65,clock=time.monotonic,poll=.1,warm_spares=1,prepare_delay=0,evict_idle_on_demand=False,create_timeout=12,drop_timeout=5,fail_on_prepare=False,evict_idle_under_pressure=False,replenish_idle=False,eager_replenish=False,probe_interval=30,burst_reserve=0,protected_sessions=lambda:(),pinned_sessions=lambda:(),recycle_idle=False,recycle_parallel=2,recycle_timeout=25,affinity_grace=1.0,critical=.90,maintenance_allowed=lambda:True,adaptive=False,cpu_ratio=lambda:0.0,profile_resources=None,submission_busy=lambda:False,maintenance_stagger=.5,prepare_parallel=1,prefer_live=False):
        if capacity<2 or idle_seconds<=0 or not 0<low<high<1 or not 1<=warm_spares<=capacity or prepare_delay<0 or create_timeout<=0 or drop_timeout<=0: raise ValueError("limits")
        self.browser=browser; self.capacity=capacity; self.idle_seconds=idle_seconds
        self.memory_ratio=memory_ratio; self.high=high; self.low=low; self.clock=clock; self.poll=poll
        self.cv=asyncio.Condition(); self.owners={}; self.last_used={}; self.leased=set()
        self.spares=[]; self.warm_spares=warm_spares; self.prepare_delay=prepare_delay
        self.last_activity=time.monotonic()-prepare_delay; self.waiters={}; self.next_slot=0; self.worker=None; self.closed=False
        self.evict_idle_on_demand=evict_idle_on_demand; self.create_timeout=create_timeout; self.drop_timeout=drop_timeout; self.fail_on_prepare=fail_on_prepare
        self.evict_idle_under_pressure=evict_idle_under_pressure
        self.replenish_idle=replenish_idle
        self.eager_replenish=eager_replenish
        self.burst_reserve=max(0,min(capacity-warm_spares,burst_reserve))
        self.protected_sessions=protected_sessions
        self.pinned_sessions=pinned_sessions
        self.recycle_idle=recycle_idle
        self.recycle_parallel=max(1,recycle_parallel)
        self.recycle_timeout=recycle_timeout
        self.affinity_grace=affinity_grace
        self.critical=critical
        self.maintenance_allowed=maintenance_allowed
        self.adaptive=adaptive
        self.cpu_ratio=cpu_ratio
        self.profile_resources=profile_resources
        self.submission_busy=submission_busy
        self.prefer_live=prefer_live
        self.maintenance_stagger=max(0,maintenance_stagger)
        self.maintenance_limit=self.recycle_parallel
        self.critical_since=None
        self.deficit_since=None
        self.last_acquire_timeout=None
        self.phase_profiles={}
        self.slot_profiles={}
        self.last_maintenance_start=0.0
        self.recycling={}
        self.quarantined={}
        self.last_recycle_failure=None
        self.quarantine_attempts={}
        self.quarantine_delay=3.0
        self.recycle_deferred_until={}
        self.current_ratio=0.0
        self.probe_interval=probe_interval
        self.spare_checked={}
        self.spare_born={}
        self.checking=None
        self.next_prepare_at=0.0
        self.consecutive_prepare_failures=0
        self.pressure=False; self.evictions=0; self.created=0; self.hits=0; self.warm_hits=0
        self.peak_tabs=0; self.peak_leased=0; self.prepare_failures=0; self.cleanup_failures=0
        self.preparing={}; self.prepare_parallel=max(1,min(capacity,int(prepare_parallel))); self.retiring=set()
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
        return {"last_prepare_failure":self.last_prepare_failure,"last_recycle_failure":self.last_recycle_failure,"counts":dict(self.lifecycle_counts),"timings":{
            name:{k:round(v,3) if isinstance(v,float) else v for k,v in row.items()}
            for name,row in self.lifecycle_timings.items()}}
    @property
    def creating(self):
        return bool(self.preparing)

    @property
    def spare(self):
        return self.spares[0] if self.spares else None
    def _oldest_new_waiter(self):
        # dict insertion order is the acquisition arrival order.
        return next((session for session in self.waiters
                     if session not in self.owners.values()), None)
    def desired_spares(self):
        # Fill otherwise-unused capacity before a burst, without evicting
        # conversation affinity merely to exceed the minimum reserve.
        return min(self.capacity-len(self.owners),self.warm_spares+self.burst_reserve)

    def _prepare_allowed(self):
        demand=sum(s not in self.owners.values() for s in self.waiters)
        if self.prefer_live and self.leased:
            # Renderer creation/hydration competes with the active response.
            # Do not start speculative work; admit real independent demand
            # even while another request streams. Never cancel preparation.
            if demand<=len(self.spares)+len(self.preparing)+len(self.recycling):
                return False
        return (self.eager_replenish or not self.prepare_delay or demand>len(self.spares) or
                (not self.leased and time.monotonic()-self.last_activity>=self.prepare_delay))
    def _pressure(self):
        ratio=self.memory_ratio()
        self.current_ratio=ratio
        now=time.monotonic()
        if ratio>=self.critical:
            if self.critical_since is None:self.critical_since=now
        else:self.critical_since=None
        if not self.spares and (self.waiters or not self.leased):
            if self.deficit_since is None:self.deficit_since=now
        else:self.deficit_since=None
        if ratio>=self.high: self.pressure=True
        elif ratio<=self.low: self.pressure=False
    def resource_snapshot(self):
        if self.profile_resources is None:
            return None
        try:
            return self.profile_resources()
        except Exception:
            return None

    def profile_phase(self,phase,slot,start,before):
        after=self.resource_snapshot()
        if before is None or after is None:
            return
        elapsed=max(.001,time.monotonic()-start)
        ram=after.get("ram_bytes")
        old=before.get("ram_bytes")
        cpu=after.get("cpu_usage_usec")
        old_cpu=before.get("cpu_usage_usec")
        row={"elapsed_ms":round(elapsed*1000,3),
             "container_ram_delta_bytes":ram-old if isinstance(ram,int) and isinstance(old,int) else None,
             "container_cpu_delta_usec":max(0,cpu-old_cpu) if isinstance(cpu,int) and isinstance(old_cpu,int) else None}
        if slot in self.browser.tabs:
            self.slot_profiles.setdefault(slot,{})[phase]=row
        self.phase_profiles[phase]=row

    def maintenance_budget(self):
        if not self.adaptive:
            return self.recycle_parallel
        cpu=self.cpu_ratio()
        # Prioritize waiting requests. One reset may still make progress while
        # active traffic is busy; never cancel or preempt a reset mid-navigation.
        urgent=bool(self.waiters) or len(self.spares)<self.warm_spares
        if not self.can_reuse():
            return 0
        if self.submission_busy():
            if not self.waiters and self.spares:
                return 0
            return 1
        if self.leased and not urgent and (cpu>=.65 or self.current_ratio>=.72):
            return 0
        if not self.spares and sum(self.waiters.values())>=2 and self.current_ratio<.76 and not self.pressure:
            return self.recycle_parallel
        if self.pressure or cpu>=.78 or self.current_ratio>=.76:
            return 1
        return self.recycle_parallel

    def capacity_degraded(self):
        now=time.monotonic()
        return bool(any(n>=4 for n in self.quarantine_attempts.values())
            or (self.deficit_since is not None and now-self.deficit_since>=20)
            or (self.last_acquire_timeout is not None and now-self.last_acquire_timeout<60))

    def can_reuse(self):
        return not self.pressure or (self.recycle_idle and self.current_ratio<self.critical)

    async def _recycle(self,slot,session,*,recover=False):
        started=time.monotonic()
        result="failed"
        before=self.resource_snapshot()
        try:
            async with asyncio.timeout(self.recycle_timeout):
                if recover:
                    await self.browser.recover_quarantined(slot)
                else:
                    await self.browser.recycle(slot,session)
            result="ok"
        except RecycleDeferred:
            result="quarantined" if recover else "deferred"
        except (RecycleQuarantined,TimeoutError) as exc:
            result="quarantined"
            self.last_recycle_failure={"stage":"recovery" if recover else "recycle","type":type(exc).__name__}
            logger.warning("Owned tab quarantined: %s",type(exc).__name__)
        except Exception as exc:
            self.last_recycle_failure={"stage":"recovery" if recover else "recycle","type":type(exc).__name__}
            logger.warning("Owned tab recycle failed: %s",type(exc).__name__)
            await self._drop(slot)
        finally:
            async with self.cv:
                self.lifecycle_counts["recycle_"+result]+=1
                self._record_timing("recycle",started)
                self.profile_phase("recycle",slot,started,before)
                if result=="ok":
                    self.quarantined.pop(slot,None)
                    self.quarantine_attempts.pop(slot,None)
                    self.owners.pop(slot,None); self.last_used.pop(slot,None)
                    self.recycle_deferred_until.pop(slot,None)
                    if not self.closed:
                        self.spares.append(slot)
                        self.spare_checked[slot]=time.monotonic()
                elif result=="quarantined":
                    self.quarantine_attempts[slot]=self.quarantine_attempts.get(slot,0)+1
                    self.quarantined[slot]=time.monotonic()+self.quarantine_delay*self.quarantine_attempts[slot]
                elif result=="deferred":
                    self.recycle_deferred_until[slot]=time.monotonic()+15
                else:
                    self.quarantined.pop(slot,None)
                    self.quarantine_attempts.pop(slot,None)
                    self.owners.pop(slot,None); self.last_used.pop(slot,None)
                    self.recycle_deferred_until.pop(slot,None)
                self.retiring.discard(slot)
                self.recycling.pop(slot,None)
                self.cv.notify_all()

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
                if not self.maintenance_allowed():
                    try:
                        async with asyncio.timeout(self.poll): await self.cv.wait()
                    except TimeoutError: pass
                    continue
                now=self.clock()
                pinned=set(self.pinned_sessions())
                protected=set(self.waiters)|set(self.protected_sessions())|pinned
                # Prefer resetting an existing owned page over creating a renderer.
                # Reserve the slot before starting its independent maintenance task.
                new_limit=self.maintenance_budget()
                if new_limit!=self.maintenance_limit:
                    self.lifecycle_counts["maintenance_limit_changed"]+=1
                self.maintenance_limit=new_limit
                # Stagger maintenance starts to avoid synchronized renderer
                # startup spikes. Under demand, prefer an existing reset.
                if (self.recycle_idle and self.can_reuse() and len(self.recycling)<self.maintenance_limit
                    and (not self.adaptive or not self.recycling or time.monotonic()-self.last_maintenance_start>=self.maintenance_stagger)):
                    # A quarantined target has no usable conversation affinity.
                    # Only bounded, non-submitting readiness recovery can return it.
                    retry=next((s for s,at in self.quarantined.items()
                        if s not in self.retiring and time.monotonic()>=at
                        and self.quarantine_attempts.get(s,0)<4
                        and hasattr(self.browser,"recover_quarantined")),None)
                    if retry is not None:
                        self.retiring.add(retry)
                        self.lifecycle_counts["recovery_started"]+=1
                        self.last_maintenance_start=time.monotonic()
                        self.recycling[retry]=asyncio.create_task(self._recycle(retry,self.owners[retry],recover=True))
                        continue
                    demand=self._oldest_new_waiter() is not None
                    target=self.warm_spares if self.pressure else min(self.capacity,self.warm_spares+self.burst_reserve)
                    if len(self.spares)+len(self.recycling)<target:
                        candidate=next((s for s in sorted(self.last_used,key=self.last_used.get)
                            if s not in self.leased and s not in self.retiring and s not in self.quarantined and self.owners[s] not in protected
                            and time.monotonic()>=self.recycle_deferred_until.get(s,0)
                            and (demand or now-self.last_used[s]>=self.affinity_grace)),None)
                        if candidate is not None:
                            self.retiring.add(candidate)
                            self.lifecycle_counts["recycle_started"]+=1
                            self.last_maintenance_start=time.monotonic()
                            self.recycling[candidate]=asyncio.create_task(self._recycle(candidate,self.owners[candidate]))
                            continue
                # Expired legacy affinity cannot be leased again. A waiter for
                # that session must not block retiring the expired slot, or
                # both acquisition and cleanup wait on each other until timeout.
                # Active leases remain protected; recycle mode never uses TTL drop.
                expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                              if s not in self.leased and s not in self.retiring and self.owners[s] not in pinned and now-self.last_used[s]>=self.idle_seconds),None)
                reason="idle_ttl"
                # A deferred/slow recycle is not a reason to destroy healthy
                # capacity at ordinary pressure. Only critical memory may shrink.
                if self.recycle_idle:
                    expired=None
                if expired is not None and hasattr(self.browser,"idle_safe"):
                    try:
                        if not await self.browser.idle_safe(expired): expired=None
                    except Exception:
                        expired=None
                stale_spare=next((x for x in self.spares if now-self.spare_born.get(x,now)>=self.idle_seconds),None)
                rotate_spare=stale_spare is not None and hasattr(self.browser,"idle_safe")
                if rotate_spare and len(self.spares)>self.warm_spares:
                    try:
                        if await self.browser.idle_safe(stale_spare):
                            self.spares.remove(stale_spare)
                            action=("drop",stale_spare)
                    except Exception:
                        pass
                if expired is None and not self.recycle_idle and self.evict_idle_on_demand and self._oldest_new_waiter() is not None and not self.spares and not self.creating and len(self.owners)>=self.capacity:
                    expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                                  if s not in self.leased and s not in self.retiring
                                  and self.owners[s] not in protected),None)
                    if expired is not None: reason="demand"
                # Keep two warm spares without evicting active or awaited owners.
                if (expired is None and not self.recycle_idle and self.replenish_idle and not self.pressure
                        and self.capacity>self.warm_spares and not self.creating
                        and len(self.spares)<self.warm_spares
                        and len(self.owners)+len(self.spares)>=self.capacity
                        and self._prepare_allowed()
                        and time.monotonic()>=self.next_prepare_at):
                    expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                                  if s not in self.leased and s not in self.retiring and self.owners[s] not in protected
                                  and now-self.last_used[s]>=1),None)
                    if expired is not None: reason="warm_reserve"
                # For long-lived REST conversation affinity, reclaim an idle
                # owner under pressure after spare tabs have been exhausted.
                # Never retire an active lease or a conversation with a waiter.
                if (expired is None and self.evict_idle_under_pressure and self.pressure
                        and not self.spares and (not self.recycle_idle or not self.can_reuse())
                        and (not self.recycle_idle or len(self.browser.tabs)>self.warm_spares)):
                    expired=next((s for s in sorted(self.last_used,key=self.last_used.get)
                                  if s not in self.leased and s not in self.retiring
                                  and s not in self.quarantined and self.owners[s] not in protected and time.monotonic()>=self.recycle_deferred_until.get(s,0)),None)
                    if expired is not None: reason="pressure_owner"
                # Short-lived pressure spikes during renderer replacement
                # should not cause a destructive create/drop feedback loop.
                critical_sustained=(not self.adaptive or self.current_ratio>=.94 or
                    (self.critical_since is not None and time.monotonic()-self.critical_since>=2))
                if self.adaptive and reason=="pressure_owner" and not critical_sustained:
                    expired=None
                if action is not None:
                    pass
                elif expired is not None:
                    self.lifecycle_counts["retire_"+reason]+=1
                    self.retiring.add(expired)
                    action=("drop",expired)
                elif critical_sustained and self.pressure and self.spare is not None and (not self.recycle_idle or (not self.can_reuse() and len(self.browser.tabs)>self.warm_spares)):
                    self.lifecycle_counts["retire_pressure_spare"]+=1
                    action=("drop",self.spares.pop())
                elif (not self.pressure and len(self.preparing)<self.prepare_parallel
                      and (not self.adaptive or (not self.recycling and (not self.leased or len(self.spares)<self.warm_spares)
                           and (self.cpu_ratio()<.78 or not self.spares)))
                      and len(self.spares)+len(self.preparing)+len(self.recycling)<min(self.capacity,self.desired_spares()+int(rotate_spare))
                      and len(self.owners)+len(self.spares)+len(self.preparing)+int(self.checking is not None)<self.capacity
                      and self._prepare_allowed() and time.monotonic()>=self.next_prepare_at):
                    slot=self.next_slot; self.next_slot+=1
                    self.preparing[slot]=asyncio.create_task(self._create_prepare(slot))
                    continue
                elif (self.can_reuse() and not self.waiters and self.spares
                      and (not self.adaptive or (not self.leased and not self.recycling))
                      and hasattr(self.browser,"check_spare")
                      and (due:=next((s for s in self.spares if
                          time.monotonic()-self.spare_checked.get(s,0)>=self.probe_interval),None)) is not None):
                    self.spares.remove(due)
                    self.checking=due
                    action=("check",due)
                else:
                    try:
                        async with asyncio.timeout(self.poll): await self.cv.wait()
                    except TimeoutError: pass
                    continue
            kind,slot=action
            if kind=="check":
                try:
                    async with asyncio.timeout(6):
                        await self.browser.check_spare(slot)
                    async with self.cv:
                        self.spare_checked[slot]=time.monotonic()
                        self.spares.append(slot)
                        self.lifecycle_counts["spare_check_ok"]+=1
                except Exception:
                    self.lifecycle_counts["spare_check_failed"]+=1
                    await self._drop(slot)
                finally:
                    async with self.cv:
                        self.checking=None
                        self.cv.notify_all()
            else:
                await self._drop(slot)
                async with self.cv:
                    if slot in self.retiring:
                        self.retiring.discard(slot); self.owners.pop(slot,None); self.last_used.pop(slot,None)
                    self.cv.notify_all()
    async def _create_prepare(self,slot):
        created=False
        lifecycle_started=time.monotonic()
        before=self.resource_snapshot()
        self.lifecycle_counts["prepare_started"]+=1
        logger.info("WARMUP_PHASE worker=%s stage=create_started",slot)
        try:
            async with asyncio.timeout(self.create_timeout):
                started=time.monotonic()
                try:
                    await self.browser.create(slot)
                finally:
                    self._record_timing("create",started)
                    logger.info("WARMUP_PHASE worker=%s stage=create elapsed_ms=%.3f",slot,(time.monotonic()-started)*1000)
                created=True
                started=time.monotonic()
                try:
                    await self.browser.prepare(slot)
                finally:
                    self._record_timing("prepare",started)
                    logger.info("WARMUP_PHASE worker=%s stage=prepare elapsed_ms=%.3f",slot,(time.monotonic()-started)*1000)
        except Exception as exc:
            self.prepare_failures+=1
            self.consecutive_prepare_failures+=1
            self.lifecycle_counts["prepare_failed"]+=1
            self.last_prepare_failure={"stage":"prepare" if created else "create",
                                       "type":type(exc).__name__}
            logger.warning("Pool preparation failed: stage=%s type=%s",
                           self.last_prepare_failure["stage"],self.last_prepare_failure["type"])
            if not created:
                if isinstance(exc,CleanCreateFailure):
                    self.lifecycle_counts["create_recovered"]+=1
                    self.next_prepare_at=time.monotonic()+min(30,5*2**min(3,self.consecutive_prepare_failures-1))
                else:
                    # Unknown creation outcome: fail closed.
                    async with self.cv:
                        self.closed=True
                        self.cv.notify_all()
            else:
                await self._drop(slot)
                if not self.closed and isinstance(exc,TransientPrepareFailure):
                    self.lifecycle_counts["prepare_recovered"]+=1
                    self.next_prepare_at=time.monotonic()+min(30,5*2**min(3,self.consecutive_prepare_failures-1))
                elif self.fail_on_prepare:
                    async with self.cv:
                        self.closed=True
                        self.cv.notify_all()
            await asyncio.sleep(.2)
        else:
            async with self.cv:
                self._pressure()
                if time.monotonic()>=self.next_prepare_at:
                    self.consecutive_prepare_failures=0
                    self.next_prepare_at=0.0
                self.created+=1
                if not self.closed: self.spares.append(slot)
                self.spare_born[slot]=self.clock()
                self.spare_checked[slot]=time.monotonic()
                self.lifecycle_counts["prepare_succeeded"]+=1
                self.peak_tabs=max(self.peak_tabs,len(self.browser.tabs))
        finally:
            async with self.cv:
                self._record_timing("create_prepare_cycle",lifecycle_started)
                self.profile_phase("create",slot,lifecycle_started,before)
                self.preparing.pop(slot,None); self.cv.notify_all()
                logger.info("WARMUP_PHASE worker=%s stage=cycle elapsed_ms=%.3f",slot,(time.monotonic()-lifecycle_started)*1000)

    async def _drop(self,slot):
        started=time.monotonic()
        self.spare_born.pop(slot,None)
        self.spare_checked.pop(slot,None)
        self.slot_profiles.pop(slot,None)
        self.recycle_deferred_until.pop(slot,None)
        self.quarantined.pop(slot,None)
        self.quarantine_attempts.pop(slot,None)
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
                            if match not in self.leased and match not in self.retiring and match not in self.quarantined:
                                if (not self.recycle_idle or self.can_reuse()) and (self.recycle_idle or self.clock()-self.last_used[match]<self.idle_seconds or session in self.pinned_sessions()):
                                    self.leased.add(match); self.peak_leased=max(self.peak_leased,len(self.leased)); self.hits+=1; self.last_activity=time.monotonic(); self._record_timing("acquire_affinity",started); return match
                                self.cv.notify_all()
                        elif (self.can_reuse() and self.spare is not None
                              and self._oldest_new_waiter()==session):
                            slot=self.spares.pop(0)
                            self.owners[slot]=session; self.leased.add(slot); self.peak_leased=max(self.peak_leased,len(self.leased)); self.warm_hits+=1
                            self.last_activity=time.monotonic(); self._record_timing("acquire_spare",started); self.cv.notify_all(); return slot
                        if not waited:
                            self.lifecycle_counts["acquire_waited"]+=1
                            waited=True
                        if self.adaptive:
                            try:
                                async with asyncio.timeout(.2): await self.cv.wait()
                            except TimeoutError: pass
                        else:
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
        started=time.monotonic();before=self.resource_snapshot()
        try:
            yield slot,self.browser.tabs[slot][1]
            failed=False
        finally:
            self.profile_phase("lease",slot,started,before)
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
        if self.preparing: await asyncio.gather(*list(self.preparing.values()),return_exceptions=True)
        if self.recycling: await asyncio.gather(*list(self.recycling.values()),return_exceptions=True)
        for slot in list(self.browser.tabs): await self._drop(slot)
