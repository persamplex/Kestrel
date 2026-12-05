"""Paired latency benchmark for two authorized OpenAI-compatible endpoints.

Keys are read only from environment variables, never included in the report.
No automatic retries, no cached answers, alternate endpoint order each round.
"""
import argparse
import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from statistics import median

def summary(rows):
    good = sorted(r["seconds"] for r in rows if r["ok"])
    return {"n": len(rows), "successful": len(good), "failed": len(rows)-len(good),
            "p50_seconds": round(median(good), 3) if good else None,
            "p95_seconds": good[math.ceil(0.95 * len(good))-1] if good else None}

def sample(name, url, key, model, prompt, expected, timeout):
    request = urllib.request.Request(url.rstrip("/") + "/v1/chat/completions",
        data=json.dumps({"model":model,"messages":[{"role":"user","content":prompt}],
                         "stream":False}).encode(),
        headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},
        method="POST")
    start = time.monotonic()
    row = {"engine": name, "ok": False}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request,timeout=timeout) as response:
            row["http"] = response.status
            row["headers_seconds"] = round(time.monotonic()-start,3)
            body = json.load(response)
            choice = body["choices"][0]
            text = choice["message"]["content"]
            row["finish_reason"] = choice.get("finish_reason")
            row["response_chars"] = len(text) if isinstance(text,str) else 0
            row["ok"] = (row["http"]==200 and isinstance(text,str) and bool(text.strip())
                         and choice.get("finish_reason")=="stop"
                         and (expected is None or text.strip()==expected))
    except urllib.error.HTTPError as error:
        row["http"] = error.code
        row["error_type"] = type(error).__name__
    except Exception as error:
        row["error_type"] = type(error).__name__
    row["seconds"] = round(time.monotonic()-start,3)
    return row

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--a",required=True)
    parser.add_argument("--b",required=True)
    parser.add_argument("--model",required=True)
    parser.add_argument("--prompt",required=True)
    parser.add_argument("--expect")
    parser.add_argument("--pairs",type=int,default=5)
    parser.add_argument("--timeout",type=float,default=45)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    if args.pairs<1 or args.timeout<=0:
        parser.error("pairs and timeout must be positive")
    endpoints = [("V10",args.a,os.environ["BENCH_KEY_A"]),
                 ("Kestrel",args.b,os.environ["BENCH_KEY_B"])]
    rows = []
    for i in range(args.pairs):
        order = endpoints if i%2==0 else endpoints[::-1]
        for name,url,key in order:
            row = sample(name,url,key,args.model,args.prompt,args.expect,args.timeout)
            row["pair"] = i+1
            rows.append(row)
            result = {"samples":rows,"summary":{n:summary([r for r in rows if r["engine"]==n]) for n,_,_ in endpoints}}
            args.output.write_text(json.dumps(result,indent=2)+"\n")
            print(json.dumps(row),flush=True)
    print(json.dumps(result["summary"],indent=2),flush=True)

if __name__=="__main__":
    main()
