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

    def test_completed_invalid_turn_preserves_only_exact_new_user_suffix(self):
        history=ConversationHistory()
        scope=("caller","normal")
        past=[{"role":"system","content":"rules"},{"role":"user","content":"task"}]
        reply={"role":"assistant","content":"previous"}
        history.remember(scope,past,reply,"chat",body={"tools":[]})
        sent=[*past,reply,{"role":"user","content":"failed input"}]
        history.remember_failed_turn(scope,sent,"chat","request1")
        self.assertEqual(history.failed_turn(scope,sent)[2],"request1")
        self.assertIsNone(history.match(scope,sent))
        self.assertIsNone(history.match(("other","normal"),[*sent,{"role":"user","content":"next"}]))
        following=[*sent,{"role":"user","content":"new instruction"}]
        self.assertEqual(history.match(scope,following),("chat",len(sent)))
        self.assertIsNone(history.catalog_reference(scope,following,history.match(scope,following),{"tools":[]}))
        self.assertIsNone(history.match(scope,[*sent,{"role":"tool","tool_call_id":"unknown","content":"data"}]))
        self.assertIsNone(history.match(scope,[*past,reply,{"role":"user","content":"different"}]))
        history.forget("chat")
        self.assertIsNone(history.match(scope,following))

    def test_persistent_history_reloads_exact_scoped_prefix_and_catalog(self):
        import tempfile,json,os
        from pathlib import Path
        cid="00000000-0000-0000-0000-000000000001"
        scope=("Bearer fixture-private-key","normal-chat")
        past=[{"role":"user","content":"fixture private prompt"}]
        reply={"role":"assistant","content":None,"tool_calls":[{"id":"call_fixture","type":"function",
                 "function":{"name":"lookup","arguments":"{}"}}]}
        following=[*past,reply,{"role":"tool","tool_call_id":"call_fixture","content":"private result"}]
        body={"model":"GPT-6.2-high","tools":[{"type":"function","function":{"name":"lookup"}}]}
        mono=[100];wall=[1000]
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            make=lambda:ConversationHistory(state_file=state,lifetime=600,clock=lambda:mono[0],wall_clock=lambda:wall[0])
            first=make()
            first.remember(scope,past,reply,cid,body=body,catalog_reuses=1)
            raw=state.read_text()
            self.assertNotIn("fixture-private-key",raw)
            self.assertNotIn("fixture private prompt",raw)
            self.assertNotIn("call_fixture",raw)
            self.assertNotIn("private result",raw)
            self.assertEqual(os.stat(state).st_mode&0o777,0o600)
            self.assertEqual(os.stat(state.parent).st_mode&0o777,0o700)
            mono[0]=5;wall[0]=1100
            second=make()
            self.assertEqual(second.secret,first.secret)
            match=second.match(scope,following)
            self.assertEqual(match,(cid,2))
            self.assertEqual(second.catalog_reference(scope,following,match,body)["reuse_count"],2)
            self.assertIsNone(second.match(("Bearer other","normal-chat"),following))
            self.assertIsNone(second.match(scope,[*past,reply,{"role":"tool","tool_call_id":"wrong","content":"private result"}]))
            mono[0]=0;wall[0]=1601
            self.assertIsNone(make().match(scope,following))

    def test_durable_reservation_blocks_interrupted_replay_and_restores_after_success(self):
        import tempfile
        from pathlib import Path
        cid="00000000-0000-0000-0000-000000000001"
        scope=("caller","normal")
        past=[{"role":"user","content":"first"}]
        reply={"role":"assistant","content":"answer"}
        following=[*past,reply,{"role":"user","content":"new"}]
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            make=lambda:ConversationHistory(state_file=state,lifetime=600)
            h=make()
            h.remember(scope,past,reply,cid)
            m=h.match(scope,following)
            self.assertTrue(h.reserve(scope,following,m,cid,"request_fixture"))
            h=make()
            self.assertEqual(h.blocked(scope,following,m)[2],"request_fixture")
            changed=[*past,reply,{"role":"user","content":"changed"}]
            self.assertIsNotNone(h.blocked(scope,changed,h.match(scope,changed)))
            self.assertIsNone(h.blocked(("other","normal"),following))
            h.resolve_reservation(scope,following,retain=True,uncertain_cid=cid)
            self.assertIsNotNone(make().blocked(scope,following,m))
            # Known completion commits the new prefix and releases the reservation.
            h.forget(cid)
            reply2={"role":"assistant","content":"second answer"}
            h.remember(scope,following,reply2,cid)
            h.resolve_reservation(scope,following)
            h=make()
            next_turn=[*following,reply2,{"role":"user","content":"third"}]
            self.assertEqual(h.match(scope,next_turn),(cid,len(following)+1))
            self.assertIsNone(h.blocked(scope,next_turn,h.match(scope,next_turn)))
            self.assertIsNone(h.match(scope,following))

    def test_completed_invalid_prefix_and_invalidation_persist(self):
        import tempfile
        from pathlib import Path
        cid="00000000-0000-0000-0000-000000000001"
        scope=("caller","normal")
        sent=[{"role":"user","content":"failed input"}]
        next_turn=[*sent,{"role":"user","content":"next"}]
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            h=ConversationHistory(state_file=state)
            h.remember_failed_turn(scope,sent,cid,"request_fixture")
            h=ConversationHistory(state_file=state)
            self.assertEqual(h.failed_turn(scope,sent)[2],"request_fixture")
            self.assertEqual(h.match(scope,next_turn),(cid,1))
            h.forget(cid)
            self.assertIsNone(ConversationHistory(state_file=state).match(scope,next_turn))

    def test_corrupt_state_not_silently_overwritten(self):
        import tempfile,os
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"affinity.json"
            state.write_text("invalid")
            os.chmod(state,0o600)
            h=ConversationHistory(state_file=state)
            self.assertFalse(h.store.usable)
            self.assertFalse(h.reserve(("caller","normal"),[{"role":"user","content":"first"}],None,None,"r"))
            self.assertEqual(state.read_text(),"invalid")
