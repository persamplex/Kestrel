"""Cooldown for caller-initiated recovery of a verified completed bad reply."""
import os
import re
import json

CID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)

COMPLETED_TURN_RETRY_SECONDS=30
UNKNOWN_SEND_RETRY_SECONDS=300


def enabled():
    return os.getenv("KESTREL_COMPLETED_TURN_RECOVERY","1")=="1"


def duplicate_cooldown(*,code,submitted,completed,cid):
    # This never authorizes a send: the owned pool must independently prove
    # the exact authenticated failed prefix and a safe conversation route.
    if (enabled() and code=="invalid_model_json" and submitted is True
            and completed is True and isinstance(cid,str) and CID_RE.fullmatch(cid)):
        return COMPLETED_TURN_RETRY_SECONDS
    return UNKNOWN_SEND_RETRY_SECONDS


def mark_recovery_eligible(response):
    """Publish admission proof only after the pool has saved the verified route.

    A completed browser reply alone is not proof that the next send is safe.
    Keep the pending SSE progress/content and error framing unchanged.
    """
    def annotate(error):
        if (isinstance(error,dict) and error.get("code")=="invalid_model_json"
                and error.get("message_submitted") is True):
            error["response_completed"]=True
            error["recovery_eligible"]=True
            return True
        return False
    pending=response.get("bridge_pending_sse")
    if pending is not None:
        frames=pending.split(b"\n\n")
        for i,frame in enumerate(frames):
            lines=frame.split(b"\n")
            for j,line in enumerate(lines):
                if not line.startswith(b"data: {"):continue
                value=json.loads(line[6:])
                error=value if frame.startswith(b"event: error\n") else value.get("error")
                if annotate(error):
                    lines[j]=b"data: "+json.dumps(value,ensure_ascii=True).encode()
                    frames[i]=b"\n".join(lines)
        response["bridge_pending_sse"]=b"\n\n".join(frames)
    elif getattr(response,"status",0)>=400:
        value=json.loads(response.text)
        if annotate(value.get("error")):
            response.text=json.dumps(value,ensure_ascii=True)
