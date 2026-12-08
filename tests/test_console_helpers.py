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
