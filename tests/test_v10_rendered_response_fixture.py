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
  async with websockets.connect(next(x['webSocketDebuggerUrl'] for x in pages if x['type']=='page')) as w:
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

 finally:
  chrome.terminate();await chrome.wait();await runner.cleanup();shutil.rmtree(path,ignore_errors=True)
if __name__ == "__main__":
    asyncio.run(main())
