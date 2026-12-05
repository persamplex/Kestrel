import unittest
from response_benchmark import correct, wrapped_correct, plain_correct, read_stream, TASKS
class ResponseBenchmarkTests(unittest.TestCase):
    def test_exact_values_and_types(self):
        expected=TASKS["arithmetic"]["expected"]
        self.assertTrue(correct('{"hex":"FF","product":391}',expected))
        self.assertFalse(correct('{"hex":"FF","product":391.0}',expected))
        self.assertFalse(correct('{"hex":"FF","product":391,"extra":1}',expected))
    def test_role_frame_not_content(self):
        rows=[b'data: {"choices":[{"delta":{"role":"assistant"}}]}',b'data: {"choices":[{"delta":{"content":" "}}]}',b'data: {"choices":[{"delta":{"content":"PONG"}}]}',b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',b'data: [DONE]']
        self.assertEqual(read_stream(rows,lambda:12),(" PONG",12,"stop",True,False,2))
    def test_incomplete_stream(self):
        self.assertEqual(read_stream([b'data: {"choices":[{"delta":{"content":"PONG"}}]}'],lambda:1),("PONG",1,None,False,False,1))
    def test_error_stream(self):
        self.assertEqual(read_stream([b'data: {"error":{"message":"fixture"}}',b'data: [DONE]'],lambda:1),("",None,None,True,True,0))
    def test_ui_wrapper_diagnostic_only(self):
        text='<escape>{"product":391,"hex":"FF"}</escape>'
        expected=TASKS["arithmetic"]["expected"]
        self.assertFalse(correct(text,expected))
        self.assertTrue(wrapped_correct(text,expected))
    def test_plain_preserves_exact_values(self):
        exp=TASKS["arithmetic"]["expected"]
        self.assertTrue(plain_correct("product=391; hex=FF",exp))
        self.assertFalse(plain_correct("product=391; hex=FF; extra=1",exp))
        self.assertFalse(plain_correct("product=391; product=391; hex=FF",exp))
