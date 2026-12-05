"""Reusable local browser-level CDP connection. No automatic command replay."""
import asyncio
import json
from urllib.parse import urlsplit
import aiohttp
import websockets


class BrowserCDPConnection:
    def __init__(self, port=9222):
        self.port = port
        self.ws = None
        self.lock = asyncio.Lock()
        self.sequence = 0
        self.connections = 0

    async def _connect(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as http:
            async with http.get(f"http://127.0.0.1:{self.port}/json/version") as r:
                r.raise_for_status()
                endpoint = (await r.json())["webSocketDebuggerUrl"]
        u = urlsplit(endpoint)
        if u.scheme != "ws" or u.hostname not in ("127.0.0.1", "localhost") or u.port != self.port:
            raise RuntimeError("Unexpected local CDP endpoint")
        self.ws = await websockets.connect(endpoint, max_size=10*1024*1024, close_timeout=1)
        self.connections += 1

    async def _discard(self):
        ws, self.ws = self.ws, None
        if ws is not None:
            await ws.close()

    async def command(self, method, params=None, timeout=10):
        async with asyncio.timeout(timeout):
            async with self.lock:
                try:
                    if self.ws is None:
                        await self._connect()
                    self.sequence += 1
                    mid = self.sequence
                    await self.ws.send(json.dumps(dict(id=mid, method=method, params=params or {})))
                    while True:
                        response = json.loads(await self.ws.recv())
                        if response.get("id") == mid:
                            return response
                except BaseException:
                    await self._discard()
                    raise

    async def close(self):
        async with self.lock:
            await self._discard()
