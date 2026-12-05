"""Loopback HTTP benchmark with deterministic synthetic generation. No external service."""
import asyncio, json, math, time
from unittest.mock import patch, AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.cdp_driver import StreamChunk
from chatgpt_web2api.config import Config
from chatgpt_web2api import __version__

class Driver:
    _current_conv_id = None
    async def navigate_new_chat(self, **kw): pass
    async def send_and_stream(self, *args, **kw):
        await asyncio.sleep(.035)
        yield StreamChunk(delta="PO")
        await asyncio.sleep(.015)
        yield StreamChunk(delta="NG")
        yield StreamChunk(delta="",finish_reason="stop")

def stats(xs):
    xs=sorted(xs)
    return {"n":len(xs),"p50_ms":round(xs[math.ceil(.5*len(xs))-1],3),"p95_ms":round(xs[math.ceil(.95*len(xs))-1],3)} if xs else {"n":0}

async def main():
    cfg=Config()
    cfg.server.require_api_key=True
    cfg.server.api_keys=["local-fixture"]
    api=APIServer(cfg,Driver())
    headers={"Authorization":"Bearer local-fixture"}
    async with TestClient(TestServer(api.app)) as client:
        async def run(stream=False):
            start=time.monotonic()
            async with client.post("/v1/chat/completions",headers=headers,json={"messages":[{"role":"user","content":"fixture"}],"stream":stream}) as resp:
                if resp.status==200:
                    if stream:
                        body=await resp.text()
                        assert "PO" in body and "NG" in body and "[DONE]" in body,body
                    else:
                        body=await resp.json()
                        assert body["choices"][0]["message"]["content"]=="PONG",body
                else:
                    body=await resp.json()
                    assert body["error"]["code"]=="queue_full",body
                return resp.status,(time.monotonic()-start)*1000
        with patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock()
            await run()
            await run(stream=True)
            sequential=[await run() for _ in range(30)]
            burst=await asyncio.gather(*(run() for _ in range(16)))
        out={"version":__version__,"sequential":stats([t for s,t in sequential if s==200]),"burst_accepted":stats([t for s,t in burst if s==200]),"burst_rejected":stats([t for s,t in burst if s!=200])}
        if hasattr(api,"_kestrel"):
            async with client.get("/metrics",headers=headers) as resp:
                assert resp.status==200
                out["metrics"]=await resp.json()
        print(json.dumps(out,indent=2))
if __name__=="__main__": asyncio.run(main())
