"""Bounded userscript console diagnostics, without reading arbitrary objects."""
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

logger=logging.getLogger(__name__)
SAFE_KEYS={"status","stage","busy","cancelled","elapsedMs","timeoutMs","attempt","attempts","length","chars","textLength","messageLength","ready","disabled","clicked","reason","code","success","ok","count","durationMs","remainingMs","retry","step","editorReady","buttonReady"}
SECRET=re.compile(r"(?i)(?:Bearer\s+\S+|(?:sk-|kst_)[\w-]{8,}|eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:authorization|cookie|password|api[_-]?key|access[_-]?token|refresh[_-]?token|secret)\s*[:=]\s*[^\s,;]+)")
PAYLOAD=re.compile(r"(?i)\b(?:prompt|message|content|text|draft|payload|token|key)\s*[:=]")
PREFIX=re.compile(r"(?i)^\[(?:ChatGPT|sendMessage|sendDraft|Tampermonkey|Console Functions[^\]]*|Send Helper|SendMessage V8|Model Picker V2|CGPT)\]")
HELPER=re.compile(r"(?i)\b(?:sendMessage|sendDraft|sendStatus|sendDebug|isSendBusy|cancelSend)\b")

def clean_string(value, prompt=None, *, first=False):
    if not isinstance(value,str):
        return None
    if prompt and (value==prompt or (len(value)>=16 and value in prompt)):
        return "[request text redacted]"
    if prompt and len(prompt)>0:
        value=value.replace(prompt,"[request text redacted]")
    if PAYLOAD.search(value):
        return PAYLOAD.split(value,maxsplit=1)[0].strip()+" [payload redacted]"
    if SECRET.search(value):
        return "[REDACTED]"
    # Multiline or long strings may contain arbitrary chat content.
    if "\n" in value or "\r" in value or len(value)>240:
        return "[string omitted: %d chars]"%len(value)
    if not first and not re.fullmatch(r"[a-zA-Z0-9_ .:/()\-]{1,100}",value):
        return "[string omitted: %d chars]"%len(value)
    return value

def clean_arg(arg,prompt=None,first=False):
    kind=arg.get("type")
    if kind=="string":
        return clean_string(arg.get("value"),prompt,first=first)
    if kind in ("number","boolean"):
        return arg.get("value")
    if kind=="undefined" or arg.get("subtype")=="null":
        return None
    if kind=="object":
        out={}
        for prop in (arg.get("preview") or {}).get("properties",[])[:40]:
            name=prop.get("name")
            if name not in SAFE_KEYS:
                continue
            value=prop.get("value")
            if prop.get("type")=="string":
                out[name]=clean_string(value,prompt)
            elif prop.get("type") in ("boolean","number"):
                out[name]=str(value)[:40]
        return out or {"type":arg.get("subtype","object"),"details":"omitted"}
    return {"type":kind}

class ConsoleDiagnostics:
    def __init__(self,driver):
        self.driver=driver
        self.request_id=None
        self.prompt=None
        self.count=0
        self.suppressed=0
        self.started=None

    def begin(self,text):
        from .kestrel import active_trace
        self.request_id=(active_trace.get() or {}).get("id")
        self.prompt=text
        self.count=self.suppressed=0
        self.started=time.monotonic()

    def end(self):
        if self.suppressed:
            logger.info("TM_CONSOLE target=%s request_id=%s suppressed=%s",self.driver.target_id,self.request_id or "warmup",self.suppressed)
        self.prompt=None
        self.request_id=None
        self.started=None

    def handle(self,msg):
        if os.getenv("KESTREL_TM_CONSOLE","1")!="1":
            return
        p=msg.get("params",{})
        args=p.get("args") or []
        frames=(p.get("stackTrace") or {}).get("callFrames") or []
        first=args[0].get("value","") if args else ""
        extension=any(str(f.get("url","")).startswith(("chrome-extension://","userscript:")) or "userscript.html" in str(f.get("url","")) for f in frames[:12])
        helper=any(HELPER.search(str(f.get("functionName",""))) for f in frames[:12])
        tagged=isinstance(first,str) and bool(PREFIX.search(first))
        if not (extension and (tagged or helper or self.started is not None)):
            return
        # Avoid dumping unrelated extension logs outside an active operation.
        if self.started is None and not tagged:
            return
        if self.count>=200:
            self.suppressed+=1
            return
        self.count+=1
        data={"target":self.driver.target_id,"request_id":self.request_id or ("warmup" if self.started is not None else "idle"),
              "level":p.get("type"),"elapsed_ms":round((time.monotonic()-self.started)*1000,3) if self.started is not None else None,
              "args":[clean_arg(a,self.prompt,i==0 and tagged) for i,a in enumerate(args[:8])],
              "source_line":frames[0].get("lineNumber",-1)+1 if frames else None}
        logger.info("TM_CONSOLE %s",json.dumps(data,ensure_ascii=False,separators=(",",":")))

    async def attach(self):
        self.driver._cdp_event_handlers["Runtime.consoleAPICalled"]=self.handle
        try:
            r=await self.driver._cdp("Runtime.enable",{},timeout=5,_retry=False)
            if "error" in r:
                logger.warning("TM_CONSOLE unavailable target=%s",self.driver.target_id)
        except Exception as e:
            logger.warning("TM_CONSOLE attach_failed target=%s type=%s",self.driver.target_id,type(e).__name__)

    async def snapshot(self):
        try:
            r=await self.driver._cdp("Runtime.evaluate",{"expression":"(()=>{if(typeof window.sendStatus!=='function')return null;const s=window.sendStatus();return {busy:s?.busy===true,cancelled:s?.cancelled===true,stage:typeof s?.stage==='string'?s.stage.slice(0,100):null}})()","returnByValue":True},timeout=3,_retry=False)
            value=r.get("result",{}).get("result",{}).get("value")
            if isinstance(value,dict):
                value["stage"]=clean_string(value.get("stage"),self.prompt)
                logger.info("TM_STATUS target=%s request_id=%s state=%s",self.driver.target_id,self.request_id or "warmup",json.dumps(value,ensure_ascii=False))
        except Exception as e:
            logger.info("TM_STATUS target=%s request_id=%s unavailable=%s",self.driver.target_id,self.request_id or "warmup",type(e).__name__)
