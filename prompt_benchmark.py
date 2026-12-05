"""Counterbalanced prompt wording benchmark; no retries or cached answers.
Only predefined synthetic prompts are used. All successful outputs must equal PONG
after trimming whitespace. Run against authorized test endpoints.
"""
import argparse
import ast
import json
import os
import subprocess
import time
import urllib.request
import urllib.error
from pathlib import Path
from statistics import median
from paired_benchmark import summary
from profiled_benchmark import atomic_report

PROMPTS = {
    "baseline": "Reply with exactly PONG.",
    "short": "Say PONG.",
    "direct": "Reply immediately with PONG only.",
}
STAGES = ("total_ms", "queue_ms", "navigation_ms", "validation_ms",
          "submit_ms", "button_to_identity_ms", "identity_to_first_content_ms",
          "post_ack_ms", "cdp_calls")

def schedule(block):
    if block < 0:
        raise ValueError("Invalid block")
    names = list(PROMPTS)
    names = names[block % 3:] + names[:block % 3]
    for i, variant in enumerate(names):
        engines = ("V10", "Kestrel") if (block+i)%2 == 0 else ("Kestrel", "V10")
        for engine in engines:
            yield variant, engine

def stages_for(request_id, logs):
    if not request_id:
        return {}
    marker = "Kestrel request id=" + request_id + " timings="
    for line in reversed(logs.splitlines()):
        if marker in line:
            data = ast.literal_eval(line.split(marker,1)[1])
            return {k:data[k] for k in STAGES if isinstance(data.get(k),(float,int))}
    return {}

def measure(engine, url, key, model, variant, timeout):
    request = urllib.request.Request(url.rstrip("/")+"/v1/chat/completions",
        data=json.dumps({"model":model,"messages":[{"role":"user","content":PROMPTS[variant]}],"stream":False}).encode(),
        headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},method="POST")
    start=time.monotonic()
    row={"engine":engine,"variant":variant,"ok":False}
    request_id=None
    try:
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request,timeout=timeout) as response:
            row["http"]=response.status
            request_id=response.headers.get("X-Request-ID")
            row["headers_seconds"]=round(time.monotonic()-start,3)
            choice=json.load(response)["choices"][0]
            text=choice["message"]["content"]
            row["response_chars"]=len(text) if isinstance(text,str) else 0
            row["finish_reason"]=choice.get("finish_reason")
            row["ok"]=row["http"]==200 and isinstance(text,str) and text.strip()=="PONG" and row["finish_reason"]=="stop"
    except urllib.error.HTTPError as error:
        row["http"]=error.code
        request_id=error.headers.get("X-Request-ID")
        row["error_type"]=type(error).__name__
    except Exception as error:
        row["error_type"]=type(error).__name__
    row["seconds"]=round(time.monotonic()-start,3)
    if engine=="Kestrel" and request_id:
        try:
            logs=subprocess.check_output(["docker","logs","--tail","100","web2api-kestrel"],stderr=subprocess.STDOUT,text=True,timeout=5)
            row["stages"]=stages_for(request_id, logs)
        except (OSError,ValueError,SyntaxError,subprocess.SubprocessError):
            row["stages"]={}
    return row

def report(rows):
    return {"prompts":PROMPTS, "samples":rows,
            "summary":{engine:{variant:summary([r for r in rows if r["engine"]==engine and r["variant"]==variant])
                     for variant in PROMPTS} for engine in ("V10","Kestrel")},
            "note":"Observed UI/API latency, not isolated upstream inference. Failed responses excluded from timing medians, included in counts."}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--a",required=True);p.add_argument("--b",required=True)
    p.add_argument("--model",required=True);p.add_argument("--block",type=int,required=True)
    p.add_argument("--timeout",type=float,default=20);p.add_argument("--output",type=Path,required=True)
    p.add_argument("--engine",choices=("both","V10","Kestrel"),default="both")
    p.add_argument("--idle-seconds",type=float,default=0)
    args=p.parse_args()
    if args.block<0 or args.timeout<=0 or not 0<=args.idle_seconds<=60:p.error("Invalid block, timeout or idle duration")
    endpoints={"V10":(args.a,os.environ["BENCH_KEY_A"]),"Kestrel":(args.b,os.environ["BENCH_KEY_B"])}
    rows=[]
    for variant,engine in schedule(args.block):
        if args.engine != "both" and engine != args.engine:
            continue
        if args.idle_seconds:
            time.sleep(args.idle_seconds)
        url,key=endpoints[engine]
        row=measure(engine,url,key,args.model,variant,args.timeout)
        row["block"]=args.block
        row["idle_seconds"]=args.idle_seconds
        rows.append(row)
        atomic_report(args.output,report(rows))
        print(json.dumps(row),flush=True)
        if row.get("http")==429:
            print("Rate limit encountered; stopping without retry.",flush=True)
            return
    print(json.dumps(report(rows)["summary"],indent=2),flush=True)

if __name__=="__main__":
    main()
