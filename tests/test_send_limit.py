import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.send_limit import detect,limit_text,retry_delay
from chatgpt_web2api.api_errors import error_response
from chatgpt_web2api.cdp_driver import CDPDriver,RateLimitError
from chatgpt_web2api.identity_listener import IdentityListener


class TooltipTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        d=SimpleNamespace(has_owned_target=True,target_id="tab",_target_id="tab",
            _ws=object(),is_connected=True,_js_strict=AsyncMock(),_cdp=AsyncMock(return_value={}),
            _assert_owned_tab_required=MagicMock(),_current_conv_id=None,_breakers=None,
            _console_diagnostics=MagicMock())
        lease=SimpleNamespace(assert_identity=MagicMock(),verify=AsyncMock(),release=MagicMock())
        d._foreground_lease=lease
        return d,lease

    def snapshot(self,**kw):
        return dict(doc=123,path="https://chatgpt.com/",disabled=True,linked=[],tips=[],
                    x=42,y=42,hoverable=True,**kw)

    def test_explicit_quota_not_generic_disabled(self):
        for text in ("You've reached your message limit.", "You’ve hit the limit for GPT-6.2",
                     "Message limit reached. Try again in 2 hours.", "Too many requests",
                     "You have reached the rate limit"):
            self.assertTrue(limit_text(text),text)
        for text in ("Send", "Send message", "Upgrade for higher rate limits",
                     "Please attach a file", "Please wait", "Message limit"):
            self.assertFalse(limit_text(text),text)
        self.assertEqual(retry_delay("Try again in 2 hours"),(7200,False))
        self.assertEqual(retry_delay("You've reached your message limit"),(60,True))

    async def test_native_hover_new_tooltip(self):
        d,lease=self.fixture()
        before=self.snapshot()
        after={**before,"tips":["You've reached your message limit. Try again in 2 hours."]}
        d._js_strict.side_effect=[before,after]
        found=await detect(d,lease)
        self.assertEqual(found,{"source":"send_button_tooltip","retry_after":7200,"retry_after_estimated":False})
        d._cdp.assert_awaited_once_with("Input.dispatchMouseEvent",{"type":"mouseMoved","x":42,"y":42,"button":"none","buttons":0},timeout=2,_retry=False)

    async def test_direct_description_and_unrelated_tooltip(self):
        d,lease=self.fixture()
        d._js_strict.return_value={**self.snapshot(),"linked":["Message limit reached"]}
        self.assertEqual((await detect(d,lease))["source"],"send_button_description")
        d._cdp.assert_not_awaited()
        d._js_strict.return_value={**self.snapshot(),"tips":["Message limit reached"],"hoverable":False}
        self.assertIsNone(await detect(d,lease))

    async def test_drift_never_confirms(self):
        d,lease=self.fixture()
        d._js_strict.side_effect=[self.snapshot(),{**self.snapshot(),"doc":456,"tips":["Message limit reached"]}]
        self.assertIsNone(await detect(d,lease))

    async def test_deferred_literal_limit_never_sends(self):
        d,lease=self.fixture()
        listener=d._identity_listener=IdentityListener(d);listener._ready=True
        d._cdp.return_value={"result":{"result":{"value":{
            "status":"draft_ready","success":True,"sent":False,"verified":True,
            "literalDeferred":True,"literalDraftVerified":True,
            "literalDocument":123,"literalPath":"https://chatgpt.com/"}}}}
        quota={"source":"send_button_tooltip","retry_after":7200,"retry_after_estimated":False}
        with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)),patch("chatgpt_web2api.send_limit.detect",new=AsyncMock(return_value=quota)) as probe:
            with self.assertRaises(RateLimitError) as ctx:
                async for _ in CDPDriver.send_and_stream(d,'{"content":"fixture"}',timeout=4,literal=True):pass
        probe.assert_awaited_once()
        d._cdp.assert_awaited_once()
        r=error_response(ctx.exception)
        payload=json.loads(r.text)["error"]
        self.assertEqual((r.status,payload["code"],payload["rate_limit_source"]),(429,"rate_limit_exceeded","send_button_tooltip"))
        self.assertFalse(payload["message_submitted"])
        self.assertEqual(r.headers["Retry-After"],"7200")

    async def test_deferred_literal_no_quota_resumes_only_once(self):
        from test_concurrent_sse import post,finish
        d,lease=self.fixture()
        listener=d._identity_listener=IdentityListener(d);listener._ready=True
        expected='{"content":"fixture"}'
        count=0
        async def cdp(method,args,**kwargs):
            nonlocal count
            self.assertEqual(method,"Runtime.evaluate")
            count+=1
            if count==1:
                return {"result":{"result":{"value":{
                    "status":"draft_ready","success":True,"sent":False,"verified":True,
                    "literalDeferred":True,"literalDraftVerified":True,
                    "literalDocument":123,"literalPath":"https://chatgpt.com/"}}}}
            self.assertEqual(count,2)
            self.assertIn("replaceDraft:false",args["expression"])
            post(listener,text=expected)
            async def reply():
                await asyncio.sleep(.01)
                finish(listener._active_scope)
            asyncio.create_task(reply())
            return {"result":{"result":{"value":{"status":"clicked_unconfirmed"}}}}
        d._cdp.side_effect=cdp
        with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)),patch("chatgpt_web2api.send_limit.detect",new=AsyncMock(return_value=None)):
            chunks=[c async for c in CDPDriver.send_and_stream(d,expected,timeout=4,literal=True)]
        self.assertEqual([x.delta for x in chunks],["PONG",""])
        self.assertEqual(count,2)
