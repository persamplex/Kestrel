"""Bounded paired comparison on an owned synthetic Chromium fixture only.

Run with network disabled. No external URL, login profile, or model input.
"""
import asyncio
import json
import secrets
import statistics
import tempfile
import time
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
from labs.owned_async.browser import LocalBrowser
from labs.owned_async.dynamic_pool import DynamicPool
from labs.owned_async.engine import Dispatcher
from labs.owned_async.memory_budget import memory_ratio
from labs.owned_async.service_0424 import HTML, MODEL, make_app, settings


async def scenario():
    key = secrets.token_urlsafe(32).encode()
    headers = {"Authorization": "Bearer " + key.decode()}
    cfg = settings()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        (path / "fixture.html").write_text(HTML)
        browser = LocalBrowser(path)
        await browser.start()
        pool = DynamicPool(browser, capacity=2, warm_spares=2,
                           idle_seconds=300, memory_ratio=memory_ratio)
        try:
            async with Dispatcher(workers=2, min_workers=1, queue_limit=8,
                                  queue_timeout=15, pressure=memory_ratio) as engine:
                await pool.wait_ready(timeout=20)
                async with TestClient(TestServer(make_app(key, cfg, browser, pool, engine))) as client:
                    async def post(session, request_id):
                        start = time.monotonic()
                        body = {"model": MODEL, "session": session, "request_id": request_id,
                                "messages": [{"role": "user", "content": "synthetic fixture question"}],
                                "stream": False}
                        async with client.post("/v1/chat/completions", json=body, headers=headers) as response:
                            result = await response.json()
                            ok = response.status == 200 and result["choices"][0]["message"]["content"] == "fixture-ok"
                            return {"http": response.status, "ok": ok,
                                    "ms": round((time.monotonic()-start)*1000, 3)}

                    # Reserve both owned contexts before measuring. Same input
                    # text is not an identity; fixture session and request ID
                    # have distinct roles. Replaying a request ID is forbidden.
                    first_ids = [secrets.token_hex(16) for _ in range(2)]
                    for session, rid in zip(("a", "b"), first_ids):
                        assert (await post(session, rid))["ok"]
                    results = []
                    for _ in range(3):
                        for mode in ("same_session", "independent_sessions"):
                            engine.peak_active_workers = 0
                            pool.peak_leased = 0
                            sessions = ("a", "a" if mode == "same_session" else "b")
                            start = time.monotonic()
                            rows = await asyncio.gather(*(post(s, secrets.token_hex(16)) for s in sessions))
                            wall = (time.monotonic() - start) * 1000
                            expected = 1 if mode == "same_session" else 2
                            assert all(r["ok"] for r in rows)
                            assert engine.peak_active_workers == expected
                            assert pool.peak_leased == expected
                            assert not engine.pressure and not pool.pressure
                            results.append({"mode": mode, "wall_ms": round(wall, 3),
                                            "requests": rows, "peak_active": engine.peak_active_workers,
                                            "peak_leased": pool.peak_leased})
                    duplicate = await post("a", first_ids[0])
                    assert duplicate["http"] == 409
                    assert pool.created == 2 and pool.evictions == 0
                    medians = {mode: statistics.median(r["wall_ms"] for r in results if r["mode"] == mode)
                               for mode in ("same_session", "independent_sessions")}
                    return {"scope": "owned synthetic fixture", "results": results,
                            "median_wall_ms": medians, "duplicate_http": duplicate["http"],
                            "successes_measured": 12, "warmup_successes": 2,
                            "created": pool.created, "evictions": pool.evictions}
        finally:
            await pool.close()
            await browser.stop()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(scenario()), indent=2))
