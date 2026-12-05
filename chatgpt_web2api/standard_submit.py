"""Use only the public HTML form submission contract, with no private React hooks."""
import json
from .selectors import visible_editor

def expression(locator_data):
    editor=visible_editor("__D.editor")
    # Require the exact same visible, enabled send control used by the mouse
    # path. A non-native button has no standard submission contract.
    return """(__D=>{const editor="""+editor+""";
      if(location.origin!=='https://chatgpt.com'||!editor)return 'unsupported';
      const form=editor.closest('form');
      if(!form||typeof form.requestSubmit!=='function')return 'unsupported';
      const button=[...document.querySelectorAll(__D.testId)].find(b=>{
        if(b.form!==form||b.type!=='submit'||b.matches(':disabled,[aria-disabled=true],[data-testid=stop-button]'))return false;
        const r=b.getBoundingClientRect();
        return r.width>0&&r.height>0&&b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      });
      if(!button||!form.checkValidity())return 'unsupported';
      form.requestSubmit(button);
      return 'submitted';
    })("""+json.dumps(locator_data)+")"

async def submit_if_supported(driver,locator_data):
    # The side effect must never be automatically replayed after a socket error.
    # A fallback is allowed only after an explicit pre-dispatch unsupported result.
    from .cdp_driver import SendReadinessError
    response=await driver._cdp("Runtime.evaluate",{
        "expression":expression(locator_data),"returnByValue":True,
        "awaitPromise":False,"timeout":5000
    },timeout=6,_retry=False)
    result=response.get("result",{})
    if "error" in response or result.get("exceptionDetails"):
        raise SendReadinessError("Standard submission outcome uncertain")
    value=result.get("result",{}).get("value")
    if value=="submitted":return True
    if value=="unsupported":return False
    raise SendReadinessError("Standard submission outcome unknown")
