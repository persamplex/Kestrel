"""Bounded asynchronous CDP pipe, exclusively for the owned local fixture."""
import asyncio
import json
import os
import shutil

class Pipe:
    def __init__(self):
        self.seq=0
        self.pending={}
        self.events={}
        self.proc=None
        self.write_fd=None
        self.transport=None
        self.task=None
        self.healthy=False
        self.write_lock=asyncio.Lock()

    def _fail(self):
        self.healthy=False
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("browser pipe unavailable"))

    async def start(self,path):
        chromium=shutil.which("chromium")
        if not chromium:
            raise RuntimeError("chromium unavailable")
        r,w=os.pipe()
        r2,w2=os.pipe()
        try:
            self.proc=await asyncio.create_subprocess_exec(
                "bash","-c",'exec 3<&"$1" 4>&"$2"; shift 2; exec "$@"',
                "pipe",str(r),str(w2),chromium,"--headless","--no-sandbox",
                "--disable-gpu","--disable-dev-shm-usage","--disable-background-networking",
                "--no-first-run","--remote-debugging-pipe","--user-data-dir="+str(path),
                "about:blank",pass_fds=(r,w2),stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
        except BaseException:
            os.close(w)
            os.close(r2)
            raise
        finally:
            os.close(r)
            os.close(w2)
        self.write_fd=w
        os.set_blocking(w,False)
        self.reader=asyncio.StreamReader(limit=16*1024*1024)
        self.readfile=os.fdopen(r2,"rb",buffering=0)
        self.transport,_=await asyncio.get_running_loop().connect_read_pipe(
            lambda:asyncio.StreamReaderProtocol(self.reader),self.readfile)
        self.healthy=True
        self.task=asyncio.create_task(self.read())
        await self.cmd("Browser.getVersion",timeout=15)

    async def read(self):
        try:
            while True:
                data=await self.reader.readuntil(b"\0")
                result=json.loads(data[:-1])
                if "id" in result:
                    fut=self.pending.get(result["id"])
                    if fut and not fut.done():
                        fut.set_result(result)
                else:
                    q=self.events.get(result.get("sessionId"))
                    if q is not None:
                        q.put_nowait(result)
        except (Exception,asyncio.CancelledError):
            self._fail()

    async def _write(self,data):
        async with self.write_lock:
            if not self.healthy:
                raise RuntimeError("browser pipe unavailable")
            loop=asyncio.get_running_loop()
            offset=0
            try:
                while offset<len(data):
                    try:
                        n=os.write(self.write_fd,data[offset:])
                        if not n:
                            raise RuntimeError("browser pipe unavailable")
                        offset+=n
                    except BlockingIOError:
                        ready=loop.create_future()
                        def wake():
                            if not ready.done(): ready.set_result(None)
                        loop.add_writer(self.write_fd,wake)
                        try: await ready
                        finally: loop.remove_writer(self.write_fd)
            except BaseException:
                # A partially written frame makes subsequent commands unsafe.
                if offset or not self.healthy:
                    self._fail()
                raise

    async def cmd(self,method,params=None,sid=None,timeout=15):
        if not self.healthy:
            raise RuntimeError("browser pipe unavailable")
        self.seq+=1
        mid=self.seq
        msg=dict(id=mid,method=method,params=params or {})
        if sid: msg["sessionId"]=sid
        fut=asyncio.get_running_loop().create_future()
        self.pending[mid]=fut
        try:
            async with asyncio.timeout(timeout):
                await self._write(json.dumps(msg).encode()+b"\0")
                result=await fut
            if "error" in result:
                raise RuntimeError("browser command failed")
            return result.get("result",{})
        finally:
            self.pending.pop(mid,None)
            if fut.done() and not fut.cancelled():
                fut.exception()
            else:
                fut.cancel()

    async def stop(self):
        if self.healthy:
            try: await self.cmd("Browser.close",timeout=3)
            except Exception: pass
        self._fail()
        if self.write_fd is not None:
            os.close(self.write_fd)
            self.write_fd=None
        if self.proc is not None:
            try: await asyncio.wait_for(self.proc.wait(),5)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        if self.transport is not None:
            self.transport.close()
