"""Local Chromium fixture. No external website or generation."""
import asyncio, json, os, shutil, tempfile
from aiohttp import web, ClientSession
import websockets
from chatgpt_web2api.turn_dom import probe
async def main():
 app=web.Application()
 app.router.add_get('/{tail:.*}',lambda req:web.Response(text='<html><body></body></html>',content_type='text/html'))
 runner=web.AppRunner(app);await runner.setup();await web.TCPSite(runner,'127.0.0.1',8888).start()
 path=tempfile.mkdtemp()
 chrome=await asyncio.create_subprocess_exec(shutil.which('chromium') or shutil.which('chromium-browser'),'--headless','--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--remote-debugging-port=9223','--user-data-dir='+path,'about:blank',stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
 try:
  async with ClientSession() as h:
   for _ in range(50):
    try:
     async with h.get('http://127.0.0.1:9223/json/list') as r:pages=await r.json()
     break
    except Exception:await asyncio.sleep(.2)
   else:raise RuntimeError('Chromium not ready')
  async with websockets.connect(next(x['webSocketDebuggerUrl'] for x in pages if x['type']=='page'),max_size=100*1024*1024) as w:
   mid=0
   async def call(method,params):
    nonlocal mid
    mid+=1;await w.send(json.dumps(dict(id=mid,method=method,params=params)))
    async with asyncio.timeout(5):
     while True:
      m=json.loads(await w.recv())
      if m.get('id')==mid:
       if 'error' in m or 'exceptionDetails' in m.get('result',{}):raise RuntimeError(m)
       return m.get('result',{})
   async def js(e):
    return (await call('Runtime.evaluate',dict(expression=e,returnByValue=True))).get('result',{}).get('value')
   await call('Page.navigate',{'url':'http://127.0.0.1:8888/c/one'})
   for _ in range(30):
    if await js('location.pathname')=='/c/one':break
    await asyncio.sleep(.1)
   base=dict(path='/c/one',origin='http://127.0.0.1:8888',temporary=True,keys=[])
   def markup(body,user='fixture prompt',key='fresh'):
    return '<main><div data-turn-key="'+key+'"><div data-talvt-turn-state="complete"><div data-message-author-role="user" data-message-id="u1">'+user+'</div>'+body+'</div></div></main>'
   body='<div data-chatgpt-assistant-response><div data-response-body><p>146</p></div></div>'
   async def check(label,html,b=base,key=None,uuid='u1',text=None,error=None):
    await js('document.body.innerHTML='+json.dumps(html))
    val=json.loads(await js(probe(b,'fixture prompt',key,uuid)))
    assert val.get('text')==text and val.get('error')==error,(label,val)
    print(label,'PASS',flush=True)
   await check('new visible response body',markup(body),text='146')
   await check('wrong prompt rejected',markup(body,'different'))
   await check('wrong UUID rejected',markup(body),uuid='u2')
   await check('old key rejected',markup(body),b={**base,'keys':['fresh']})
   await check('different pinned key rejected',markup(body),key='other')
   await check('different conversation rejected',markup(body),b={**base,'path':'/c/other'},error='active conversation changed')
   await check('hidden response not returned',markup(body.replace('data-response-body','data-response-body style="display:none"')),text='')
   await check('legacy markdown still works',markup('<div class="markdown">legacy</div>'),text='legacy')
   # A URL change is accepted ONLY when the previously pinned user turn
   # is still uniquely present in the same temporary document.
   await js("history.replaceState(null,'','/c/one?temporary-chat=true')")
   document=await js("performance.timeOrigin")
   oldbase={**base,'path':'/c/other','document':document}
   good=markup(body).replace('data-message-author-role="user"','data-accepted-prompt-id="anchor1" data-message-author-role="user"')
   await js('document.body.innerHTML='+json.dumps(good))
   async def anchor_check(label,b,key,anchor,expect_text=None,expect_error=None):
    val=json.loads(await js(probe(b,'fixture prompt',key,'u1',anchor)))
    assert val.get('text')==expect_text and val.get('error')==expect_error,(label,val)
    print(label,'PASS',flush=True)
   await anchor_check('same temporary turn across URL transition',oldbase,'fresh','anchor1',expect_text='146')
   await anchor_check('wrong prompt identity rejected',oldbase,'fresh','anchor2',expect_error='active conversation changed')
   await anchor_check('missing pinned key rejected',oldbase,None,'anchor1',expect_error='active conversation changed')
   await anchor_check('different pinned key rejected across URL change',oldbase,'other','anchor1',expect_error='active conversation changed')
   await anchor_check('different document rejected',dict(oldbase,document=document-1),'fresh','anchor1',expect_error='active conversation changed')
   await anchor_check('saved conversation mismatch rejected',dict(oldbase,temporary=False),'fresh','anchor1',expect_error='active conversation changed')
   await js("history.replaceState(null,'','/c/one')")
   await anchor_check('temporary flag lost rejected',oldbase,'fresh','anchor1',expect_error='active conversation changed')


   # Test the actual changed expressions in isolated Chromium. Only the
   # expected origin is replaced for this localhost-only fixture.
   from chatgpt_web2api.dom_function_submit import expression
   from chatgpt_web2api.dom_wait import observer_expression
   from chatgpt_web2api.spa_navigation import blank_predicate
   await js("history.replaceState(null,'','/')")
   html='<form><div contenteditable="true" role="textbox" id="prompt-textarea" style="width:300px;height:80px">fixture</div><button type="button" data-testid="send-button">Send</button></form>'
   await js('document.body.innerHTML='+json.dumps(html))
   await js("window.fixtureClicks=0;document.querySelector('button').addEventListener('click',()=>window.fixtureClicks++);document.querySelector('#prompt-textarea').focus()")
   data={"editor":"#prompt-textarea","testId":"[data-testid=send-button]","label":"button[aria-label=Send]","submit":"button[type=submit]"}
   send=expression(data).replace("https://chatgpt.com","http://127.0.0.1:8888")
   await call("Page.bringToFront",{})
   await call("Emulation.setFocusEmulationEnabled",{"enabled":True})
   print(await js("JSON.stringify({origin:location.origin,focus:document.hasFocus(),visibility:document.visibilityState,editor:!!document.querySelector('form'),hit:document.elementFromPoint(25,100)?.tagName})"),flush=True)
   assert await js(send)=="activated"
   assert await js("window.fixtureClicks")==1
   await js("document.querySelector('button').disabled=true")
   assert await js(send)=="unsupported"
   assert await js("window.fixtureClicks")==1
   await js("document.querySelector('button').disabled=false;document.body.insertAdjacentHTML('beforeend','<div id=challenge-form></div>')")
   assert await js(send)=="unsupported"
   assert await js("window.fixtureClicks")==1
   print("Single DOM activation, disabled and challenge refusal PASS",flush=True)
   await js("document.querySelector('#challenge-form').remove();document.querySelector('#prompt-textarea').textContent='';document.body.insertAdjacentHTML('beforeend','<div data-turn-key=old></div>')")
   pred=blank_predicate(False,None).replace("https://chatgpt.com","http://127.0.0.1:8888")
   assert await js("("+pred+")()") is False
   await js("setTimeout(()=>document.querySelector('[data-turn-key]').remove(),150)")
   val=(await call("Runtime.evaluate",{"expression":observer_expression(pred,1500,coalesce=True),"returnByValue":True,"awaitPromise":True})).get("result",{}).get("value")
   assert val is True
   print("Strict blank and coalesced readiness PASS",flush=True)

   # Exercise actual archive-first rich-draft recovery with local Chromium.
   from pathlib import Path
   from unittest.mock import patch
   from chatgpt_web2api import draft_recovery as dr
   local="http://127.0.0.1:8888"
   class LocalDriver:
    has_owned_target=True
    async def _js_strict(self,expr,timeout=8):
     v=(await call("Runtime.evaluate",dict(expression=expr.replace("https://chatgpt.com",local),returnByValue=True,awaitPromise=True))).get("result",{}).get("value")
     return v
    async def _cdp(self,method,params,**kwargs):
     return {"result":await call(method,params)}
   d=LocalDriver()
   archive_root=Path(path)/"fixture-archives"
   original_archive=dr.archive_extended
   rich="<p>"+("fixture text "*2200)+"<span contenteditable='false'><svg width='10' height='10'><path d='M0 0 L1 1'/></svg></span></p>"
   async def fill(fragment,extra=""):
    await js("document.body.innerHTML="+json.dumps('<button aria-label="Select ChatGPT model">Model</button><form><div contenteditable="true" role="textbox" id="prompt-textarea" style="width:300px;min-height:80px">'+fragment+'</div>'+extra+'</form>'))
   await fill(rich)
   snap=(await dr.inspect_fresh_or_draft(d,False))["draft"]
   assert snap["kind"]=="extended" and len(snap["raw"])>22000
   with patch.object(dr,"enabled",return_value=True),patch.object(dr,"archive_extended",side_effect=lambda s,t:original_archive(s,t,archive_root)):
    assert await dr.recover_plain_draft(d,False,snapshot=snap,identity_check=lambda:None)
    assert (await dr.inspect_fresh_or_draft(d,False))["blank"]
    saved=list(archive_root.glob("extended-*.json"))
    assert len(saved)==1 and saved[0].stat().st_mode&0o777==0o600
    archived=json.loads(saved[0].read_text())
    assert archived["html"]==snap["html"] and archived["raw"]==snap["raw"]
    # Reappearance of the identical draft doesn't create duplicate archives.
    await fill(rich)
    assert await dr.recover_plain_draft(d,False,identity_check=lambda:None)
    assert len(list(archive_root.glob("extended-*.json")))==1
    await fill("<p>"+("fixture "*65000)+"</p>")
    assert await dr.recover_plain_draft(d,False,identity_check=lambda:None)
    assert (await dr.inspect_fresh_or_draft(d,False))["blank"]
    # Change after the original snapshot must fail closed.
    await fill(rich)
    prior=(await dr.inspect_fresh_or_draft(d,False))["draft"]
    await js("document.querySelector('#prompt-textarea p').append('changed')")
    assert not await dr.recover_plain_draft(d,False,snapshot=prior,identity_check=lambda:None)
    assert await js("document.querySelector('#prompt-textarea').textContent.endsWith('changed')")
    # Non-owned target cannot clear extended content.
    d.has_owned_target=False
    assert not await dr.recover_plain_draft(d,False,identity_check=lambda:None)
    d.has_owned_target=True
    for extra in ('<span data-testid="attachment">file</span>','<div data-testid="stop-button"></div>','<div data-message-author-role="user"></div>'):
     await fill(rich,extra)
     state=await dr.inspect_fresh_or_draft(d,False)
     assert not state["blank"] and state["draft"] is None
    await fill(rich+"<img src='data:image/png;base64,AA=='>")
    assert (await dr.inspect_fresh_or_draft(d,False))["draft"] is None
   print("Extended rich draft: archive, exact clear, deduplication, changed snapshot and unsafe guards PASS",flush=True)

 finally:
  chrome.terminate();await chrome.wait();await runner.cleanup();shutil.rmtree(path,ignore_errors=True)
if __name__ == "__main__":
    asyncio.run(main())
