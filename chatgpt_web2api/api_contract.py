"""Explicit text-only Chat Completions compatibility boundary."""
from aiohttp import web
from .model_modes import resolve_mode

ALLOWED={"model","messages","stream","metadata","temporary_chat","conversation_id","project_id","gizmo_id","n","stream_options","response_format"}
def invalid(message,param=None,code="invalid_request"):
    return web.json_response({"error":{"message":message,"type":"invalid_request_error","param":param,"code":code}},status=400)

def validate_chat(body):
    from .kestrel import record_request_shape,active_trace,audit_event
    record_request_shape(body)
    from . import json_bridge
    trace=active_trace.get()
    if trace is not None and not trace.get("capture_checked"):
        trace["capture_checked"]=True
        json_bridge.capture_once(body,trace["id"])
    if json_bridge.enabled():
        if trace is not None and isinstance(body,dict):
            keys=json_bridge.ignored(body) if isinstance(body.get("stream_options"),(dict,type(None))) else []
            trace["bridge_ignored_parameters"]=keys
            trace["json_bridge"]=True
        error=json_bridge.validate(body)
        if error is None and trace is not None and "bridge_ignored_message_fields" not in trace:
            _,fields=json_bridge.normalize_messages(body["messages"])
            trace["bridge_ignored_message_fields"]=fields
        if trace is not None and "bridge_validation" not in trace:
            trace["bridge_validation"]="accepted" if error is None else "rejected"
            audit_event("validation",outcome=trace["bridge_validation"],
                        ignored_parameters=trace.get("bridge_ignored_parameters",[]),
                        ignored_message_fields=trace.get("bridge_ignored_message_fields",[]))
        return error
    if not isinstance(body,dict):
        return invalid("Request body must be an object")
    for field in body:
        if field not in ALLOWED and body[field] is not None:
            return invalid("Parameter is not supported by this browser backend",field,"unsupported_parameter")
    if "model" in body:
        try:
            resolve_mode(body["model"],body.get("temporary_chat",False))
        except ValueError:
            return invalid("Unsupported model","model","model_not_found")
    if type(body.get("n",1)) is not int or body.get("n",1)!=1:
        return invalid("Only n=1 is supported","n","unsupported_parameter")
    if type(body.get("stream",False)) is not bool:
        return invalid("stream must be boolean","stream")
    if type(body.get("temporary_chat",False)) is not bool:
        return invalid("temporary_chat must be boolean","temporary_chat")
    if body.get("metadata") is not None and not isinstance(body["metadata"],dict):
        return invalid("metadata must be an object","metadata")
    options=body.get("stream_options")
    if options is not None and (not body.get("stream") or not isinstance(options,dict) or
        set(options)-{"include_usage"} or options.get("include_usage",False) is not False):
        return invalid("Stream usage is not available","stream_options","unsupported_parameter")
    if body.get("response_format") not in (None,{"type":"text"}):
        return invalid("Only text output is supported","response_format","unsupported_parameter")
    messages=body.get("messages")
    if not isinstance(messages,list) or not messages:
        return invalid("messages must be a non-empty array","messages")
    user=False
    for i,m in enumerate(messages):
        param=f"messages[{i}]"
        if not isinstance(m,dict) or m.get("role") not in ("system","developer","user","assistant"):
            return invalid("Unsupported message role",param+".role","unsupported_parameter")
        if set(m)-{"role","content"}:
            return invalid("Additional message fields are unsupported",param,"unsupported_parameter")
        c=m.get("content")
        if not (isinstance(c,str) or isinstance(c,list) and c and all(
            isinstance(part,dict) and set(part)=={"type","text"} and part["type"]=="text" and isinstance(part["text"],str) for part in c)):
            return invalid("Only text message content is supported",param+".content","unsupported_parameter")
        user|=m["role"]=="user"
    if not user:
        return invalid("At least one user message is required","messages")
    return None
