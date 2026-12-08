import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.cdp_driver import CDPDriver, AuthExpiredError
from chatgpt_web2api.rest_owned_pool import ForegroundLease
from chatgpt_web2api.kestrel import active_trace

CID="6b155368-db04-83ed-b6a1-49e50c90eb7d"
URL="https://chatgpt.com/c/"+CID
FLAGS=dict.fromkeys(("route","document_ready","document_changed","editor_present","editor_editable","editor_empty","history_visible","idle","signed_in","no_challenge","page_visible","focused"),True)
FLAGS.update(login_visible=False,draft_present=False,ready_state="complete")

class ConversationReadinessTests(unittest.IsolatedAsyncioTestCase):
    def driver(self, reads):
        d=MagicMock()
        d._current_conv_id="old"
        d.target_id="owned"
        d._ws=object()
        d.has_owned_target=True
        d._raise_page_blocker=AsyncMock()
        gate=MagicMock()
        gate.guard.observe_browser=AsyncMock(return_value=False)
        d._foreground_lease=ForegroundLease(gate,d)
        d._js_strict=AsyncMock(side_effect=reads)
        d._cdp=AsyncMock(return_value={})
        d._conversation_readiness_probe=CDPDriver._conversation_readiness_probe
        d._is_url_at_conversation=CDPDriver._is_url_at_conversation
        return d

    async def test_verified_same_tab_reuses_without_reload(self):
        d=self.driver([FLAGS,URL])
        await CDPDriver.navigate_conversation(d,CID)
        d._cdp.assert_not_called()
        self.assertEqual(d._current_conv_id,CID)

    async def test_other_chat_requires_navigation_and_new_document(self):
        d=self.driver([{**FLAGS,"route":False},123,FLAGS,URL])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)) as w:
            await CDPDriver.navigate_conversation(d,CID)
            self.assertIn("performance.timeOrigin!==123",w.await_args.args[1])
        self.assertEqual(d._cdp.await_count,1)
        self.assertEqual(d._cdp.await_args.args,("Page.navigate",{"url":URL}))
        self.assertFalse(d._cdp.await_args.kwargs["_retry"])
        self.assertEqual(d._current_conv_id,CID)

    async def test_same_chat_busy_never_reloads_or_sends(self):
        busy={**FLAGS,"idle":False}
        d=self.driver([busy,busy])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError,"idle"):
                await CDPDriver.navigate_conversation(d,CID)
        self.assertIsNone(d._current_conv_id)
        d._cdp.assert_not_called()

    async def test_wrong_final_url_rejected(self):
        d=self.driver([FLAGS,"https://chatgpt.com/c/other"])
        with self.assertRaisesRegex(RuntimeError,"displaced"):
            await CDPDriver.navigate_conversation(d,CID)
        self.assertIsNone(d._current_conv_id)

    async def test_invalid_id_rejected(self):
        d=self.driver([])
        with self.assertRaises(ValueError):
            await CDPDriver.navigate_conversation(d,"not-id")
        d._cdp.assert_not_called()

    def test_strict_origin_and_new_turn_selector(self):
        self.assertTrue(CDPDriver._is_url_at_conversation(URL,CID))
        self.assertFalse(CDPDriver._is_url_at_conversation("https://chatgpt.com.evil.example/c/"+CID,CID))
        self.assertFalse(CDPDriver._is_url_at_conversation("http://chatgpt.com/c/"+CID,CID))
        probe=CDPDriver._conversation_readiness_probe(CID)
        for t in ("data-turn-key","data-message-author-role","history_visible","editor_empty","no_challenge","stop-button"):
            self.assertIn(t,probe)

    async def test_cold_shell_retries_once_then_verifies(self):
        missing={**FLAGS,"editor_present":False,"editor_editable":False,"editor_empty":False,"history_visible":False,"signed_in":False}
        d=self.driver([{**FLAGS,"route":False},123,missing,456,FLAGS,URL])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(side_effect=[False,True])) as wait:
            await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(d._cdp.await_count,2)
        self.assertEqual(wait.await_count,2)
        self.assertGreater(wait.await_args_list[0].kwargs["timeout"],20)
        self.assertIn("performance.timeOrigin!==456",wait.await_args.args[1])
        self.assertEqual(d._current_conv_id,CID)

    async def test_second_failed_shell_never_navigates_third_time(self):
        missing={**FLAGS,"editor_present":False,"editor_editable":False,"editor_empty":False,"history_visible":False,"signed_in":False}
        d=self.driver([{**FLAGS,"route":False},123,missing,456,missing])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError,"Conversation readiness failed"):
                await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(d._cdp.await_count,2)
        self.assertIsNone(d._current_conv_id)

    async def test_retry_rejected_on_unsafe_or_unverified_state(self):
        missing={**FLAGS,"editor_present":False,"editor_editable":False,"editor_empty":False,"history_visible":False,"signed_in":False}
        for change in ({"idle":False},{"draft_present":True},{"no_challenge":False},
                       {"login_visible":True},{"route":False},{"page_visible":False},
                       {"focused":False},{"draft_present":None},{"editor_present":True},
                       {"document_changed":False},{"document_ready":False}):
            with self.subTest(change=change):
                d=self.driver([{**FLAGS,"route":False},123,{**missing,**change}])
                with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)):
                    with self.assertRaises(RuntimeError):
                        await CDPDriver.navigate_conversation(d,CID)
                self.assertEqual(d._cdp.await_count,1)
                self.assertIsNone(d._current_conv_id)

    async def test_observer_ready_but_fresh_state_not_ready(self):
        busy={**FLAGS,"idle":False}
        d=self.driver([busy,busy])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)):
            with self.assertRaisesRegex(RuntimeError,"idle"):
                await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(d._cdp.await_count,0)

    async def test_no_retry_after_send_attempt_or_account_blocker(self):
        missing={**FLAGS,"editor_present":False,"editor_editable":False,"editor_empty":False,"history_visible":False,"signed_in":False}
        for blocker in (False,True):
            d=self.driver([{**FLAGS,"route":False},123,missing])
            if blocker:d._raise_page_blocker.side_effect=AuthExpiredError()
            token=active_trace.set({"marks":{} if blocker else {"send_attempt":1}})
            try:
                with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)),patch("chatgpt_web2api.kestrel.audit_event"):
                    with self.assertRaises((RuntimeError,AuthExpiredError)):
                        await CDPDriver.navigate_conversation(d,CID)
                self.assertEqual(d._cdp.await_count,1)
            finally:active_trace.reset(token)

    async def test_disabled_retry_keeps_single_navigation(self):
        missing={**FLAGS,"editor_present":False,"editor_editable":False,"editor_empty":False}
        d=self.driver([{**FLAGS,"route":False},123,missing])
        with patch.dict("os.environ",{"KESTREL_NAVIGATION_GUARD":"0"}),patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)):
            with self.assertRaises(RuntimeError):
                await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(d._cdp.await_count,1)

    def test_visible_composer_draft_probe(self):
        import json,shutil,subprocess
        if not shutil.which("node"):self.skipTest("Node required for JS fixture")
        probe=CDPDriver._conversation_readiness_probe(CID)
        for text,hidden,draft in (("",True,False),("actual draft",True,True),("",False,False)):
            with self.subTest(draft=draft,hidden=hidden):
                cfg=json.dumps({"url":URL,"text":text,"hidden":hidden})
                script=r"""
const cfg=CONFIG;
global.location={href:cfg.url};
global.getComputedStyle=x=>({visibility:x.visible?'visible':'hidden'});
const item=(text,visible,editable=true,tagName='DIV')=>({textContent:text,innerText:text,value:tagName==='TEXTAREA'?text:undefined,visible,isContentEditable:editable,tagName,getClientRects:()=>visible?[{}]:[],matches:()=>false});
const active=item(cfg.text,true);
const shadow=item(cfg.hidden?'old hidden text':'',false,true,'TEXTAREA');
const turn=item('history',true,false);
global.document={readyState:'complete',visibilityState:'visible',hasFocus:()=>true,
 querySelectorAll:s=>s.includes('auth/login')?[]:s.includes('data-message-author-role')?[turn]:[shadow,active],
 querySelector:s=>s.includes('Select ChatGPT model')?{}:null};
console.log(JSON.stringify((PROBE)()));
"""
                result=subprocess.run(["node","-e",script.replace("CONFIG",cfg,1).replace("PROBE",probe,1)],capture_output=True,text=True,timeout=5,check=True)
                flags=json.loads(result.stdout)
                self.assertEqual(flags["draft_present"],draft)
                self.assertEqual(flags["hidden_composer_text"],hidden)
                self.assertEqual(flags["editor_empty"],not draft)

    async def test_hidden_mirror_does_not_block_safe_cold_navigation(self):
        old={**FLAGS,"route":False,"hidden_composer_text":True,"editor_empty":True,"draft_present":False}
        d=self.driver([old,123,FLAGS,URL])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)):
            await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(d._cdp.await_count,1)
        self.assertEqual(d._current_conv_id,CID)

    async def test_visible_draft_blocks_cold_navigation(self):
        d=self.driver([{**FLAGS,"route":False,"draft_present":True,"editor_empty":False}])
        with self.assertRaisesRegex(RuntimeError,"unsafe"):
            await CDPDriver.navigate_conversation(d,CID)
        d._cdp.assert_not_awaited()

    async def test_observed_hydration_429_stops_before_retry(self):
        from chatgpt_web2api.cdp_driver import RateLimitError
        from chatgpt_web2api.identity_listener import IdentityListener
        d=self.driver([{**FLAGS,"route":False},123])
        listener=IdentityListener(d)
        async def navigate(*a,**kw):
            url="https://chatgpt.com/backend-api/conversation/"+CID
            listener._on_request_will_be_sent({"params":{"requestId":"fetch","request":{"method":"GET","url":url}}})
            listener._on_response_received({"params":{"requestId":"fetch","response":{"status":429,"url":url,"headers":{"Retry-After":"90"}}}})
            return {}
        d._cdp.side_effect=navigate
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)) as wait:
            with self.assertRaises(RateLimitError) as ctx:
                await CDPDriver.navigate_conversation(d,CID)
        self.assertEqual(ctx.exception.retry_after,90)
        d._cdp.assert_awaited_once()
        wait.assert_not_awaited()
        self.assertIsNone(d._current_conv_id)
        self.assertIsNone(d._navigation_watch)
