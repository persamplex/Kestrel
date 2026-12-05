"""One-use, conservatively validated warm-view metadata; no secrets or prompts."""
from dataclasses import dataclass
import time
from .spa_navigation import blank_predicate

@dataclass(frozen=True)
class WarmView:
    effort: str
    document: float
    target: str
    socket: object
    prepared: float

class WarmState:
    def __init__(self):
        self.view=None
    def invalidate(self):
        self.view=None
    async def record(self,driver,effort):
        self.invalidate()
        document=await driver._js_strict("performance.timeOrigin",timeout=3)
        if not isinstance(document,(int,float)):
            return
        if await driver._js_strict("("+blank_predicate(True,document)+")()",timeout=3) is not True:
            return
        self.view=WarmView(effort,document,driver._target_id,driver._ws,time.monotonic())
    async def consume(self,driver,effort):
        view=self.view
        self.invalidate()
        if (view is None or view.effort!=effort or
            time.monotonic()-view.prepared>120 or
            view.target!=driver._target_id or view.socket is not driver._ws):
            return False
        # The complete visible model/privacy menu checks STILL run per request.
        # This token authorizes only skipping redundant fresh-page navigation.
        try:
            ok=await driver._js_strict("("+blank_predicate(True,view.document)+")()",timeout=3)
            if ok is True:
                driver._current_conv_id=None
                return True
        except Exception:
            pass
        return False
