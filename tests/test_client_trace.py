import json
import unittest
from deploy.client_trace import HTTPStream,Flow,Capture

RID="a"*32
HEADER=("HTTP/1.1 200 OK\r\nX-Request-ID: "+RID+"\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n").encode()

def event(obj):
    return b"data: "+(obj if isinstance(obj,bytes) else json.dumps(obj).encode())+b"\n\n"

def chunk(data):
    return format(len(data),"x").encode()+b"\r\n"+data+b"\r\n"

class ClientTraceTests(unittest.TestCase):
    def setUp(self):
        self.rows=[]
        self.emit=lambda event,**d:self.rows.append((event,d))

    def test_fragmented_headers_and_content_frames(self):
        stream=HTTPStream(self.emit)
        content=event({"choices":[{"delta":{"content":"private fixture"}}]})
        first=HEADER+chunk(content[:17])
        second=chunk(content[17:])+chunk(event(b"[DONE]"))+b"0\r\n\r\n"
        for b in first:stream.feed(bytes([b]),10)
        self.assertEqual([x[0] for x in self.rows],["headers"])
        for b in second:stream.feed(bytes([b]),20)
        self.assertEqual([x[0] for x in self.rows],["headers","frame","done"])
        self.assertEqual(self.rows[1][1]["chars"],15)
        self.assertEqual(self.rows[1][1]["arrival_ns"],20)
        self.assertEqual(self.rows[2][1]["content_frames"],1)
        self.assertNotIn("private fixture",json.dumps(self.rows))

    def test_tools_and_error_are_not_text(self):
        s=HTTPStream(self.emit)
        s.feed(HEADER+chunk(event({"choices":[{"delta":{"tool_calls":[{"function":{"name":"private_tool","arguments":"private_args"}}]}}]}))
               +chunk(event({"error":{"message":"private_error"}}))+b"0\r\n\r\n",11)
        self.assertEqual([r[1].get("kind") for r in self.rows],[None,"tools","error"])
        self.assertNotIn("private",json.dumps(self.rows))

    def test_tcp_reassembly_out_of_order_and_retransmit(self):
        data=HEADER+chunk(event({"choices":[{"delta":{"content":"hello"}}]}))+chunk(event(b"[DONE]"))+b"0\r\n\r\n"
        f=Flow(500,self.emit)
        f.feed(500,data[:20],10)
        f.feed(550,data[50:],11)
        f.feed(500,data[:20],12)
        f.feed(520,data[20:50],13)
        self.assertEqual([r[0] for r in self.rows],["headers","frame","done"])
        self.assertEqual(self.rows[1][1]["chars"],5)
        self.assertEqual(self.rows[1][1]["arrival_ns"],13)

    def test_keepalive_second_response(self):
        s=HTTPStream(self.emit)
        wire=HEADER+chunk(event(b"[DONE]"))+b"0\r\n\r\n"
        s.feed(wire+wire.replace(RID.encode(),b"b"*32),11)
        self.assertEqual([r[1]["request_id"] for r in self.rows],[RID,RID,"b"*32,"b"*32])

    def test_non_sse_response_ignored(self):
        s=HTTPStream(self.emit)
        s.feed(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"+HEADER+chunk(event(b"[DONE]"))+b"0\r\n\r\n",11)
        self.assertEqual([r[0] for r in self.rows],["headers","done"])

    def test_responses_api_frames_are_classified(self):
        stream=HTTPStream(self.emit)
        frames=[
            {"type":"response.output_text.delta","delta":"سلام"},
            {"type":"response.function_call_arguments.delta","delta":"private arguments"},
            {"type":"response.output_text.done","text":"سلام"},
            {"type":"response.completed","response":{"private":"value"}},
        ]
        stream.feed(HEADER+b"".join(chunk(event(x)) for x in frames)+b"0\r\n\r\n",11)
        self.assertEqual([x[1].get("kind") for x in self.rows],[None,"content","tools","metadata","finish",None])
        self.assertEqual(self.rows[1][1]["chars"],4)
        self.assertEqual(self.rows[-1][1]["content_frames"],1)
        self.assertEqual(self.rows[-1][0],"done")
        self.assertNotIn("private",json.dumps(self.rows))
