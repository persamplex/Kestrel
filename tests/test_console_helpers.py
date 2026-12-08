import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.console_helpers import send_report
from chatgpt_web2api.model_modes import UI, ModelPickerUnavailable
from chatgpt_web2api.api_errors import error_response
from chatgpt_web2api.network_reply import NetworkReplyError

def reply(**changes):
    getter={"success":True,"model":"gpt-6.2","effort":"none","durationMs":95,"under500ms":True}
    value={**getter,"samePage":True,"operation":"get","getter":getter,"getterMs":100}
    value.update(changes)
    return {"result":{"result":{"value":value}}}

class ConsoleHelperTests(unittest.IsolatedAsyncioTestCase):
    def driver(self, result):
        d=MagicMock()
        d.target_id="fixture-tab"
        d.is_connected=True
        d._cdp=AsyncMock(return_value=result)
        return d

    async def test_effort_only_exact_mapping(self):
        for effort, observed, command in (("instant","none","None"),("medium","medium","Medium"),("high","high","High")):
            d=self.driver(reply(effort=observed,operation="set"))
            with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
                await UI(d).set_effort(effort)
            args, kw=d._cdp.call_args
            expr=args[1]["expression"]
            self.assertIn('window.setChatGPTModel("'+command+'")',expr)
            self.assertIn("await window.getChatGPTModel()",expr)
            self.assertNotIn('window.setChatGPTModel("gpt-6.2"',expr)
            self.assertIn("if(g.effort===targetEffort)return result(g,'get')",expr)
            self.assertFalse(kw["_retry"])
            d._cdp.assert_awaited_once()

    async def test_getter_only_and_duration_logs(self):
        d=self.driver(reply())
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)), patch("chatgpt_web2api.console_helpers.audit_event") as audit:
            await UI(d).set_effort("instant")
        report=audit.call_args.kwargs
        self.assertTrue(report["fast_probe"])
        self.assertEqual(report["operation"],"get")
        self.assertTrue(report["under500ms"])
        self.assertEqual(report["getter_duration_ms"],95)
        self.assertEqual(report["status"],"verified")

    async def test_slow_verified_setter_is_valid_but_misses_target(self):
        setter={"success":True,"model":"gpt-6.2","effort":"high","durationMs":620,"under500ms":False}
        d=self.driver(reply(**setter,operation="set",setter=setter,setterMs=630))
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)), patch("chatgpt_web2api.console_helpers.audit_event") as audit:
            await UI(d).set_effort("high")
        report=audit.call_args.kwargs
        self.assertEqual(report["status"],"verified")
        self.assertFalse(report["under500ms"])
        self.assertFalse(report["fast_probe"])
        self.assertEqual(report["setter_duration_ms"],620)

    async def test_rejects_mismatch_busy_cleanup_and_js(self):
        for result,code in (
            (reply(model="gpt-6"),"VERIFICATION_FAILED"),
            (reply(effort="high"),"VERIFICATION_FAILED"),
            (reply(samePage=False),"VERIFICATION_FAILED"),
            (reply(cleanupWarning=True),"VERIFICATION_FAILED"),
            (reply(getter={"success":True,"model":"gpt-6","effort":"none"}),"VERIFICATION_FAILED"),
            (reply(success=False,code="BUSY",error="private prompt"),"BUSY"),
            (reply(success=False,code="EFFORT_UNVERIFIED"),"EFFORT_UNVERIFIED"),
            ({"result":{"exceptionDetails":{"text":"private prompt"}}},"JAVASCRIPT_EXCEPTION")):
            d=self.driver(result)
            with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
                with self.assertRaises(ModelPickerUnavailable) as ctx:
                    await UI(d).set_effort("instant")
            self.assertEqual(ctx.exception.helper_code,code)
            obj=json.loads(error_response(ctx.exception).text)["error"]
            self.assertEqual(obj["helper_code"],code)
            self.assertFalse(obj["message_submitted"])
            self.assertNotIn("private prompt",str(obj))
            d._cdp.assert_awaited_once()

    async def test_missing_and_timeout_no_retry(self):
        d=self.driver(reply())
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=False)):
            with self.assertRaises(ModelPickerUnavailable) as ctx:
                await UI(d).set_effort("instant")
        self.assertEqual(ctx.exception.helper_code,"HELPER_NOT_READY")
        d._cdp.assert_not_awaited()
        d._cdp.side_effect=TimeoutError()
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
            with self.assertRaises(ModelPickerUnavailable) as ctx:
                await UI(d).set_effort("instant")
        self.assertEqual(error_response(ctx.exception).status,504)
        d._cdp.assert_awaited_once()

    async def test_cached_effort_requires_live_picker_and_same_document(self):
        import shutil,subprocess
        from types import SimpleNamespace
        if not shutil.which("node"):self.skipTest("Node required for JS fixture")
        d=self.driver(reply(effort="high"))
        d.has_owned_target=True
        d._foreground_lease=SimpleNamespace(released=False)
        captured=[]
        async def cdp(method,params,**kwargs):
            captured.append(params["expression"])
            return reply(effort="high")
        d._cdp.side_effect=cdp
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
            await UI(d).set_effort("high")
            await UI(d).set_effort("high")
        self.assertEqual(len(captured),2)
        script=r"""
let gets=0;
global.location={origin:'https://chatgpt.com',pathname:'/c/fixture'};
let expanded='false',label='High',mutated=false;
const node={isConnected:true,getClientRects:()=>[{}],closest:()=>null,matches:()=>false,
 getAttribute:k=>k==='aria-expanded'?expanded:null,get innerText(){return label;}};
global.document={hasFocus:()=>true,querySelectorAll:()=>[node]};
global.getComputedStyle=()=>({visibility:'visible'});
global.MutationObserver=class{constructor(cb){this.cb=cb;}observe(){}disconnect(){}takeRecords(){return mutated?[{}]:[];}};
global.window={getChatGPTModel:async()=>{gets++;return {success:true,model:'gpt-6.2',effort:'high'};},
 setChatGPTModel:async()=>{throw Error('setter not required');}};
const results=[];
(async()=>{
const run=async()=>await (EXPRESSION);
results.push((await run()).operation);
results.push((await run()).operation);
mutated=true;results.push((await run()).operation);mutated=false;
location.pathname='/c/different';results.push((await run()).operation);
expanded='true';results.push((await run()).operation);
expanded='false';label='Medium';results.push((await run()).operation);
console.log(JSON.stringify({results,gets}));
})().catch(e=>{console.error(e);process.exit(1);});
"""
        result=subprocess.run(["node","-e",script.replace("EXPRESSION",captured[0],1)],capture_output=True,text=True,timeout=5,check=True)
        obj=json.loads(result.stdout)
        self.assertEqual(obj["results"],["get","dom_cached","get","get","get","get"])
        self.assertEqual(obj["gets"],5)
        # Python does not accept a fabricated cache result for an unowned tab.
        cache_result={"result":{"result":{"value":{"success":True,"model":"gpt-6.2","effort":"high",
            "operation":"dom_cached","samePage":True,"cacheVerified":True}}}}
        d2=self.driver(cache_result)
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
            with self.assertRaises(ModelPickerUnavailable):
                await UI(d2).set_effort("high")

    def test_v8_error_details_redacted(self):
        report=send_report({"success":False,"status":"failed","code":"DRAFT_EXISTS","stage":"checking_draft","sent":False,"error":"private text","logs":["secret"]})
        self.assertEqual(report,{"status":"failed","helper_code":"DRAFT_EXISTS","helper_stage":"checking_draft","success":False,"sent":False})
        exc=NetworkReplyError("message_identity_unverified:send_helper_failed")
        exc.helper_report=report
        error=json.loads(error_response(exc).text)["error"]
        self.assertEqual(error["code"],"send_message_failed")
        self.assertEqual(error["helper_code"],"DRAFT_EXISTS")
        self.assertFalse(error["helper_sent"])
        self.assertNotIn("private text",str(error))

    def test_v8_early_failure_and_uncertain(self):
        self.assertEqual(send_report({"success":False,"code":"BUSY"})["status"],"failed")
        self.assertIsNone(send_report({"status":"clicked_unconfirmed","sent":None})["sent"])
        self.assertEqual(send_report(None),{"status":"unknown"})

    async def test_effort_guard_browser_expression(self):
        import shutil,subprocess
        if not shutil.which("node"):self.skipTest("Node required for JS fixture")
        cases=[
            ("fast",["none"],["medium"],True,None,1,1),
            ("already_applied",["none","medium"],["timeout"],True,"already_applied",2,1),
            ("retry_verified",["none","none"],["timeout","medium"],True,"retry_verified",2,2),
            ("retry_timeout",["none","none"],["timeout","timeout"],False,"retry_failed",2,2),
            ("wrong_model",["none","wrong_model"],["timeout"],False,"recheck_failed",2,1),
            ("busy_getter",["none","busy"],["timeout"],False,"recheck_failed",2,1),
            ("changed_page",["none"],["timeout"],False,None,1,1),
            ("not_ready",["none"],["timeout"],False,"not_ready",1,1),
            ("cleanup_warning",["none"],["cleanup"],False,None,1,1),
            ("non_timeout",["none"],["busy"],False,None,1,1),
            ("disabled",["none"],["timeout"],False,None,1,1),
            ("getter_fast",["medium"],[],True,None,1,0),
        ]
        for name,gets,sets,ok,outcome,ng,ns in cases:
            with self.subTest(name=name):
                d=self.driver(reply());observed={}
                async def cdp(method,params,**kwargs):
                    self.assertFalse(kwargs["_retry"])
                    cfg=json.dumps(dict(gets=gets,sets=sets,name=name))
                    js=r"""
const cfg=CONFIG;
let gc=0,sc=0;
global.location={origin:'https://chatgpt.com',pathname:'/c/fixture'};
global.getComputedStyle=e=>({visibility:'visible'});
const editor={isContentEditable:true,tagName:'DIV',getClientRects:()=>[{}],matches:()=>false};
global.document={hasFocus:()=>cfg.name!=='not_ready',querySelector:()=>null,
 querySelectorAll:s=>s.includes('auth/login')?[]:[editor]};
function value(v){
 if(v==='timeout')return {success:false,model:'gpt-6.2',effort:'none',code:'TIMEOUT',error:'TIMEOUT'};
 if(v==='busy')return {success:false,code:'BUSY',error:'BUSY'};
 if(v==='cleanup')return {success:false,code:'TIMEOUT',cleanupWarning:true};
 return {success:true,model:v==='wrong_model'?'gpt-6':'gpt-6.2',effort:v==='wrong_model'?'none':v,durationMs:100,under500ms:true};
}
global.window={getChatGPTModel:async()=>value(cfg.gets[gc++]),
 setChatGPTModel:async(...a)=>{if(a.length!==1||a[0]!=='Medium')throw Error('setter contract');const v=value(cfg.sets[sc++]);if(cfg.name==='changed_page')location.pathname='/c/changed';return v;}};
(async()=>{let result=await (EXPRESSION);console.log(JSON.stringify({result,gc,sc}));})().catch(e=>{console.error(e);process.exit(1)});
"""
                    js=js.replace("CONFIG",cfg,1).replace("EXPRESSION",params["expression"],1)
                    out=subprocess.run(["node","-e",js],capture_output=True,text=True,timeout=5,check=True)
                    data=json.loads(out.stdout);observed.update(data)
                    return {"result":{"result":{"value":data["result"]}}}
                d._cdp.side_effect=cdp
                with patch.dict("os.environ",{"KESTREL_EFFORT_GUARD":"0" if name=="disabled" else "1"}),patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)),patch("chatgpt_web2api.console_helpers.audit_event") as audit:
                    if ok:await UI(d).set_effort("medium")
                    else:
                        with self.assertRaises(ModelPickerUnavailable):await UI(d).set_effort("medium")
                self.assertEqual((observed["gc"],observed["sc"]),(ng,ns))
                self.assertEqual(observed["result"].get("guardOutcome"),outcome)
                self.assertEqual(audit.call_args.kwargs.get("effort_guard"),outcome)
                d._cdp.assert_awaited_once()

    async def test_effort_guard_transport_replaced(self):
        d=self.driver(reply())
        async def change(*a,**kw):
            d._ws=object()
            return reply()
        d._cdp.side_effect=change
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
            with self.assertRaises(ModelPickerUnavailable) as ctx:await UI(d).set_effort("instant")
        self.assertEqual(ctx.exception.helper_code,"TARGET_CHANGED")
        d._cdp.assert_awaited_once()

    async def test_effort_guard_unverified_recovery(self):
        d=self.driver(reply(effort="medium",operation="set",guardOutcome="already_applied"))
        with patch("chatgpt_web2api.console_helpers.wait_dom",new=AsyncMock(return_value=True)):
            with self.assertRaises(ModelPickerUnavailable):await UI(d).set_effort("medium")
        d._cdp.assert_awaited_once()
