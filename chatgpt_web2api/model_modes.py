"""Public UI model selection and strict per-chat privacy verification."""
import logging
import json
import re
from .dom_wait import wait_dom
from .kestrel import measure_phase
from functools import wraps

logger = logging.getLogger(__name__)

MODEL_IDS = tuple("GPT-6.2-" + prefix + effort
                  for prefix in ("shadow-", "") for effort in ("high","medium","instant"))
ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

class ModeUnavailable(RuntimeError):
    pass

class ModelPickerUnavailable(ModeUnavailable):
    """The requested public model menu could not be verified before sending."""
    def __init__(self, message, *, reason=None, helper_code=None):
        super().__init__(message)
        self.reason=reason
        self.helper_code=helper_code

class ForegroundUnavailable(ModeUnavailable):
    """The owned browser tab could not be focused before sending."""

def resolve_mode(name, temporary=False):
    if not isinstance(name,str):
        raise ValueError("Invalid model")
    aliases = {"gpt_shadow":"GPT-6.2-shadow-instant", "auto":"GPT-6.2-shadow-instant" if temporary else "GPT-6.2-instant"}
    name=aliases.get(name.lower(),name)
    canonical=next((x for x in MODEL_IDS if x.lower()==name.lower()),None)
    if not canonical:
        raise ValueError("Unsupported model")
    if temporary and "-shadow-" not in canonical:
        raise ValueError("Use a shadow model for temporary chat")
    return canonical, "-shadow-" in canonical, canonical.rsplit("-",1)[1]

def public_conversation_id(model, value):
    return value if "-shadow-" not in model.lower() and isinstance(value,str) and ID_RE.fullmatch(value) else None

def timed_phase(name):
    def decorate(fn):
        @wraps(fn)
        async def measured(*args, **kwargs):
            with measure_phase(name):
                return await fn(*args, **kwargs)
        return measured
    return decorate


class UI:
    # Ignore hidden duplicate home/thread composers and covered controls.
    PICKER = """(()=>{const a=[...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')].filter(e=>{const r=e.getBoundingClientRect();return e.isConnected&&r.width>0&&r.height>0&&getComputedStyle(e).visibility==='visible'&&!e.closest('[inert],[aria-hidden=true]')&&!e.matches(':disabled,[aria-disabled=true]')});const open=a.filter(e=>e.getAttribute('aria-expanded')==='true');if(open.length===1)return open[0];const hit=a.filter(e=>{const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))});return hit.length===1?hit[0]:undefined})()"""
    POWER = """[...document.querySelectorAll('[role=menuitem][aria-label=Power]')].find(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible')"""
    SLIDER = """[...document.querySelectorAll('[role=slider][aria-valuemin="0"][aria-valuemax="2"]')].find(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible')"""
    PRIVACY = """[...document.querySelectorAll('button')].find(e=>e.innerText.trim()==='Personalization'&&e.getClientRects().length)"""
    LABEL = """[...document.querySelectorAll('[role=menuitem][aria-label="Select model"]')].find(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible')"""
    def __init__(self,driver): self.d=driver
    async def js(self,expr): return await self.d._js_strict(expr,timeout=5)

    @timed_phase("model_control_wait_ms")
    async def wait(self,expr,timeout=5):
        if not await wait_dom(self.d,"()=>Boolean("+expr+")",timeout):
            raise ModeUnavailable("Requested UI state unavailable")

    @staticmethod
    def control_probe(expr):
        return ("(()=>{const e="+expr+";if(!e||!e.isConnected)return null;"
                "const r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;"
                "return {expanded:e.getAttribute('aria-expanded'),position:"
                "r.width&&r.height&&getComputedStyle(e).visibility==='visible'&&"
                "!e.matches(':disabled,[aria-disabled=true]')&&!e.closest('[inert]')&&"
                "e.contains(document.elementFromPoint(x,y))?{x,y}:null}})()")

    async def inspect_control(self, expr):
        read=self.control_probe(expr)
        info=await self.js(read)
        if not isinstance(info,dict) or not info.get("position"):
            await self.wait("("+read+")?.position")
            info=await self.js(read)
        if not isinstance(info,dict) or not info.get("position"):
            raise ModeUnavailable("Requested UI control unavailable or covered")
        return info

    async def dispatch_control(self,info,hover=False):
        pos=info.get("position")
        if not pos:
            raise ModeUnavailable("Requested UI control is hidden or covered")
        if hover:
            r=await self.d._cdp("Input.dispatchMouseEvent",{"type":"mouseMoved",**pos},_retry=False)
            if "error" in r: raise ModeUnavailable("UI hover rejected")
            return
        for kind,buttons in (("mousePressed",1),("mouseReleased",0)):
            r=await self.d._cdp("Input.dispatchMouseEvent",{"type":kind,**pos,"button":"left","buttons":buttons,"clickCount":1},_retry=False)
            if "error" in r: raise ModeUnavailable("UI click rejected")

    async def click(self,expr,hover=False):
        await self.dispatch_control(await self.inspect_control(expr),hover)

    async def key(self,key,v):
        for kind in ("keyDown","keyUp"):
            r=await self.d._cdp("Input.dispatchKeyEvent",{"type":kind,"key":key,"code":key,"windowsVirtualKeyCode":v},_retry=False)
            if "error" in r: raise ModeUnavailable("UI key rejected")

    @staticmethod
    def radio(label):
        return "[...document.querySelectorAll('[role=menuitemradio]')].find(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&e.innerText.trim().split('\\n')[0]==="+json.dumps(label)+")"

    @staticmethod
    def checked(expr):
        return "("+expr+")?.getAttribute('aria-checked')==='true'"

    @staticmethod
    def closed(expr):
        return "("+expr+")?.getAttribute('aria-expanded')==='false'"

    def menu_probe(self):
        return ("(()=>{const p="+self.PICKER+", q="+self.PRIVACY+";"
                "const slider=!!("+self.SLIDER+");"
                "return {slider,open:slider||p?.getAttribute('aria-expanded')==='true'||"
                "q?.getAttribute('aria-expanded')==='true'||!!("+self.POWER+")||"
                "!!("+self.radio("GPT-6.2")+")||!!("+self.radio("Unpersonalized")+")};})()")

    @timed_phase("model_menu_close_ms")
    async def close_menu(self):
        read=self.menu_probe()
        state=await self.js(read)
        if not isinstance(state,dict) or type(state.get("open")) is not bool:
            raise ModeUnavailable("Menu state could not be verified")
        if not state["open"]:
            return
        # Escape may close only the nested Power menu. Observe the actual
        # change before deciding whether a second Escape is needed.
        await self.key("Escape",27)
        await self.wait("!("+read+").open"+("||!("+read+").slider" if state.get("slider") else ""))
        if not state.get("slider"):
            # The observer just confirmed full closure, with no nested menu.
            return
        state=await self.js(read)
        if not isinstance(state,dict) or type(state.get("open")) is not bool:
            raise ModeUnavailable("Menu closure could not be verified")
        if state["open"]:
            await self.key("Escape",27)
            await self.wait("!("+read+").open")

    async def action_state(self, expr, satisfied):
        """One fresh DOM snapshot for desired state and hit-tested control."""
        control=self.control_probe(expr)
        read=("(()=>{const done=Boolean("+satisfied+");"
              "return {done,control:done?null:("+control+")};})()")
        state=await self.js(read)
        if isinstance(state,dict) and state.get("done") is True:
            return state
        if not isinstance(state,dict) or not isinstance(state.get("control"),dict) or not state["control"].get("position"):
            await self.wait("(()=>{const s="+read+";return s.done||s.control?.position;})()")
            state=await self.js(read)
        if not isinstance(state,dict) or (state.get("done") is not True and
                (not isinstance(state.get("control"),dict) or not state["control"].get("position"))):
            raise ModeUnavailable("Requested UI control unavailable or covered")
        return state

    async def open_menu(self,expr,target):
        state=await self.action_state(expr,target)
        if state.get("done") is True:
            return True
        info=state["control"]
        if info.get("expanded")!="true":
            await self.dispatch_control(info)
        return False

    @timed_phase("model_family_menu_ms")
    async def open_family_menu(self,family):
        if await self.open_menu(self.PICKER,family) is True:
            return
        try:
            await self.wait(family,timeout=.6)
            return
        except ModeUnavailable:
            # Retry a pre-send menu open only when it is explicitly closed;
            # an open/unknown menu keeps the original remaining wait budget.
            if await self.js(self.closed(self.PICKER)+"&&!Boolean("+family+")") is not True:
                try:
                    await self.wait(family,timeout=4.4)
                    return
                except ModeUnavailable as exc:
                    raise ModelPickerUnavailable("GPT-6.2 model menu unavailable") from exc
        logger.info("Model picker verified closed; reopening once before send")
        if await self.open_menu(self.PICKER,family) is True:
            return
        try:
            await self.wait(family)
        except ModeUnavailable as exc:
            raise ModelPickerUnavailable("GPT-6.2 model menu unavailable after verified reopen") from exc

    async def select_radio(self,control,target):
        checked=self.checked(target)
        state=await self.action_state(target,checked)
        if state.get("done") is True:
            return
        await self.dispatch_control(state["control"])
        # Some menus close on selection, others stay open. Only a verified
        # closed menu is reopened, and a radio is never clicked twice.
        await self.wait(checked+"||("+self.closed(control)+"&&!Boolean("+target+"))")
        if await self.js(checked) is not True:
            await self.open_menu(control,target)
            await self.wait(checked)

    async def open_power(self):
        if await self.js("Boolean("+self.SLIDER+")") is not True:
            await self.click(self.POWER,hover=True)
        await self.wait(self.SLIDER)

    def picker_snapshot(self):
        return ("(()=>{const e="+self.PICKER+";if(!e)return null;"
                "return {document:performance.timeOrigin,route:location.href,id:e.id,"
                "label:e.innerText.trim().toLowerCase(),effort:e.getAttribute('data-selected-reasoning-effort'),"
                "closed:e.getAttribute('aria-expanded')==='false'};})()")

    @staticmethod
    def snapshot_effort(state):
        if not isinstance(state,dict) or state.get("closed") is not True:
            return None
        label=state.get("label")
        raw=state.get("effort")
        aliases={"none":"instant","instant":"instant","medium":"medium","high":"high"}
        labeled=label if label in ("instant","medium","high") else None
        attributed=aliases.get(raw)
        if labeled and attributed and labeled!=attributed:
            return None
        if labeled:
            return labeled
        if label in ("thinking","gpt-6.2","gpt-6.2 thinking"):
            return attributed
        return None

    @staticmethod
    def snapshot_identity(state):
        if not isinstance(state,dict) or not state.get("id") or not state.get("route"):
            return None
        if not isinstance(state.get("document"),(int,float)):
            return None
        return (state["document"],state["route"],state["id"])

    @timed_phase("model_effort_ms")
    async def set_effort(self,effort):
        # The console getter and effort-only setter verify the current model
        # without switching model family. No manual picker fallback.
        from .console_helpers import set_console_model
        await set_console_model(self.d, "gpt-6.2", effort)

    @timed_phase("privacy_validation_ms")
    async def unpersonalized(self):
        if not await self.d.on_temporary_page():
            raise ModeUnavailable("Temporary chat not confirmed")
        try:
            target=self.radio("Unpersonalized")
            await self.open_menu(self.PRIVACY,target)
            await self.wait(target)
            await self.select_radio(self.PRIVACY,target)
            await self.wait(self.checked(target))
        finally:
            await self.close_menu()
        if not await self.d.on_temporary_page():
            raise ModeUnavailable("Temporary chat lost")
