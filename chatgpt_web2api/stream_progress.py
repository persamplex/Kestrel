"""Compact public progress trail, separate from model output."""
import time

# Fixed server milestones, not model reasoning or raw upstream content.
PHASES={
    "sending": "Sending",
    "waiting": "Waiting for model",
    "receiving": "Receiving",
    "validating": "Validating",
    "repairing": "Correcting JSON",
    "catalog": "Refreshing tool catalog",
    "duplicate_tools": "Duplicates removed",
    "validated": "Validated",
    "failed": "Stopped: API error",
}
MAX_FRAMES=32
HEARTBEAT_SECONDS=20


class StreamProgress:
    def __init__(self,*,clock=time.monotonic):
        self.clock=clock
        self.started=clock()
        self.last_at=None
        self.phase=None
        self.count=0
        self.followup=None
        self.label=None

    def frame(self,phase,*,heartbeat=False):
        if phase not in PHASES or self.count>=MAX_FRAMES:
            return None
        now=self.clock()
        same=phase==self.phase
        if same and (not heartbeat or self.last_at is None or now-self.last_at<HEARTBEAT_SECONDS):
            return None
        elapsed=max(0,int(now-self.started))
        if phase in ("repairing","catalog"):
            self.followup=phase
        # The internal follow-up is already announced. Do not start
        # another identical Sending -> Waiting -> Receiving sequence.
        if self.followup and phase=="sending":
            return None
        label=PHASES[phase]
        if self.followup=="repairing":
            label={"waiting":"Awaiting correction","receiving":"Receiving correction"}.get(phase,label)
        elif self.followup=="catalog":
            label={"waiting":"Waiting for model","receiving":"Receiving after tool refresh"}.get(phase,label)
        if same:
            if phase not in ("sending","waiting","receiving","repairing","catalog"):return None
            text=f" · {elapsed}s elapsed"
        else:
            text=("Kestrel · " if not self.count else " → ")+label
        self.phase=phase
        self.label=label
        self.last_at=now
        self.count+=1
        # Explicit separators survive whitespace normalization in clients
        # that concatenate reasoning deltas or collapse Markdown breaks.
        # Metadata carries the current label for replace-capable clients.
        return {"text":text,
                "metadata":{"source":"kestrel","phase":phase,"label":label,
                            "elapsed_seconds":elapsed,"heartbeat":same,
                            "sequence":self.count}}
