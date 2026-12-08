"""Passive HTTP/SSE metadata trace at a selected client container ingress.

Only server-to-client packets are selected. Packet contents are transient in
memory; never log headers, bodies, credentials, text, tool names or arguments.
This measures network arrival, not an application's read or UI render.
"""
import argparse
import json
import re
import struct
import subprocess
import sys
import time

MAX_BUFFER=8*1024*1024
MAX_HEADER=64*1024
MAX_FLOWS=32
REQUEST_ID=re.compile(r"^[0-9a-f]{32}$")
HTTP_START=re.compile(br"^HTTP/1\.[01] [0-9]{3} ")
MAX_GAP=256*1024


def log(event, **fields):
    print("CLIENT_TRACE "+json.dumps({"event":event,**fields},separators=(",",":")),flush=True)


class HTTPStream:
    def __init__(self, emit=log):
        self.emit=emit
        self.buf=bytearray()
        self.sse=bytearray()
        self.request_id=None
        self.mode="headers"
        self.remaining=0
        self.frames=0
        self.content_frames=0
        self.is_sse=False

    def event(self,data,ts):
        if not self.request_id:
            return
        if data==b"[DONE]":
            self.emit("done",request_id=self.request_id,arrival_ns=ts,
                      content_frames=self.content_frames,frames=self.frames)
            return
        try:
            frame=json.loads(data)
            if not isinstance(frame,dict):return
            choices=frame.get("choices") or []
            choice=choices[0] if choices and isinstance(choices[0],dict) else {}
            delta=choice.get("delta")
            delta=delta if isinstance(delta,dict) else {}
            event_type=frame.get("type")
            content=frame.get("delta") if event_type=="response.output_text.delta" else delta.get("content")
            n=len(content) if isinstance(content,str) else 0
            self.frames+=1
            if n:
                self.content_frames+=1
                kind="content"
            elif "error" in frame or event_type in ("error","response.failed","response.incomplete"):kind="error"
            elif delta.get("tool_calls") or event_type=="response.function_call_arguments.delta":kind="tools"
            elif choice.get("finish_reason") or event_type=="response.completed":kind="finish"
            else:kind="metadata"
            self.emit("frame",request_id=self.request_id,arrival_ns=ts,frame=self.frames,
                      kind=kind,content_frame=self.content_frames,chars=n,wire_bytes=len(data))
            if event_type=="response.completed":
                self.emit("done",request_id=self.request_id,arrival_ns=ts,
                          content_frames=self.content_frames,frames=self.frames)
        except (ValueError,TypeError,AttributeError,RecursionError,IndexError):
            self.emit("invalid_frame",request_id=self.request_id,arrival_ns=ts)

    def body(self,data,ts):
        if not self.is_sse:return
        self.sse.extend(data)
        if len(self.sse)>MAX_BUFFER:raise ValueError("SSE buffer limit")
        while True:
            # Standard SSE with LF or CRLF boundaries.
            a=self.sse.find(b"\n\n");b=self.sse.find(b"\r\n\r\n")
            positions=[(i,k) for i,k in ((a,2),(b,4)) if i>=0]
            if not positions:break
            i,k=min(positions)
            event=bytes(self.sse[:i]);del self.sse[:i+k]
            lines=[l[5:].lstrip(b" ") for l in event.splitlines() if l.startswith(b"data:")]
            if lines:self.event(b"\n".join(lines),ts)

    def reset_response(self):
        self.mode="headers";self.request_id=None;self.sse.clear()
        self.frames=self.content_frames=0;self.is_sse=False

    def feed(self,data,ts):
        self.buf.extend(data)
        if len(self.buf)>MAX_BUFFER:raise ValueError("HTTP buffer limit")
        while self.buf:
            if self.mode=="headers":
                end=self.buf.find(b"\r\n\r\n")
                if end<0:
                    if len(self.buf)>MAX_HEADER:raise ValueError("header limit")
                    return
                if end>MAX_HEADER or not HTTP_START.match(self.buf):raise ValueError("HTTP framing")
                lines=bytes(self.buf[:end]).split(b"\r\n");del self.buf[:end+4]
                headers={}
                for l in lines[1:]:
                    k,sep,v=l.partition(b":")
                    if sep:headers[k.lower()]=v.strip()
                rid=headers.get(b"x-request-id",b"").decode("ascii","ignore")
                self.request_id=rid if REQUEST_ID.fullmatch(rid) else None
                self.is_sse=b"text/event-stream" in headers.get(b"content-type",b"").lower()
                if self.is_sse and self.request_id:
                    self.emit("headers",request_id=rid,arrival_ns=ts,status=int(lines[0].split()[1]))
                if b"chunked" in headers.get(b"transfer-encoding",b"").lower():self.mode="chunk_size"
                elif b"content-length" in headers:
                    self.remaining=int(headers[b"content-length"])
                    if self.remaining<0 or self.remaining>MAX_BUFFER:raise ValueError("body limit")
                    self.mode="length"
                    if not self.remaining:self.reset_response()
                elif int(lines[0].split()[1]) in (100,204,304):self.reset_response()
                else:self.mode="close"
            elif self.mode=="chunk_size":
                i=self.buf.find(b"\r\n")
                if i<0:
                    if len(self.buf)>128:raise ValueError("chunk header limit")
                    return
                self.remaining=int(bytes(self.buf[:i]).split(b";",1)[0],16);del self.buf[:i+2]
                if not 0<=self.remaining<=MAX_BUFFER:raise ValueError("chunk limit")
                self.mode="chunk" if self.remaining else "trailers"
            elif self.mode=="chunk":
                n=min(self.remaining,len(self.buf));self.body(self.buf[:n],ts);del self.buf[:n]
                self.remaining-=n
                if not self.remaining:self.mode="chunk_end"
            elif self.mode=="chunk_end":
                if len(self.buf)<2:return
                if self.buf[:2]!=b"\r\n":raise ValueError("chunk end")
                del self.buf[:2];self.mode="chunk_size"
            elif self.mode=="trailers":
                if self.buf.startswith(b"\r\n"):
                    del self.buf[:2];self.reset_response()
                else:
                    i=self.buf.find(b"\r\n\r\n")
                    if i<0:
                        if len(self.buf)>MAX_HEADER:raise ValueError("trailer limit")
                        return
                    del self.buf[:i+4];self.reset_response()
            elif self.mode=="length":
                n=min(self.remaining,len(self.buf));self.body(self.buf[:n],ts);del self.buf[:n]
                self.remaining-=n
                if not self.remaining:self.reset_response()
            else:
                self.body(self.buf,ts);self.buf.clear()


class Flow:
    def __init__(self,seq,emit):
        self.next=seq
        self.http=HTTPStream(emit)
        self.pending={}
        self.last=time.monotonic()

    def feed(self,seq,payload,ts):
        self.last=time.monotonic()
        # Signed distance in TCP sequence space; retransmitted bytes are ignored.
        distance=((seq-self.next+2**31)%2**32)-2**31
        if distance<0:
            payload=payload[-distance:];seq=self.next;distance=0
        if not payload:return
        if distance>0:
            if distance>MAX_GAP or sum(map(len,self.pending.values()))+len(payload)>MAX_GAP:
                raise ValueError("TCP gap limit")
            self.pending.setdefault(seq,payload);return
        self.http.feed(payload,ts);self.next=(self.next+len(payload))%2**32
        while self.pending:
            ready=[s for s in self.pending if ((s-self.next+2**31)%2**32)-2**31<=0]
            if not ready:break
            s=ready[0];p=self.pending.pop(s);skip=(self.next-s)%2**32
            if skip<len(p):
                self.http.feed(p[skip:],ts);self.next=(self.next+len(p)-skip)%2**32


class Capture:
    def __init__(self,emit=log):
        self.emit=emit;self.flows={};self.last_prune=0

    def packet(self,raw,ts):
        # Ethernet + IPv4 + TCP only, as selected by tcpdump.
        if len(raw)<54 or raw[12:14]!=b"\x08\x00":return
        ip=raw[14:]
        ihl=(ip[0]&15)*4
        if ip[0]>>4!=4 or ihl<20 or len(ip)<ihl+20 or ip[9]!=6:return
        if int.from_bytes(ip[6:8],"big")&0x3fff:return
        total=int.from_bytes(ip[2:4],"big")
        tcp=ip[ihl:total]
        if len(tcp)<20:return
        off=(tcp[12]>>4)*4
        if off<20 or off>len(tcp):return
        key=(ip[12:20],tcp[:4])
        seq=int.from_bytes(tcp[4:8],"big")
        flags=tcp[13];payload=tcp[off:]
        if flags&2: self.flows.pop(key,None);seq=(seq+1)%2**32
        flow=self.flows.get(key)
        now=time.monotonic()
        if now-self.last_prune>30:
            self.flows={k:v for k,v in self.flows.items() if now-v.last<180}
            self.last_prune=now
        if flow is None and HTTP_START.match(payload):
            if len(self.flows)>=MAX_FLOWS:self.flows.pop(next(iter(self.flows)))
            flow=self.flows[key]=Flow(seq,self.emit)
        if flow is not None and payload:
            try:flow.feed(seq,payload,ts)
            except (ValueError,OverflowError,UnicodeError,RecursionError):
                if flow.http.request_id:
                    self.emit("capture_gap",request_id=flow.http.request_id,arrival_ns=ts)
                self.flows.pop(key,None)
        if flags&5:self.flows.pop(key,None)
        # Bound aggregate transient packet storage; evict the stalest flow.
        def buffered(v):
            return len(v.http.buf)+len(v.http.sse)+sum(map(len,v.pending.values()))
        while self.flows and sum(buffered(v) for v in self.flows.values())>16*1024*1024:
            self.flows.pop(min(self.flows,key=lambda k:self.flows[k].last),None)


def read_exact(f,n):
    data=f.read(n)
    if len(data)!=n:raise EOFError
    return data


def run_pcap(f):
    header=read_exact(f,24)
    formats={b"\xd4\xc3\xb2\xa1":("<",1000),b"\xa1\xb2\xc3\xd4":(">",1000),
             b"\x4d\x3c\xb2\xa1":("<",1),b"\xa1\xb2\x3c\x4d":(">",1)}
    endian,scale=formats[header[:4]]
    if struct.unpack(endian+"I",header[20:24])[0]&0xffff!=1:raise ValueError("Ethernet required")
    c=Capture()
    while True:
        sec,frac,n,_=struct.unpack(endian+"IIII",read_exact(f,16))
        if n>MAX_BUFFER:raise ValueError("pcap record limit")
        c.packet(read_exact(f,n),sec*10**9+frac*scale)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--container",required=True,help="Explicit client container to observe")
    p.add_argument("--interface",default="eth0")
    p.add_argument("--server",required=True)
    p.add_argument("--port",type=int,required=True)
    a=p.parse_args()
    import ipaddress
    ip=str(ipaddress.IPv4Address(a.server))
    if not 1<=a.port<=65535:raise ValueError("invalid port")
    pid=int(subprocess.check_output(["docker","inspect","-f","{{.State.Pid}}",a.container]))
    if pid<=0:raise ValueError("container stopped")
    cmd=["nsenter","-t",str(pid),"-n","tcpdump","-i",a.interface,"-y","EN10MB","-n","-U","-s","0","-w","-",
         "ip","and","tcp","and","src","host",ip,"and","src","port",str(a.port)]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE) as proc:
        log("capture_started",container=a.container,port=a.port)
        try:run_pcap(proc.stdout)
        except EOFError:pass
        finally:
            proc.terminate();proc.wait(timeout=5)
    raise SystemExit(1)


if __name__=="__main__":main()
