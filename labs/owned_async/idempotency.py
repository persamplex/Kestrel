"""Bounded in-process request identity registry for the owned fixture."""
import time

class Conflict(Exception): pass
class RegistryFull(Exception): pass

class Registry:
    def __init__(self, limit=1024, ttl=600, clock=time.monotonic):
        self.limit=limit
        self.ttl=ttl
        self.clock=clock
        self.entries={}

    def reserve(self, principal, session, request_id):
        now=self.clock()
        for key,(state,expires) in list(self.entries.items()):
            if state!="active" and expires<=now:
                del self.entries[key]
        key=(principal,session,request_id)
        if key in self.entries:
            raise Conflict("request already seen")
        if len(self.entries)>=self.limit:
            raise RegistryFull("registry full")
        self.entries[key]=("active",None)
        return key

    def finish(self,key):
        if key in self.entries:
            self.entries[key]=("terminal",self.clock()+self.ttl)
