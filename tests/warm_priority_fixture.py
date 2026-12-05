"""Controlled queue contention fixture; NOT an upstream model benchmark."""
import asyncio
import json
import statistics
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from chatgpt_web2api import __version__
from chatgpt_web2api.api_server import APIServer

@asynccontextmanager
async def fake_lock(*args, **kwargs):
    yield

async def run_one(delay_ms, warm_ms=200):
    async def prepare(*args):
        await asyncio.sleep(warm_ms / 1000)
    s = SimpleNamespace(_request_queue=asyncio.Lock(), _request_count=1,
                        _warm_idle_seconds=.300,
                        _kestrel=SimpleNamespace(inflight=0), _cdp_port=9222,
                        _prepare_warm_shadow=prepare)
    with patch("chatgpt_web2api.api_server.MutationLock", fake_lock):
        t = asyncio.create_task(APIServer._warm_shadow(s, "instant", 1))
        await asyncio.sleep(delay_ms / 1000)
        s._request_count=2
        s._kestrel.inflight=1
        start=time.monotonic()
        async with s._request_queue:
            waited=(time.monotonic()-start)*1000
        await t
    return round(waited, 3)

async def main():
    rows=[await run_one(20) for _ in range(10)]
    print(json.dumps({"version":__version__,"fixture":"foreground arrival after 20ms, synthetic warm job 200ms","samples_ms":rows,"median_ms":round(statistics.median(rows),3),"max_ms":max(rows)}))

if __name__=="__main__":
    asyncio.run(main())
