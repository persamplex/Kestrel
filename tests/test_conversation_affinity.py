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
