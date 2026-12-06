import asyncio
import json
import math
import statistics
import sys
import time
import uuid
from pathlib import Path
import aiohttp

async def main():
    n = int(sys.argv[1])
    if not 1 <= n <= 5:
        raise SystemExit("N must be between 1 and 5 for this deployment")
    key = Path("/run/secrets/fixture-key").read_text().strip()
    url = "http://127.0.0.1:8080"
    prefix = uuid.uuid4().hex
    async with aiohttp.ClientSession(
        headers={"Authorization": "Bearer " + key},
        timeout=aiohttp.ClientTimeout(total=40)
    ) as http:
        async def metrics():
            async with http.get(url + "/metrics") as r:
                r.raise_for_status()
                return await r.json()
        before = await metrics()
        if before.get("scope") != "owned-fixture":
            raise SystemExit("Unexpected endpoint scope")
        if n > before["max_tabs"] or before["owned_sessions"] + n > before["max_tabs"]:
            raise SystemExit("Not enough free fixture contexts; retry after idle TTL")
        if before["active_workers"] or before["queue_depth"]:
            raise SystemExit("Fixture already running another workload")
        peak = {"active_workers": 0, "leased_tabs": 0, "active_tabs": 0,
                "memory_ratio": before["memory_ratio"]}
        finished = asyncio.Event()
        async def sample():
            while not finished.is_set():
                try:
                    m = await metrics()
                    for k in peak:
                        peak[k] = max(peak[k], m[k])
                except Exception:
                    pass
                await asyncio.sleep(.05)
        async def job(i):
            t = time.monotonic()
            payload = {"model": "owned-fixture", "session": prefix + "_" + str(i),
                       "request_id": prefix + "_req_" + str(i), "stream": False}
            try:
                async with http.post(url + "/v1/chat/completions", json=payload) as r:
                    body = await r.json()
                    content = body.get("choices", [{}])[0].get("message", {}).get("content")
                    return {"request": i, "http": r.status,
                            "ok": r.status == 200 and content == "fixture-ok",
                            "seconds": time.monotonic() - t,
                            "error": body.get("error")}
            except Exception as exc:
                return {"request": i, "http": 0, "ok": False,
                        "seconds": time.monotonic() - t, "error": type(exc).__name__}
        sampler = asyncio.create_task(sample())
        t = time.monotonic()
        try:
            rows = await asyncio.gather(*(job(i) for i in range(1, n + 1)))
            wall = time.monotonic() - t
        finally:
            finished.set()
            await sampler
        after = await metrics()
        latencies = sorted(r["seconds"] for r in rows)
        ok = sum(r["ok"] for r in rows)
        print("===== KESTREL ASYNC / LOCAL FIXTURE (NOT REAL MODEL) =====")
        for r in rows:
            print(f"Request {r['request']}: HTTP {r['http']} | {r['seconds']:.3f}s | {'PASS' if r['ok'] else 'FAIL'}")
            if r["error"]:
                print("Error:", r["error"])
        print(f"Success: {ok}/{n}")
        print(f"Wall: {wall:.3f}s")
        print(f"P50: {statistics.median(latencies):.3f}s")
        print(f"P95: {latencies[math.ceil(.95 * n)-1]:.3f}s")
        print(f"Throughput: {ok / wall:.3f} req/s")
        print(f"Peak active workers (sampled): {peak['active_workers']}")
        print(f"Peak simultaneous leased contexts (sampled): {peak['leased_tabs']}")
        print(f"Peak simultaneous leased contexts (lifetime exact): {after.get('peak_leased_tabs', 'unavailable')}")
        print(f"New owned contexts: {after['owned_sessions'] - before['owned_sessions']}")
        print(f"Max workers: {after['max_workers']}")
        print(f"Max tabs: {after['max_tabs']}")
        print(f"Peak sampled RAM ratio: {100*peak['memory_ratio']:.1f}%")
        print("Fixture result:", "PASS" if ok == n else "FAIL")
        if ok != n:
            raise SystemExit(1)

asyncio.run(main())
