"""Benchmark prompt wording and first actual content for JSON tasks.

No automatic retries, no response caching, no prompt rewriting in production.
The same expected JSON is required in both variants. Streaming success requires
a stop finish reason and [DONE]. Header/role-only SSE frames are not content.
"""
import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from statistics import median
from paired_benchmark import summary
from profiled_benchmark import atomic_report
from prompt_benchmark import stages_for

TASKS = {
    "arithmetic": {
        "normal": "Calculate the product of 17 and 23 and convert decimal 255 to uppercase hexadecimal without a prefix. Return only a JSON object with keys product (integer) and hex (string).",
        "direct": "17*23 and decimal 255 to uppercase hex (no prefix). Reply immediately with JSON only: product (integer), hex (string).",
        "expected": {"product":391,"hex":"FF"},
    },
    "subnet": {
        "normal": "For IPv4 subnet 192.168.10.0/26, calculate the number of usable host addresses, first and last usable addresses, and broadcast address. Return only JSON with keys hosts (integer), first, last, broadcast (strings).",
        "direct": "192.168.10.0/26: usable host count, first/last usable IP, broadcast. Reply immediately with JSON only: hosts (integer), first, last, broadcast (strings).",
        "expected": {"hosts":62,"first":"192.168.10.1","last":"192.168.10.62","broadcast":"192.168.10.63"},
    }
}

def correct(text, expected):
    try:
        # Permit a single fenced JSON block, not prose or extra fields.
        text=text.strip()
        if text.startswith("```json\n") and text.endswith("\n```"):
            text=text[8:-4]
        parsed=json.loads(text)
        return isinstance(parsed,dict) and parsed.keys()==expected.keys() and all(
            type(parsed[k]) is type(v) and parsed[k]==v for k,v in expected.items())
    except (ValueError,TypeError,AttributeError):
        return False

def plain_correct(text, expected):
    if not isinstance(text,str):return False
    pairs={}
    for field in text.strip().split(";"):
        k, sep, v=field.strip().partition("=")
        if not sep or k.strip() in pairs:return False
        pairs[k.strip()]=v.strip()
    return pairs=={k:str(v) for k,v in expected.items()}

def wrapped_correct(text, expected):
    # Diagnostic only: a literal UI wrapper is not valid JSON on the wire.
    if not isinstance(text,str):return False
    clean=text.strip()
    if clean.startswith("<escape>") and clean.endswith("</escape>"):
        clean=clean[len("<escape>"):-len("</escape>")]
    return correct(clean,expected)

def read_stream(response, clock=time.monotonic):
    chunks=[]; first=None; finish=None; done=False; error=False
    for raw in response:
        line=raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        data=line[5:].strip()
        if data=="[DONE]":
            done=True;break
        packet=json.loads(data)
        if packet.get("error"):
            error=True
        for choice in packet.get("choices",[]):
            if choice.get("index",0)!=0:continue
            delta=choice.get("delta") or {}
            content=delta.get("content")
            if isinstance(content,str) and content:
                if first is None and content.strip():first=clock()
                chunks.append(content)
            reason=choice.get("finish_reason")
            if reason is not None:finish=reason
    return "".join(chunks),first,finish,done,error,len(chunks)

def measure(engine,url,key,model,task,variant,stream,timeout):
    spec=TASKS[task]
    plain = variant == "plain"
    prompt = spec["direct"] if not plain else ("17*23 and decimal 255 to uppercase hex (no prefix). Answer on one plain text line: product=<integer>; hex=<string>." if task=="arithmetic" else "192.168.10.0/26: usable host count, first/last usable IP, broadcast. Answer on one plain text line: hosts=<integer>; first=<IP>; last=<IP>; broadcast=<IP>.")
    if not plain:prompt=spec[variant]
    req=urllib.request.Request(url.rstrip("/")+"/v1/chat/completions",
        data=json.dumps({"model":model,"messages":[{"role":"user","content":prompt}],"stream":stream}).encode(),
        headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},method="POST")
    start=time.monotonic()
    row={"engine":engine,"task":task,"variant":variant,"stream":stream,"ok":False}
    request_id=None
    try:
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req,timeout=timeout) as response:
            row["http"]=response.status
            request_id=response.headers.get("X-Request-ID")
            row["headers_seconds"]=round(time.monotonic()-start,3)
            if stream:
                text,first,finish,done,error,n=read_stream(response)
                row.update(first_content_seconds=round(first-start,3) if first is not None else None,
                    content_chunks=n,done=done,finish_reason=finish)
                valid=done and not error and finish=="stop" and first is not None
            else:
                choice=json.load(response)["choices"][0]
                text=choice["message"]["content"]
                row["finish_reason"]=choice.get("finish_reason")
                row["first_content_seconds"]=None
                valid=row["finish_reason"]=="stop"
            row["response_chars"]=len(text) if isinstance(text,str) else 0
            row["answer_correct"]=plain_correct(text,spec["expected"]) if plain else correct(text,spec["expected"])
            row["semantic_correct"]=row["answer_correct"] if plain else wrapped_correct(text,spec["expected"])
            # Synthetic fixed tasks only: retain answer for auditing formatting.
            if isinstance(text,str) and len(text)<=1000:
                row["synthetic_answer"]=text
            row["ok"]=row["http"]==200 and valid and row["answer_correct"]
    except urllib.error.HTTPError as error:
        row["http"]=error.code;row["error_type"]=type(error).__name__
    except Exception as error:
        row["error_type"]=type(error).__name__
    row["seconds"]=round(time.monotonic()-start,3)
    if engine=="Kestrel" and request_id:
        try:
            logs=subprocess.check_output(["docker","logs","--tail","120","web2api-kestrel"],stderr=subprocess.STDOUT,text=True,timeout=5)
            row["stages"]=stages_for(request_id,logs)
        except (OSError,ValueError,SyntaxError,subprocess.SubprocessError):
            row["stages"]={}
    return row

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--a",required=True);p.add_argument("--b",required=True)
    p.add_argument("--model",required=True);p.add_argument("--task",choices=TASKS,required=True)
    p.add_argument("--plain",action="store_true");p.add_argument("--stream",action="store_true");p.add_argument("--reverse",action="store_true")
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--idle",type=float,default=4);p.add_argument("--timeout",type=float,default=25)
    args=p.parse_args()
    if not 0<=args.idle<=60 or args.timeout<=0:p.error("invalid timing")
    endpoints={"V10":(args.a,os.environ["BENCH_KEY_A"]),"Kestrel":(args.b,os.environ["BENCH_KEY_B"])}
    order=[("normal","V10"),("normal","Kestrel"),("direct","Kestrel"),("direct","V10")]
    if args.plain:order=[("plain","V10"),("plain","Kestrel")]
    if args.reverse:order=order[::-1]
    rows=[]
    for variant,engine in order:
        if args.idle:time.sleep(args.idle)
        url,key=endpoints[engine]
        row=measure(engine,url,key,args.model,args.task,variant,args.stream,args.timeout)
        row["idle_seconds"]=args.idle
        rows.append(row)
        atomic_report(args.output,{"tasks":TASKS,"samples":rows})
        print(json.dumps(row),flush=True)
        if row.get("http")==429 or row.get("finish_reason")=="error":
            print("Stopping on rate limit or stream error; no retry.",flush=True)
            break

if __name__=="__main__":main()
