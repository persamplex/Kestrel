"""Bounded API schema diagnostics: never log request or response content."""
import json
import re
from itertools import islice
from collections import Counter

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}(?:\[\d{1,8}\](?:\.[A-Za-z_][A-Za-z0-9_]{0,31})?)*")
_SECRET = re.compile(r"(?:sk[-_]|gh[pousr]_|github_pat_|eyJ[A-Za-z0-9_-]{10})",re.I)
_ROLES={"user","assistant","system","developer","tool","function"}

def safe_name(value, *, param=False):
    if (isinstance(value,str) and len(value)<=100
            and (_PARAM if param else _NAME).fullmatch(value)
            and not _SECRET.search(value)):
        return value
    return "[redacted]"

def kind(value):
    return {str:"string",bool:"boolean",int:"integer",float:"number",
            dict:"object",list:"array",type(None):"null"}.get(type(value),"unknown")

def request_shape(body):
    out={"body_type":kind(body)}
    if not isinstance(body,dict):
        return out
    out["parameter_count"]=len(body)
    out["parameters"]=[{"name":safe_name(k),"type":kind(v)}
                       for k,v in islice(body.items(),48)]
    if len(body)>48: out["parameters_truncated"]=True
    # Only public model names and boolean switches may be included as values.
    from .model_modes import MODEL_IDS
    model=body.get("model")
    if isinstance(model,str):
        out["model"]=next((m for m in (*MODEL_IDS,"auto","gpt_shadow")
                          if m.lower()==model.lower()),"[unknown model]")
    if type(body.get("stream")) is bool:out["stream"]=body["stream"]
    if type(body.get("temporary_chat")) is bool:out["temporary_chat"]=body["temporary_chat"]
    messages=body.get("messages")
    if isinstance(messages,list):
        out["message_count"]=len(messages)
        out["role_counts"]=dict(Counter(
            m["role"] if isinstance(m,dict) and isinstance(m.get("role"),str) and m["role"] in _ROLES
            else "[unknown]" for m in messages))
        out["messages"]=[{"role":m.get("role") if isinstance(m.get("role"),str) and m["role"] in _ROLES else "[unknown]",
                          "content_type":kind(m.get("content"))}
                         if isinstance(m,dict) else {"type":kind(m)}
                         for m in islice(messages,16)]
        if len(messages)>16:out["messages_truncated"]=True
        counts=Counter()
        for m in messages:
            if isinstance(m,dict):
                for k in m:
                    name=safe_name(k)
                    if name in counts or len(counts)<48:counts[name]+=1
        out["message_field_counts"]=dict(counts)
    tools=body.get("tools")
    if isinstance(tools,list):
        out["tool_count"]=len(tools)
        out["function_tool_count"]=sum(isinstance(t,dict) and t.get("type")=="function" for t in tools)
    opts=body.get("stream_options")
    if isinstance(opts,dict):
        out["stream_options"]=[{"name":safe_name(k),"type":kind(v)} for k,v in islice(opts.items(),12)]
        if type(opts.get("include_usage")) is bool:out["include_usage"]=opts["include_usage"]
    return out

def error_fields(response):
    """Read only structured error labels from small, non-stream JSON errors."""
    if response is None or response.status<400:return {}
    raw=getattr(response,"body",None)
    if not isinstance(raw,(bytes,bytearray)) or len(raw)>8192:return {}
    try:
        data=json.loads(raw)
    except (ValueError,TypeError):
        return {}
    err=data.get("error") if isinstance(data,dict) else None
    if not isinstance(err,dict):return {}
    return {"error_"+k:safe_name(err[k],param=k=="param")
            for k in ("code","param","type") if isinstance(err.get(k),str)}
