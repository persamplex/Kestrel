import json
import shutil
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
from chatgpt_web2api.network_reply import NetworkReply
from chatgpt_web2api.terminal_recovery import PUBLIC_FINAL_JS,recover_terminal
from chatgpt_web2api.cdp_driver import CDPDriver,RateLimitError

CID="00000000-0000-0000-0000-000000000001"
UID="00000000-0000-0000-0000-000000000002"
MID="00000000-0000-0000-0000-000000000003"

def feed(n,obj):
    n.feed(("data: "+json.dumps(obj)+"\n\n").encode())

def failed_reader():
    n=NetworkReply(CID)
    feed(n,{"type":"input_message","input_message":{"id":UID},"conversation_id":CID})
    feed(n,{"conversation_id":CID,"message":{"id":MID,"author":{"role":"assistant"},
        "channel":"final","recipient":"all","status":"in_progress","end_turn":False,
        "content":{"content_type":"text","parts":["{"]}}})
    feed(n,{"o":"append","p":"/message/content/missing","v":[]})
    n.feed(b"data: [DONE]\n\n")
    return n

class TerminalRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def driver(self,n):
        socket=object()
        scope=SimpleNamespace(input_integrity_unverified=False,target_id="tab",_closed=False,
            send_posts=1,observed_request_id="wire",observed_status=200)
        d=SimpleNamespace(is_connected=True,_ws=socket,_target_id="tab",
            _identity_listener=SimpleNamespace(_active_scope=scope),
            _is_url_at_conversation=CDPDriver._is_url_at_conversation,
            _js_strict=AsyncMock(side_effect=lambda expr,**kw:123.0 if expr=="performance.timeOrigin" else "https://chatgpt.com/c/"+CID),
            ensure_token=AsyncMock(return_value="fixture"),
            _js_with_data_strict=AsyncMock(return_value=json.dumps(
                {"status":"matched","cid":CID,"uid":UID,"mid":MID,"text":"fixture answer"})))
        return d,scope,socket

    async def test_only_done_and_exact_identity_can_recover(self):
        n=failed_reader()
        self.assertTrue(n.recovery_eligible(UID))
        self.assertIsNone(n.result(UID))
        self.assertFalse(n.recovery_eligible(CID))
        d,scope,socket=self.driver(n)
        self.assertEqual(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10),(CID,"fixture answer"))
        self.assertEqual(d._js_with_data_strict.await_count,1)
        self.assertEqual(d._js_strict.await_count,4)
        d._js_with_data_strict.reset_mock()
        scope.send_posts=2
        self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
        d._js_with_data_strict.assert_not_awaited()

    async def test_no_done_wrong_scope_or_unverified_input_never_fetches(self):
        for case in ("no_done","socket","input","route"):
            n=failed_reader()
            d,scope,socket=self.driver(n)
            if case=="no_done":n.received_done=False
            elif case=="socket":d._ws=object()
            elif case=="input":scope.input_integrity_unverified=True
            else:d._js_strict.side_effect=lambda expr,**kw:123.0 if expr=="performance.timeOrigin" else "https://chatgpt.com/c/"+MID
            self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
            d._js_with_data_strict.assert_not_awaited()

    async def test_wrong_response_id_or_route_after_fetch_rejected(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        d._js_with_data_strict.return_value=json.dumps(
            {"status":"matched","cid":CID,"uid":UID,"mid":"wrong","text":"fixture"})
        self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
        d,scope,socket=self.driver(n)
        d._js_strict.side_effect=["https://chatgpt.com/c/"+CID,123.0,"https://chatgpt.com/c/"+MID]
        self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))

    async def test_rate_limit_not_retried(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        d._js_with_data_strict.return_value=json.dumps({"status":"http_error","http_status":429,"retry_after":"83"})
        with self.assertRaises(RateLimitError) as ctx:
            await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10)
        self.assertEqual(ctx.exception.retry_after,83)
        self.assertEqual(d._js_with_data_strict.await_count,1)

    async def test_pending_snapshot_reconciles_without_resend(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        matched={"status":"matched","cid":CID,"uid":UID,"mid":MID,"text":"fixture answer"}
        d._js_with_data_strict.side_effect=[json.dumps({"status":"public_terminal_pending"}),
            json.dumps({"status":"public_status_pending","mid":MID}),
            json.dumps({"status":"public_end_turn_pending","mid":MID}),json.dumps(matched)]
        with patch("chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
            self.assertEqual(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10),(CID,"fixture answer"))
        self.assertEqual(d._js_with_data_strict.await_count,4)
        d.ensure_token.assert_awaited_once()
        for call in d._js_with_data_strict.await_args_list:
            self.assertEqual(call.args[1]["cid"],CID)
            self.assertEqual(call.args[1]["uid"],UID)
            self.assertEqual(call.args[1]["mid"],MID)
            self.assertEqual(call.args[1]["doc"],123.0)

    async def test_pending_exhaustion_bounded_and_opt_out(self):
        for enabled,count in (("1",4),("0",1)):
            n=failed_reader()
            d,scope,socket=self.driver(n)
            d._js_with_data_strict.return_value=json.dumps({"status":"public_status_pending","mid":MID})
            with patch.dict("os.environ",{"KESTREL_TERMINAL_SNAPSHOT_RECONCILIATION":enabled}),patch(
                "chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
                self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
            self.assertEqual(d._js_with_data_strict.await_count,count)

    async def test_snapshot_identity_pinned_across_reads(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        n.recovery_message_id=lambda:None
        n.recovery_message_ids=lambda:()
        d._js_with_data_strict.side_effect=[json.dumps({"status":"public_status_pending","mid":MID}),
            json.dumps({"status":"matched","cid":CID,"uid":UID,"mid":"different","text":"wrong answer"})]
        with patch("chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
            self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
        self.assertEqual(d._js_with_data_strict.await_count,2)
        self.assertIsNone(d._js_with_data_strict.await_args_list[0].args[1]["mid"])
        self.assertEqual(d._js_with_data_strict.await_args_list[1].args[1]["mid"],MID)

    async def test_document_or_wire_drift_prevents_next_read(self):
        for case in ("document","wire","input"):
            n=failed_reader()
            d,scope,socket=self.driver(n)
            if case=="document":
                d._js_strict.side_effect=["https://chatgpt.com/c/"+CID,123.0,
                    "https://chatgpt.com/c/"+CID,123.0,
                    "https://chatgpt.com/c/"+CID,124.0]
                d._js_with_data_strict.return_value=json.dumps({"status":"public_status_pending","mid":MID})
            else:
                async def fetch(*args,**kw):
                    if case=="wire":scope.observed_request_id="other-wire"
                    else:scope.input_integrity_unverified=True
                    return json.dumps({"status":"public_status_pending","mid":MID})
                d._js_with_data_strict.side_effect=fetch
            with patch("chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
                self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
            self.assertEqual(d._js_with_data_strict.await_count,1)

    async def test_hard_failures_are_never_retried(self):
        for status in ("conversation_advanced","branch_unverified","assistant_identity_mismatch",
                       "anchor_unverified","non_text_terminal","terminal_not_current","public_status_failed","fetch_failed"):
            n=failed_reader()
            d,scope,socket=self.driver(n)
            d._js_with_data_strict.return_value=json.dumps({"status":status})
            with patch("chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
                self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
            self.assertEqual(d._js_with_data_strict.await_count,1)

    async def test_rate_limit_after_pending_never_retried(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        d._js_with_data_strict.side_effect=[json.dumps({"status":"public_end_turn_pending","mid":MID}),
            json.dumps({"status":"http_error","http_status":429,"retry_after":"83"})]
        with patch("chatgpt_web2api.terminal_recovery.RECONCILIATION_DELAYS",(0,0,0)):
            with self.assertRaises(RateLimitError) as ctx:
                await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10)
        self.assertEqual(ctx.exception.retry_after,83)
        self.assertEqual(d._js_with_data_strict.await_count,2)

    async def test_public_branch_projection_in_javascript(self):
        if not shutil.which("node"):self.skipTest("Node required for fixture")
        def msg(mid,role,**extra):return {"id":mid,"author":{"role":role},**extra}
        terminal=msg(MID,"assistant",channel="final",recipient="all",end_turn=True,
                     status="finished_successfully",content={"content_type":"text","parts":["fixture","answer"]})
        mapping={UID:{"parent":None,"message":msg(UID,"user")},
                 "intermediate":{"parent":UID,"message":msg("intermediate","assistant",channel="analysis",
                                  content={"content_type":"text","parts":["nonpublic fixture"]})},
                 MID:{"parent":"intermediate","message":terminal}}
        conv={"id":CID,"current_node":MID,"mapping":mapping}
        def run(c,mid=MID,observed=(),allow=True):
            js="const __D="+json.dumps({"cid":CID,"uid":UID,"mid":mid,"doc":123,"token":"fixture","max_chars":1000,
                "observed_mids":list(observed),"allow_current_terminal":allow})+";const fixture="+json.dumps(c)+";globalThis.location={origin:'https://chatgpt.com',pathname:'/c/'+__D.cid};globalThis.document={};globalThis.performance={timeOrigin:123};globalThis.fetch=async (url,opts)=>{if(opts.method!=='GET')throw Error('wrong method');return {ok:true,json:async()=>fixture}};Promise.resolve("+PUBLIC_FINAL_JS+").then(x=>console.log(x));"
            result=subprocess.run(["node","-e",js],capture_output=True,text=True,timeout=5,check=True)
            return json.loads(result.stdout)
        self.assertEqual(run(conv)["text"],"fixture\nanswer")
        self.assertNotIn("nonpublic fixture",json.dumps(run(conv)))
        self.assertEqual(run(conv,"other")["status"],"assistant_identity_mismatch")
        changed={**conv,"current_node":"newuser","mapping":{**mapping,
            "newuser":{"parent":MID,"message":msg("newuser","user")}}}
        self.assertEqual(run(changed)["status"],"conversation_advanced")
        private={**conv,"mapping":{**mapping,MID:{"parent":"intermediate",
                   "message":{**terminal,"channel":"analysis"}}}}
        self.assertEqual(run(private)["status"],"public_terminal_pending")
        wrong={**conv,"mapping":{**mapping,MID:{"parent":"absent","message":terminal}}}
        self.assertEqual(run(wrong)["status"],"branch_unverified")
        in_progress={**conv,"mapping":{**mapping,MID:{"parent":UID,
                     "message":{**terminal,"status":"in_progress"}}}}
        self.assertEqual(run(in_progress),{"status":"public_status_pending","mid":MID})
        for attrs,status in (
            ({"end_turn":False},"public_end_turn_pending"),
            ({"content":{"content_type":"text","parts":[""]}},"public_text_pending"),
            ({"status":"finished_partial"},"public_status_failed"),
            ({"content":{"content_type":"image","parts":[]}},"non_text_terminal")):
            c={**conv,"mapping":{**mapping,MID:{"parent":UID,"message":{**terminal,**attrs}}}}
            result=run(c)
            self.assertEqual(result["status"],status)
            self.assertNotIn("text",result)
        not_current={**conv,"current_node":"after","mapping":{**mapping,
            "after":{"parent":MID,"message":msg("after","assistant",channel="analysis")}}}
        self.assertEqual(run(not_current)["status"],"terminal_not_current")

        prior="00000000-0000-0000-0000-000000000004"
        multiple={**conv,"mapping":{**mapping,
            prior:{"parent":"intermediate","message":{**terminal,"id":prior,
                   "content":{"content_type":"text","parts":["earlier public fixture"]}}},
            MID:{"parent":prior,"message":terminal}}}
        matched=run(multiple,None,observed=(prior,MID))
        self.assertEqual(matched["status"],"matched")
        self.assertEqual(matched["text"],"fixture\nanswer")
        self.assertEqual(matched["prior_public_terminals"],1)
        self.assertNotIn("earlier public fixture",json.dumps(matched))
        self.assertEqual(run(multiple,None,allow=False)["status"],"multiple_public_terminals")
        self.assertEqual(run(multiple,prior)["status"],"assistant_identity_mismatch")
        self.assertEqual(run(multiple,None,observed=(prior,))["status"],"assistant_identity_not_observed")
        self.assertEqual(run(multiple,None)["status"],"matched")
        after={**multiple,"current_node":"after","mapping":{**multiple["mapping"],
            "after":{"parent":MID,"message":msg("after","assistant",channel="analysis")}}}
        self.assertEqual(run(after,None)["status"],"terminal_not_current")
        pending={**multiple,"mapping":{**multiple["mapping"],MID:{"parent":prior,
            "message":{**terminal,"status":"in_progress","end_turn":False}}}}
        self.assertEqual(run(pending,None)["status"],"public_status_pending")
        duplicate={**multiple,"mapping":{**multiple["mapping"],"duplicate":{
            "parent":UID,"message":terminal}}}
        self.assertEqual(run(duplicate,None)["status"],"assistant_identity_ambiguous")

    async def test_multiple_sse_ids_require_selected_identity_membership(self):
        n=failed_reader()
        d,scope,socket=self.driver(n)
        other="00000000-0000-0000-0000-000000000004"
        n.recovery_message_ids=lambda:(MID,other)
        n.recovery_message_id=lambda:None
        d._js_with_data_strict.return_value=json.dumps({"status":"matched","cid":CID,
            "uid":UID,"mid":other,"text":"fixture answer","prior_public_terminals":1})
        self.assertEqual(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10),(CID,"fixture answer"))
        self.assertEqual(d._js_with_data_strict.await_args.args[1]["observed_mids"],[MID,other])
        d._js_with_data_strict.return_value=json.dumps({"status":"matched","cid":CID,
            "uid":UID,"mid":"unexpected","text":"wrong answer","prior_public_terminals":1})
        self.assertIsNone(await recover_terminal(d,n,scope,UID,socket,time.monotonic()+10))
