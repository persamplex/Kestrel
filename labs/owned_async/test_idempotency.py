import unittest
from labs.owned_async.idempotency import Registry, Conflict, RegistryFull

class RegistryTests(unittest.TestCase):
    def test_duplicates_and_scope(self):
        r=Registry()
        k=r.reserve("p","s","a")
        with self.assertRaises(Conflict): r.reserve("p","s","a")
        r.finish(k)
        with self.assertRaises(Conflict): r.reserve("p","s","a")
        r.reserve("p","other","a")
        r.reserve("other","s","a")

    def test_active_never_expires_and_limit(self):
        now=[0]
        r=Registry(limit=1,ttl=600,clock=lambda:now[0])
        k=r.reserve("p","s","a")
        now[0]=1000
        with self.assertRaises(Conflict): r.reserve("p","s","a")
        with self.assertRaises(RegistryFull): r.reserve("p","s","b")
        r.finish(k)
        now[0]=1599
        with self.assertRaises(Conflict): r.reserve("p","s","a")
        now[0]=1600
        r.reserve("p","s","a")
