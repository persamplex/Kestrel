"""Public UI model selection and strict per-chat privacy verification."""
import json
import os
import re
from .dom_wait import wait_dom

MODEL_IDS = tuple("GPT-6.2-" + prefix + effort
                  for prefix in ("shadow-", "") for effort in ("high","medium","instant"))
ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

class ModeUnavailable(RuntimeError):
    pass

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

class UI:
    PICKER = """[...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')].find(e=>e.getClientRects().length&&e.getBoundingClientRect().width>0&&e.getBoundingClientRect().height>0)"""
    POWER = "document.querySelector('[role=menuitem][aria-label=Power]')"
    SLIDER = "document.querySelector('[role=slider][aria-valuemin=\"0\"][aria-valuemax=\"2\"]')"
    PRIVACY = "[...document.querySelectorAll('button')].find(e=>e.innerText.trim()==='Personalization'&&e.getClientRects().length)"
    def __init__(self,driver): self.d=driver
    async def js(self,expr): return await self.d._js_strict(expr,timeout=5)
    async def wait(self,expr):
        if not await wait_dom(self.d,"()=>Boolean("+expr+")",5):
            raise ModeUnavailable("Requested UI control unavailable")
    async def read_ready(self, target, read):
        """Read a live control once if hydrated; retain the bounded wait otherwise."""
        result = await self.js(read)
        if result is None:
            await self.wait(target)
            result = await self.js(read)
        if result is None:
            raise ModeUnavailable("Requested UI control unavailable")
        return result

    async def inspect_control(self, expr):
        # One read for existence, expansion and hit-test. Hydration uses the
        # original bounded readiness wait, and an unavailable target fails closed.
        read = "(()=>{let e="+expr+";if(!e)return null;let r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;return {expanded:e.getAttribute('aria-expanded')==='true',position:r.width&&r.height&&e.contains(document.elementFromPoint(x,y))?{x,y}:null}})()"
        info = await self.js(read)
        if info is None:
            await self.wait(expr)
            info = await self.js(read)
        if not isinstance(info,dict):
            raise ModeUnavailable("Requested UI control unavailable")
        return info
    async def dispatch_control(self,info,hover=False):
        pos=info.get("position")
        if not pos:
            raise ModeUnavailable("Requested UI control is hidden or covered")
        if hover:
            await self.d._cdp("Input.dispatchMouseEvent",{"type":"mouseMoved",**pos},_retry=False)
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
    async def close_menu(self):
        await self.key("Escape",27)
        await self.key("Escape",27)
    async def open_menu(self,expr):
        info=await self.inspect_control(expr)
        if not info.get("expanded"):
            await self.dispatch_control(info)
    @staticmethod
    def radio(label):
        return "[...document.querySelectorAll('[role=menuitemradio]')].find(e=>e.getClientRects().length&&e.innerText.trim().split('\\n')[0]==="+json.dumps(label)+")"
    async def set_effort(self,effort):
        value={"instant":0,"medium":1,"high":2}[effort]
        try:
            await self.open_menu(self.PICKER)
            family=self.radio("GPT-6.2")
            read="(()=>{const e="+family+";if(!e)return null;return {selected:e.getAttribute('aria-checked')==='true',label:document.querySelector('[role=menuitem][aria-label=\"Select model\"]')?.innerText.trim()||''};})()"
            if os.getenv("KESTREL_FUSED_VERIFICATION", "0") == "1":
                checked=await self.read_ready(family,read)
            else:
                await self.wait(family)
                checked=await self.js(read)
            if not isinstance(checked,dict):
                raise ModeUnavailable("Model family unavailable")
            if checked.get("selected") is True and checked.get("label","").lower()==effort:
                return
            if checked.get("selected") is not True:
                await self.click(family)
                await self.open_menu(self.PICKER)
                await self.wait(family+"?.getAttribute('aria-checked')==='true'")
            # The public model menu displays the selected power as a label.
            # When BOTH family and requested effort are observed together,
            # no redundant slider/menu reopening is necessary.
            label=await self.js("document.querySelector('[role=menuitem][aria-label=\"Select model\"]')?.innerText.trim()||''")
            if label.lower()==effort:
                return
            await self.click(self.POWER,hover=True)
            await self.wait(self.SLIDER)
            current=await self.js("("+self.SLIDER+").getAttribute('aria-valuenow')")
            if current==str(value):
                return
            if not await self.js("(()=>{let e="+self.SLIDER+";e.focus();return document.activeElement===e})()"):
                raise ModeUnavailable("Thinking slider not focusable")
            await self.key("Home",36)
            for _ in range(value): await self.key("ArrowRight",39)
            await self.wait("("+self.SLIDER+")?.getAttribute('aria-valuenow')==="+json.dumps(str(value)))
            await self.close_menu()
            # A changed selection must be checked again after reopening.
            await self.open_menu(self.PICKER)
            await self.wait("("+family+")?.getAttribute('aria-checked')==='true'")
            await self.click(self.POWER,hover=True)
            await self.wait("("+self.SLIDER+")?.getAttribute('aria-valuenow')==="+json.dumps(str(value)))
        finally:
            await self.close_menu()
    async def unpersonalized(self):
        if not await self.d.on_temporary_page():
            raise ModeUnavailable("Temporary chat not confirmed")
        try:
            await self.open_menu(self.PRIVACY)
            target=self.radio("Unpersonalized")
            predicate="("+target+")?.getAttribute('aria-checked')==='true'"
            if os.getenv("KESTREL_FUSED_VERIFICATION", "0") == "1":
                read="(()=>{const e="+target+";return e?e.getAttribute('aria-checked')==='true':null})()"
                checked=await self.read_ready(target,read)
                if checked is not True:
                    await self.click(target)
                    await self.open_menu(self.PRIVACY)
                    await self.wait(predicate)
            else:
                await self.wait(target)
                if not await self.js("("+target+").getAttribute('aria-checked')==='true'"):
                    await self.click(target)
                    await self.open_menu(self.PRIVACY)
                await self.wait(predicate)
        finally:
            await self.close_menu()
        if not await self.d.on_temporary_page():
            raise ModeUnavailable("Temporary chat lost")
