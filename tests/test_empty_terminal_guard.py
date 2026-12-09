"""Offline tests for a completed public answer followed by an empty final."""
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.kestrel import active_trace
from chatgpt_web2api.terminal_recovery import PUBLIC_FINAL_JS, recover_terminal
import test_terminal_recovery as fixture
import test_json_bridge as http

CID, UID, MID = fixture.CID, fixture.UID, fixture.MID
EMPTY = "00000000-0000-0000-0000-000000000004"
OTHER = "00000000-0000-0000-0000-000000000005"
RAW = "<answer>" + http.CALL + "</answer>"

def message(mid, text, **kw):
    return {"id":mid,"author":{"role":"assistant"},"channel":"final",
            "recipient":"all","end_turn":True,"status":"finished_successfully",
            "content":{"content_type":"text","parts":[text]},**kw}

def mapping():
    return {"id":CID,"current_node":EMPTY,"mapping":{
        UID:{"parent":None,"message":{"id":UID,"author":{"role":"user"}}},
        MID:{"parent":UID,"message":message(MID,RAW)},
        EMPTY:{"parent":MID,"message":message(EMPTY,"")}}}

def project(conv, **overrides):
    data={"cid":CID,"uid":UID,"mid":EMPTY,"doc":123,"token":"fixture",
          "max_chars":10000,"observed_mids":[MID,EMPTY],
          "allow_current_terminal":True,"inspect_empty_terminal":True,
          "allow_empty_terminal":True,"empty_candidate_mid":MID,**overrides}
    js="const __D="+json.dumps(data)+";const fixture="+json.dumps(conv)+"""
    ;globalThis.location={origin:'https://chatgpt.com',pathname:'/c/'+__D.cid};
    globalThis.document={};globalThis.performance={timeOrigin:123};
    globalThis.fetch=async (url,opts)=>{
        if(opts.method!=='GET')throw Error('wrong method');
        return {ok:true,json:async()=>fixture}
    };
    Promise.resolve("""+PUBLIC_FINAL_JS+").then(x=>console.log(x));"
    result=subprocess.run(["node","-e",js],capture_output=True,text=True,timeout=5,check=True)
    return json.loads(result.stdout)

@unittest.skipUnless(shutil.which("node"),"Node required for fixture")
class EmptyTerminalProjectionTests(unittest.TestCase):
    def test_exact_case_recovers_only_unique_direct_parent(self):
        pending=project(mapping(),allow_empty_terminal=False)
        self.assertEqual(pending,{"status":"public_text_pending","mid":EMPTY,"empty_candidate_mid":MID})
        got=project(mapping())
        self.assertEqual(got["status"],"matched_empty_terminal")
        self.assertEqual((got["mid"],got["empty_mid"],got["text"]),(MID,EMPTY,RAW))
        self.assertEqual(bridge.parse_reply(got["text"],http.BODY)[1],"tool_calls")

    def test_nonempty_current_always_wins(self):
        c=mapping();c["mapping"][EMPTY]["message"]=message(EMPTY,http.ANSWER)
        got=project(c)
        self.assertEqual(got["status"],"matched")
        self.assertEqual(got["text"],http.ANSWER)

    def test_unobserved_or_unpinned_or_disabled_not_recovered(self):
        for opts in ({"observed_mids":[EMPTY]}, {"observed_mids":[MID]},
                     {"observed_mids":[]}, {"mid":None},
                     {"empty_candidate_mid":OTHER},{"inspect_empty_terminal":False},
                     {"allow_current_terminal":False}):
            with self.subTest(opts=opts):
                got=project(mapping(),**opts)
                self.assertNotEqual(got["status"],"matched_empty_terminal")
                self.assertNotIn("text",got)

    def test_ambiguity_sibling_intermediate_and_wrong_turn(self):
        variants=[]
        c=mapping();c["mapping"][OTHER]={"parent":UID,"message":message(OTHER,"other answer")};c["mapping"][MID]["parent"]=OTHER;variants.append(c)
        c=mapping();c["mapping"][EMPTY]["parent"]=UID;variants.append(c)
        c=mapping();c["mapping"][OTHER]={"parent":MID,"message":{"id":OTHER,"author":{"role":"assistant"},"channel":"analysis"}};c["mapping"][EMPTY]["parent"]=OTHER;variants.append(c)
        c=mapping();c["mapping"][OTHER]={"parent":MID,"message":{"id":OTHER,"author":{"role":"user"}}};c["mapping"][EMPTY]["parent"]=OTHER;variants.append(c)
        c=mapping();c["mapping"][OTHER]={"parent":UID,"message":message(MID,RAW)};variants.append(c)
        for c in variants:
            got=project(c,observed_mids=[MID,EMPTY,OTHER])
            self.assertNotEqual(got["status"],"matched_empty_terminal")
            self.assertNotIn("text",got)

    def test_failed_or_nontext_candidate_is_not_recovered(self):
        for attrs in ({"end_turn":False},{"status":"finished_partial"},{"channel":"analysis"},
                      {"content":{"content_type":"image","parts":[]}}):
            c=mapping();c["mapping"][MID]["message"]=message(MID,RAW,**attrs)
            got=project(c)
            self.assertNotEqual(got["status"],"matched_empty_terminal")
            self.assertNotIn("text",got)

class EmptyTerminalRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setup_recovery(self):
        n=fixture.failed_reader()
        n.recovery_message_ids=lambda:(MID,EMPTY)
        n.recovery_message_id=lambda:None
        d,scope,socket=fixture.TerminalRecoveryTests().driver(n)
        return n,d,scope,socket

    def pending(self,candidate=MID):
        return json.dumps({"status":"public_text_pending","mid":EMPTY,"empty_candidate_mid":candidate})

    def matched(self,raw=RAW,**kw):
        return json.dumps({"status":"matched_empty_terminal","cid":CID,"uid":UID,
                           "mid":MID,"empty_mid":EMPTY,"text":raw,"prior_public_terminals":1,**kw})

    async def recover(self,n,d,scope,socket,allow=True):
        with patch.dict(os.environ,{"KESTREL_EMPTY_TERMINAL_GUARD":"1",
              "KESTREL_TERMINAL_SNAPSHOT_RECONCILIATION":"1","KESTREL_CURRENT_TERMINAL_SELECTION":"1"}),patch(
              "chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
            return await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10,allow_empty_terminal=allow)

    async def test_last_attempt_only_and_marker(self):
        n,d,scope,socket=self.setup_recovery()
        d._js_with_data_strict.side_effect=[self.pending()]*3+[self.matched()]
        token=active_trace.set({"id":"fixture","marks":{}})
        try:
            self.assertEqual(await self.recover(n,d,scope,socket),(CID,RAW))
            self.assertTrue(active_trace.get()["bridge_empty_terminal_recovered"])
        finally:active_trace.reset(token)
        self.assertEqual([x.args[1]["allow_empty_terminal"] for x in d._js_with_data_strict.await_args_list],
                         [False,False,False,True])
        self.assertEqual(scope.send_posts,1)

    async def test_unstable_candidate_early_match_disabled_and_invalid_envelope(self):
        for replies,allow in (([self.matched()],True),
                              ([self.pending()]*3+[self.matched()],False),
                              ([self.pending(),self.pending(OTHER),self.pending(),self.matched()],True),
                              ([self.pending()]*3+[self.matched("plain text")],True),
                              ([self.pending()]*3+[self.matched('{"content":"x"}')],True)):
            n,d,scope,socket=self.setup_recovery()
            d._js_with_data_strict.side_effect=replies
            self.assertIsNone(await self.recover(n,d,scope,socket,allow))

    async def test_current_node_populates_before_last_poll(self):
        n,d,scope,socket=self.setup_recovery()
        d._js_with_data_strict.side_effect=[self.pending(),json.dumps({"status":"matched",
            "cid":CID,"uid":UID,"mid":EMPTY,"text":http.ANSWER,"prior_public_terminals":1})]
        self.assertEqual(await self.recover(n,d,scope,socket),(CID,http.ANSWER))
        self.assertEqual(d._js_with_data_strict.await_count,2)

class EmptyTerminalCDPTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_driver_path_single_post(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from chatgpt_web2api.cdp_driver import CDPDriver
        from chatgpt_web2api.identity_listener import IdentityListener
        import test_concurrent_sse as wire
        cid,uid,mid=wire.CID,wire.USER_ID,wire.OTHER
        empty="00000000-0000-0000-0000-000000000004"
        pending=json.dumps({"status":"public_text_pending","mid":empty,"empty_candidate_mid":mid})
        matched=json.dumps({"status":"matched_empty_terminal","cid":cid,"uid":uid,
            "mid":mid,"empty_mid":empty,"text":RAW,"prior_public_terminals":1})
        d=SimpleNamespace(_current_conv_id=cid,_target_id="tab",_ws=object(),is_connected=True,
            _foreground_lease=None,_submission_guard=AsyncMock(),_breakers=None,
            _console_diagnostics=MagicMock(),_assert_owned_tab_required=MagicMock(),
            _is_url_at_conversation=CDPDriver._is_url_at_conversation,
            _js_strict=AsyncMock(side_effect=lambda expr,**kw:123.0 if expr=="performance.timeOrigin" else "https://chatgpt.com/c/"+cid),
            ensure_token=AsyncMock(return_value="fixture"),
            _js_with_data_strict=AsyncMock(side_effect=[pending,pending,pending,matched]))
        listener=d._identity_listener=IdentityListener(d);listener._ready=True
        async def cdp(method,args,**kwargs):
            scope=listener._active_scope
            wire.post(listener)
            await asyncio.sleep(.01)
            n=scope.network;scope.observed_status=200;n.started=True
            for event in ({"type":"input_message","input_message":{"id":uid},"conversation_id":cid},
                {"conversation_id":cid,"message":message(mid,"{",status="in_progress",end_turn=False)},
                {"conversation_id":cid,"message":message(empty,"")}):
                fixture.feed(n,event)
            n.feed(b"data: [DONE]\n\n")
            return {"result":{"result":{"value":{"status":"clicked_unconfirmed"}}}}
        d._cdp=AsyncMock(side_effect=cdp)
        token=active_trace.set({"id":"fixture","marks":{"received":time.monotonic()},
                                "bridge_empty_terminal_allowed":True})
        try:
            with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)),patch(
                "chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
                chunks=[c async for c in CDPDriver.send_and_stream(d,"hello",timeout=8,buffered=True)]
            self.assertEqual(chunks[-1].final_text,RAW)
            self.assertEqual(chunks[-1].finish_reason,"stop")
            self.assertEqual(d._cdp.await_count,1)
            self.assertEqual(d._js_with_data_strict.await_count,4)
            self.assertTrue(active_trace.get()["bridge_empty_terminal_recovered"])
            self.assertTrue(active_trace.get()["bridge_terminal_recovered"])
        finally:active_trace.reset(token)
        await asyncio.gather(*list(d._pending_send_helpers))

class EmptyTerminalHTTPTests(http.BridgeHTTPTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from chatgpt_web2api.api_server import APIServer
        original=APIServer._bridge_collect
        async def collect(server,*args,**kwargs):
            result=await original(server,*args,**kwargs)
            trace=active_trace.get()
            if trace and trace.get("bridge_empty_terminal_allowed"):
                trace["bridge_empty_terminal_recovered"]=True
            return result
        p=patch.object(APIServer,"_bridge_collect",collect);p.start();self.addCleanup(p.stop)

    async def test_http_valid_tool_call_no_repair(self):
        self.responses=[RAW]
        r=await self.bridge_post({**http.BODY,"stream":False})
        self.assertEqual(r.status,200,await r.text())
        obj=await r.json()
        self.assertEqual(obj["choices"][0]["finish_reason"],"tool_calls")
        self.assertEqual(len(self.sent),1)

    async def test_http_unknown_tool_and_schema_violation_fail_without_repair(self):
        bad_schema=json.loads(http.CALL)
        bad_schema["tool_calls"][0]["function"]["arguments"]={"wrong":"fixture"}
        for i,raw in enumerate((http.CALL.replace("lookup","unknown"),json.dumps(bad_schema))):
            self.responses=[raw]
            body={**http.BODY,"messages":[{"role":"user","content":"fixture "+str(i)}],"stream":False}
            r=await self.bridge_post(body)
            self.assertEqual(r.status,502,await r.text())
            self.assertEqual((await r.json())["error"]["code"],"invalid_model_json")
            self.assertEqual(len(self.sent),i+1)

    async def test_sse_invalid_tool_after_visible_prefix_fails_closed(self):
        invalid=json.loads(http.CALL)
        invalid["content"]="already visible"
        invalid["tool_calls"][0]["function"]["name"]="not_declared"
        self.responses=[json.dumps(invalid)]
        r=await self.bridge_post(http.BODY)
        raw=await r.text()
        self.assertIn("invalid_model_json",raw)
        self.assertNotIn("[DONE]",raw)
        frames=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertFalse(any(c.get("delta",{}).get("tool_calls") for f in frames for c in f.get("choices",[])))
        self.assertEqual(len(self.sent),1)

    async def test_sse_validated_tool_call_and_done(self):
        self.responses=[RAW]
        r=await self.bridge_post(http.BODY)
        raw=await r.text()
        self.assertIn("[DONE]",raw)
        self.assertIn("tool_calls",raw)
        self.assertNotIn("invalid_model_json",raw)
        self.assertEqual(len(self.sent),1)

for name in dir(http.BridgeHTTPTests):
    if name.startswith("test_") and name not in EmptyTerminalHTTPTests.__dict__:
        setattr(EmptyTerminalHTTPTests,name,None)
