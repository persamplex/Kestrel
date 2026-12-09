"""Verify completed-turn UI settling without navigation or replay."""
import os
import unittest
from unittest.mock import patch,AsyncMock,MagicMock
from types import SimpleNamespace
from chatgpt_web2api.rest_owned_pool import OwnedDriverBrowser,RestOwnedPool,wait_completed_ui
from chatgpt_web2api.json_bridge import format_warning
import test_warning_affinity as warning
import test_json_bridge as fixture

CID="12345678-1234-1234-1234-123456789abc"
URL="https://chatgpt.com/c/"+CID

class SettleUnitTests(unittest.IsolatedAsyncioTestCase):
    def driver(self):
        return SimpleNamespace(has_owned_target=True,is_connected=True,target_id="fixture",
                               _ws=object(),_current_conv_id=CID,_js_strict=AsyncMock())
    async def test_transient_idle_wait(self):
        d=self.driver()
        ready=iter([False,False,True])
        async def js(expr,**kw):
            if expr=="location.href":return URL
            if expr=="performance.timeOrigin":return 123.0
            return next(ready)
        d._js_strict.side_effect=js
        self.assertEqual(await wait_completed_ui(d,target=d.target_id,socket=d._ws,cid=CID,
            route=URL,document=123.0,predicate="idle",guard=MagicMock(),purpose="test",timeout=1),"ready")
        self.assertEqual(sum(a.args[0]=="idle" for a in d._js_strict.await_args_list),3)
    async def test_document_or_target_change_fails_closed(self):
        for drift in ("document","socket","route"):
            d=self.driver();probes=0
            async def js(expr,**kw):
                nonlocal probes
                if expr=="location.href":return URL+"/changed" if probes and drift=="route" else URL
                if expr=="performance.timeOrigin":return 456.0 if probes and drift=="document" else 123.0
                probes+=1
                if drift=="socket":d._ws=object()
                return False
            d._js_strict.side_effect=js
            self.assertEqual(await wait_completed_ui(d,target=d.target_id,socket=d._ws,cid=CID,
                route=URL,document=123.0,predicate="idle",guard=MagicMock(),purpose="test",timeout=1),"identity_changed")
            self.assertEqual(probes,1)
    async def test_permanent_not_idle_stops(self):
        d=self.driver()
        async def js(expr,**kw):
            return URL if expr=="location.href" else 123.0 if expr=="performance.timeOrigin" else False
        d._js_strict.side_effect=js
        self.assertEqual(await wait_completed_ui(d,target=d.target_id,socket=d._ws,cid=CID,
            route=URL,document=123.0,predicate="idle",guard=MagicMock(),purpose="test",timeout=.05),"composer_not_idle")

class SettleHTTPTests(warning.WarningHTTPTests):
    async def test_delayed_composer_sends_all_three_warnings_in_same_tab(self):
        self.responses=["wrong","still wrong","third wrong",fixture.CALL]
        original=fixture.fixture.FixtureDriver._js_strict
        predicate=OwnedDriverBrowser.recycle_safe_expression()
        blocked={}
        async def js(d,script,**kw):
            if script==predicate and self.sent:
                attempt=len(self.sent)
                blocked[attempt]=blocked.get(attempt,0)+1
                if blocked[attempt]<=2:return False
            return await original(d,script,**kw)
        with patch.object(fixture.fixture.FixtureDriver,"_js_strict",js):
            r=await self.bridge_post({**fixture.BODY,"stream":False})
            self.assertEqual(r.status,200,await r.text())
            obj=await r.json()
        self.assertEqual(obj["choices"][0]["finish_reason"],"tool_calls")
        self.assert_warnings(3)
        self.assertEqual(len({x[0] for x in self.sent}),1)
        self.assertTrue(all(blocked[i]>=3 for i in (1,2,3)))

    async def test_not_ready_does_not_send_warning_and_retains_settled_failed_turn(self):
        self.responses=["bad JSON"]
        original=fixture.fixture.FixtureDriver._js_strict
        repair_predicate=OwnedDriverBrowser.recycle_safe_expression()
        retain_predicate=RestOwnedPool.safe_preload_expression()
        probes=0
        async def js(d,script,**kw):
            nonlocal probes
            if self.sent and script==repair_predicate:return False
            if self.sent and script==retain_predicate:
                probes+=1
                if probes==1:return False
            return await original(d,script,**kw)
        with patch.dict(os.environ,{"KESTREL_COMPLETED_UI_SETTLE_SECONDS":"1"}),patch.object(fixture.fixture.FixtureDriver,"_js_strict",js):
            r=await self.bridge_post({**fixture.BODY,"stream":False})
            self.assertEqual(r.status,502,await r.text())
            err=(await r.json())["error"]
        self.assertEqual(err["reason"],"repair_guard")
        self.assertEqual(err["repair_guard_reason"],"composer_not_idle")
        self.assertTrue(err["response_completed"])
        self.assertEqual(len(self.sent),1)
        self.assertGreaterEqual(probes,2)
        self.assertIn(self.sent[0][0],self.api._async_queue.browser.tabs[next(
            k for k,v in self.api._async_queue.pool.owners.items() if v=="conversation:"+self.sent[0][1])][0].target_id)
        self.assertFalse(self.api._kestrel.samples[-1].get("bridge_json_warning_count"))

    async def test_route_drift_during_settling_does_not_admit_recovery(self):
        self.responses=["bad JSON"]
        original=fixture.fixture.FixtureDriver._js_strict
        predicate=OwnedDriverBrowser.recycle_safe_expression()
        observed=False
        async def js(d,script,**kw):
            nonlocal observed
            if script==predicate and self.sent:
                observed=True
                return False
            if script=="location.href" and observed:return URL+"/other"
            return await original(d,script,**kw)
        with patch.object(fixture.fixture.FixtureDriver,"_js_strict",js):
            r=await self.bridge_post({**fixture.BODY,"stream":False})
            self.assertEqual(r.status,502,await r.text())
            err=(await r.json())["error"]
        self.assertEqual(err["repair_guard_reason"],"identity_changed")
        self.assertNotIn("recovery_eligible",err)
        self.assertNotIn("response_completed",err)
        self.assertEqual(len(self.sent),1)

for name in dir(warning.WarningHTTPTests):
    if name.startswith("test_") and name not in SettleHTTPTests.__dict__:
        setattr(SettleHTTPTests,name,None)
