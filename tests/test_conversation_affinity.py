import unittest

from chatgpt_web2api.conversation_affinity import ConversationHistory


class HistoryTests(unittest.TestCase):
    def test_exact_identity_order_and_expiry(self):
        now = [0]
        history = ConversationHistory(clock=lambda: now[0])
        scope = ("caller", "model")
        past = [{"role": "system", "content": "rules"}, {"role": "user", "content": "first"}]
        reply = {"role": "assistant", "content": "answer"}
        following = [*past, reply, {"role": "user", "content": "next"}]
        history.remember(scope, past, reply, "chat")
        self.assertEqual(history.match(scope, following), ("chat", 3))
        self.assertIsNone(history.match(("other", "model"), following))
        self.assertIsNone(history.match(("caller", "other"), following))
        self.assertIsNone(history.match(scope, [past[1], past[0], *following[2:]]))
        history.remember(scope, past, reply, "another-chat")
        self.assertIsNone(history.match(scope, following))
        now[0] = 3601
        history.remember(scope, past, reply, "chat")
        self.assertEqual(history.match(scope, following), ("chat", 3))
        now[0] = 7202
        self.assertIsNone(history.match(scope, following))


    def test_context_prism_only_same_verified_catalog(self):
        history = ConversationHistory()
        scope = ("caller", "normal")
        past = [{"role":"user","content":"first"}]
        reply = {"role":"assistant","content":"answer"}
        following = [*past, reply, {"role":"user","content":"next"}]
        body = {"model":"GPT-6.2-instant","tools":[{"type":"function","function":{"name":"lookup","description":"original"}}]}
        history.remember(scope,past,reply,"chat",body=body)
        match = history.match(scope,following)
        reference = history.catalog_reference(scope,following,match,body)
        self.assertEqual(reference["names"],["lookup"])
        self.assertEqual(reference["reuse_count"],1)
        changed = {**body,"tools":[{"type":"function","function":{"name":"lookup","description":"changed"}}]}
        self.assertIsNone(history.catalog_reference(scope,following,match,changed))
        self.assertIsNone(history.catalog_reference(("other","normal"),following,match,body))
        self.assertIsNone(history.catalog_reference(scope,following,match,{**body,"model":"GPT-6.2-medium"}))
        history.remember(scope,past,reply,"chat",body=body,catalog_reuses=2)
        self.assertIsNone(history.catalog_reference(scope,following,match,body))
        history.forget("chat")
        self.assertIsNone(history.catalog_reference(scope,following,match,body))

    def test_post_tool_catalog_extension_is_bounded_and_scoped(self):
        from unittest.mock import patch
        history=ConversationHistory()
        scope=("caller","normal")
        past=[{"role":"user","content":"first"}]
        calls=[{"id":i,"type":"function","function":{"name":"lookup","arguments":"{}"}} for i in ("call_a","call_b")]
        reply={"role":"assistant","content":None,"tool_calls":calls}
        results=[{"role":"tool","tool_call_id":c["id"],"content":"result"} for c in calls]
        following=[*past,reply,*results]
        body={"model":"GPT-6.2-instant","tools":[{"type":"function","function":{"name":"lookup","description":"original"}}]}
        history.remember(scope,past,reply,"chat",body=body,catalog_reuses=2)
        match=history.match(scope,following)
        reference=history.catalog_reference(scope,following,match,body)
        self.assertEqual(reference["reuse_count"],3)
        self.assertTrue(reference["refresh_deferred_for_tool_result"])
        self.assertIsNone(history.match(scope,following[:-1]))
        self.assertIsNone(history.match(scope,[*following[:-1],results[0]]))
        self.assertIsNone(history.catalog_reference(scope,following,match,{**body,"model":"GPT-6.2-medium"}))
        mixed=[*following,{"role":"user","content":"new task"}]
        self.assertIsNone(history.catalog_reference(scope,mixed,history.match(scope,mixed),body))
        with patch.dict("os.environ",{"KESTREL_POST_TOOL_GUARD":"0"}):
            self.assertIsNone(history.catalog_reference(scope,following,match,body))
        history.remember(scope,past,reply,"chat",body=body,catalog_reuses=3)
        self.assertIsNone(history.catalog_reference(scope,following,match,body))
