"""Local fixture transport, using Chromium's documented debugging pipe."""
import asyncio, json, os, shutil, time
class Pipe:
    def __init__(self):
        self.seq=0; self.pending={}; self.events={}; self.proc=None
    async def start(self,path):
        r,w=os.pipe(); r2,w2=os.pipe()
        try:
            self.proc=await asyncio.create_subprocess_exec("bash","-c",
              'exec 3<&"$1" 4>&"$2"; shift 2; exec "$@"', "pipe",str(r),str(w2),
              shutil.which("chromium"),"--headless","--no-sandbox","--disable-gpu",
              "--disable-dev-shm-usage","--disable-background-networking","--no-first-run",
              "--remote-debugging-pipe","--user-data-dir="+str(path),"about:blank",
              pass_fds=(r,w2),stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
        finally:
            os.close(r); os.close(w2)
        self.write_fd=w
        self.reader=asyncio.StreamReader(limit=16*1024*1024)
        self.readfile=os.fdopen(r2,"rb",buffering=0)
        self.transport,_=await asyncio.get_running_loop().connect_read_pipe(lambda:asyncio.StreamReaderProtocol(self.reader),self.readfile)
        self.task=asyncio.create_task(self.read())
        await self.cmd("Browser.getVersion",timeout=15)
    async def read(self):
        try:
            while True:
                data=await self.reader.readuntil(b"\0")
                r=json.loads(data[:-1])
                if "id" in r:
                    fut=self.pending.get(r["id"])
                    if fut and not fut.done(): fut.set_result(r)
                else:
                    q=self.events.get(r.get("sessionId"))
                    if q is not None: q.put_nowait(r)
        except (EOFError,asyncio.IncompleteReadError):
            for f in self.pending.values():
                if not f.done(): f.set_exception(RuntimeError("browser pipe closed"))
    async def cmd(self,method,params=None,sid=None,timeout=15):
        self.seq+=1; mid=self.seq
        msg=dict(id=mid,method=method,params=params or {})
        if sid: msg["sessionId"]=sid
        fut=asyncio.get_running_loop().create_future()
        self.pending[mid]=fut
        try:
            os.write(self.write_fd,json.dumps(msg).encode()+b"\0")
            r=await asyncio.wait_for(fut,timeout)
            if "error" in r: raise RuntimeError(r["error"])
            return r.get("result",{})
        finally: self.pending.pop(mid,None)
    async def stop(self):
        try: await self.cmd("Browser.close",timeout=3)
        except Exception: pass
        os.close(self.write_fd)
        try: await asyncio.wait_for(self.proc.wait(),5)
        except TimeoutError:
            self.proc.kill(); await self.proc.wait()
        self.task.cancel()
        await asyncio.gather(self.task,return_exceptions=True)
        self.transport.close()
