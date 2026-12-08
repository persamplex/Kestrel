import asyncio
import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import MagicMock,patch
from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.literal_composer import FENCE,match_post,wrap_expression
from chatgpt_web2api.identity_listener import IdentityListener,hash_sent_text


class LiteralComposerTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_warmup_does_not_inherit_literal_transport(self):
        from types import SimpleNamespace
        from chatgpt_web2api.api_server import APIServer
        from chatgpt_web2api.config import Config
        from chatgpt_web2api.cdp_driver import StreamChunk
        calls=[]
        async def send(text,**kwargs):
            calls.append((text,kwargs["literal"]))
            yield StreamChunk(delta="READY")
            yield StreamChunk(delta="",finish_reason="stop")
        worker=SimpleNamespace(_driver=SimpleNamespace(send_and_stream=send),_config=Config())
        with patch.dict(os.environ,{"KESTREL_LITERAL_COMPOSER":"1"}):
            self.assertEqual(await APIServer._bridge_collect(worker,"warmup fixture","gpt-6.2",90),"READY")
            self.assertEqual(await APIServer._bridge_collect(worker,'{"content":"fixture"}',"gpt-6.2",90,literal=True),"READY")
        self.assertEqual(calls,[("warmup fixture",False),('{"content":"fixture"}',True)])

    def test_experimental_character_cap_includes_wrapper_and_counts_unicode(self):
        env={"KESTREL_LITERAL_MAX_CHARS":"200000"}
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(bridge.literal_char_budget(),200000)
            self.assertEqual(bridge.prompt_budget_bytes(),150000)
            text="س"*199992
            self.assertGreater(len(text.encode()),200000)
            bridge.check_prompt_budget(text,literal=True)
            with self.assertRaises(bridge.PromptTooLarge) as ctx:
                bridge.check_prompt_budget(text+"a",literal=True)
            self.assertEqual((ctx.exception.size,ctx.exception.budget,ctx.exception.unit),(200001,200000,"chars"))
            from chatgpt_web2api.api_errors import error_response
            err=json.loads(error_response(ctx.exception).text)["error"]
            self.assertEqual(err["budget_chars"],200000)
            self.assertEqual(err["prompt_chars"],200001)
            self.assertEqual(err["budget_unit"],"chars")
            self.assertNotIn("budget_bytes",err)
            with self.assertRaises(bridge.PromptTooLarge):
                bridge.check_prompt_budget("a"*150001)
            with patch.dict(os.environ,{"KESTREL_PROMPT_MAX_BYTES":"160000"}):
                with self.assertRaises(bridge.PromptTooLarge) as override:
                    bridge.check_prompt_budget(text,literal=True)
                self.assertEqual(override.exception.unit,"bytes")

    def test_compact_large_prompt_and_budget(self):
        value={"protocol":"kestrel-json-v1","request":{"messages":[{"role":"user","content":('سلام [link] (file) **bold** "quoted" \\path '+chr(96)*3)*2000}]}}
        expected=json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":"150000"}):
            raw=bridge.encode_prompt(value,literal=True)
            self.assertEqual(raw,expected)
            bridge.check_prompt_budget(raw,literal=True)
            self.assertEqual(bridge.strict_loads(raw),value)
            self.assertLess(len(raw.encode()),len(bridge.encode_prompt(value).encode()))
        with patch.dict(os.environ,{"KESTREL_PROMPT_MAX_BYTES":str(len(raw.encode())+7)}):
            with self.assertRaises(bridge.PromptTooLarge):bridge.check_prompt_budget(raw,literal=True)

    async def test_real_listener_exact_fence_and_no_fallback(self):
        expected='{"protocol":"kestrel-json-v1","request":{"content":"fixture"}}'
        wrapped=FENCE+"\n"+expected+"\n"+FENCE
        for parts,ok in (([wrapped],True),([expected],True),([wrapped.replace("fixture","changed")],False),
                         ([wrapped+" "],True),(["\n"+wrapped+"\n"],True),
                         ([wrapped.replace("\n","\r\n")],True),([wrapped+" "*17],False),
                         ([wrapped+"x"],False),([wrapped.replace("fixture","fi xture")],False),
                         ([chr(96)+wrapped+chr(96)],True),
                         ([chr(96)+wrapped],False),([wrapped+chr(96)],False),
                         ([wrapped,{}],False),([expected[:10],expected[10:]],False)):
            with self.subTest(ok=ok,parts=len(parts)),patch.dict(os.environ,{"KESTREL_INPUT_GUARD":"audit"}):
                listener=IdentityListener(MagicMock())
                scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text(expected),expected_text=expected,conversation_id=None,target_id="tab")
                scope.literal_composer=True
                uid="00000000-0000-0000-0000-000000000001"
                payload={"action":"next","messages":[{"id":uid,"author":{"role":"user"},"content":{"parts":parts}}]}
                listener._on_request_will_be_sent({"params":{"requestId":"wire","request":{"url":"https://chatgpt.com/backend-api/f/conversation","method":"POST","postData":json.dumps(payload)}}})
                listener._on_response_received({"params":{"requestId":"wire","response":{"status":200}}})
                await asyncio.sleep(0)
                self.assertEqual(await listener.wait_for_captured_uuid(timeout=.1),uid if ok else None)
                if not ok:self.assertEqual(scope.capture_reason,"input_guard_literal_mismatch")
                scope.close()

    def test_bounded_exterior_whitespace_and_redacted_diagnostics(self):
        from chatgpt_web2api.literal_composer import post_diagnostics
        expected='{"content":"private fixture"}'
        wrapped=FENCE+"\n"+expected+"\n"+FENCE
        for actual in ("\n"+wrapped+"\n", wrapped.replace("\n","\r\n"), FENCE+"\n\n"+expected+"\n\n"+FENCE):
            self.assertEqual(match_post(expected,actual,[actual]),"code_fence_whitespace_exact")
            d=post_diagnostics(expected,actual)
            self.assertTrue(d["literal_inner_exact"])
            self.assertEqual(d["literal_wrapper_delta"],2)
            self.assertNotIn("private",json.dumps(d))
        for actual in (wrapped.replace("private fixture","private  fixture"),"prose"+wrapped,
                       wrapped+"\u200b",wrapped+"\n"*17,wrapped+wrapped,wrapped.replace(FENCE,FENCE+chr(96),1)):
            self.assertIsNone(match_post(expected,actual,[actual]))
        changed=wrapped.replace("fixture","changed")
        self.assertFalse(post_diagnostics(expected,changed)["literal_inner_exact"])
        self.assertIsNone(match_post(expected,wrapped,[wrapped,{}]))

    def test_variable_symmetric_fences_with_nested_markdown(self):
        from chatgpt_web2api.literal_composer import post_diagnostics,MAX_FENCE_LENGTH
        expected=json.dumps({"content":"nested "+chr(96)*3+" fixture "+chr(96)*5})
        for n in (4,5,6,12,MAX_FENCE_LENGTH):
            f=chr(96)*n
            wire=f+"\n"+expected+"\n"+f
            self.assertEqual(match_post(expected,wire,[wire]),"code_fence_variable_exact")
            spaced="\n"+wire+"\n"
            self.assertEqual(match_post(expected,spaced,[spaced]),"code_fence_variable_whitespace_exact")
            self.assertEqual(post_diagnostics(expected,wire)["literal_open_backticks"],n)
            self.assertEqual(post_diagnostics(expected,wire)["literal_close_backticks"],n)
            for bad in (wire+chr(96),chr(96)+wire,wire+" "*17,wire.replace("fixture","changed"),wire+"prose"):
                self.assertIsNone(match_post(expected,bad,[bad]))
        f=chr(96)*(MAX_FENCE_LENGTH+1)
        wire=f+"\n"+expected+"\n"+f
        self.assertIsNone(match_post(expected,wire,[wire]))

    def test_js_literal_paste_and_guard(self):
        if not shutil.which("node"):self.skipTest("Node required")
        expected='{"content":"<script> EXPECTED_ARG SEND_EXPRESSION LIMIT \\\\ [x]"}'
        script=r"""
const cfg=CONFIG,expected=VALUE;
let paste=0,insert=0,draft=0,send=0,code=null;
global.location={origin:'https://chatgpt.com',href:'https://chatgpt.com/c/fixture'};
global.window={sendMessage:async(v,opts)=>{if(v!==expected)throw Error('wrong text');if(opts.send===false){draft++;if(cfg.drift)location.href+='x';return {success:true,verified:!cfg.unverified,status:'draft_ready',sent:false};}send++;return {status:'clicked_unconfirmed',sent:null};}};
global.getComputedStyle=()=>({visibility:'visible'});
global.DataTransfer=class{setData(k,v){this[k]=v}};
global.ClipboardEvent=class{constructor(t,options){Object.assign(this,options);}};
const e={isContentEditable:true,innerText:cfg.draft?'private':'',textContent:cfg.draft?'private':'',children:[],
 getClientRects:()=>[1],closest:()=>null,matches:()=>false,querySelector:s=>s==='pre>code'?code:null,
 querySelectorAll:s=>code?[code]:[],focus(){document.activeElement=e;},
 dispatchEvent(ev){paste++;if(ev.clipboardData['text/plain']!==expected.slice(0,1))throw Error('wrong seed');if(!cfg.noCode){code={textContent:expected.slice(0,1),contains:n=>n===code};e.children=[{}];e.firstElementChild={matches:s=>s==='pre'};e.innerText=e.textContent=code.textContent;}}

};
const selection={rangeCount:0,anchorNode:null,isCollapsed:true,removeAllRanges(){this.rangeCount=0;},addRange(r){this.rangeCount=1;this.anchorNode=cfg.selectionFail?null:r.node;}};
window.getSelection=()=>selection;
global.document={hasFocus:()=>true,visibilityState:'visible',querySelector:()=>null,querySelectorAll:s=>s==='input[type=file]'?[]:cfg.multi?[e,e]:[e],
 createRange(){return {selectNodeContents(n){this.node=n;},collapse(){}};},
 execCommand(cmd,ui,v){insert++;if(cmd!=='insertText'||v!==expected.slice(1))throw Error('wrong insertion');if(!cfg.insertFail){code.textContent+=v;e.innerText=e.textContent=code.textContent;}return !cfg.insertFail;},

 addEventListener(){},removeEventListener(){},createElement(tag){return {textContent:'',append(child){this.child=child;},get outerHTML(){return '<pre><code>'+this.child?.textContent+'</code></pre>'}}}};
(async()=>{const result=await (EXPR);console.log(JSON.stringify({result,paste,insert,draft,send}));})().catch(e=>{console.error(e);process.exit(1)});
"""
        expr=wrap_expression("expected",5000,"window.sendMessage(expected,{send:true,timeout:guardRemaining,replaceDraft:false})")
        for cfg,pastes,drafts,sends in (({},1,1,1),({"draft":True},0,0,0),({"multi":True},0,0,0),
                                        ({"noCode":True},1,0,0),({"unverified":True},1,1,0),({"drift":True},1,1,0),
                                        ({"selectionFail":True},1,0,0),({"insertFail":True},1,0,0)):
            with self.subTest(cfg=cfg):
                js=script.replace("EXPR",expr,1).replace("CONFIG",json.dumps(cfg),1).replace("VALUE",json.dumps(expected),1)
                res=subprocess.run(["node","-e",js],capture_output=True,text=True,timeout=5,check=True)
                out=json.loads(res.stdout)
                self.assertEqual((out["paste"],out["draft"],out["send"]),(pastes,drafts,sends))
                self.assertEqual(out["result"]["literalDraftVerified"],bool(sends))
                self.assertEqual(out["insert"],int(bool(pastes and not cfg.get("noCode") and not cfg.get("selectionFail"))))
                if cfg.get("insertFail"):self.assertEqual(out["result"]["literalPhase"],"insert")
                if cfg.get("selectionFail"):self.assertEqual(out["result"]["code"],"LITERAL_COMPOSER_SELECTION_FAILED")
                if cfg.get("multi"):self.assertEqual(out["result"]["code"],"LITERAL_COMPOSER_MULTIPLE_EDITORS")
                if cfg.get("draft"):self.assertEqual(out["result"]["code"],"LITERAL_COMPOSER_DRAFT_EXISTS")
