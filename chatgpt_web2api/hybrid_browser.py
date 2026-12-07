"""One persistent profile, with graphical sign-in available on demand."""
import asyncio
import os
import signal
import sys
import time
from pathlib import Path
import aiohttp
from .config import Config
from .server_login import run_login, session_target, stop_process, cdp_command


class LoginRequired(RuntimeError):
    pass


async def close_browser(chrome, port):
    if chrome.returncode is not None:
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as http:
            async with http.get(f"http://127.0.0.1:{port}/json/version") as r:
                endpoint = (await r.json())["webSocketDebuggerUrl"]
        try:
            await cdp_command(endpoint, "Browser.close")
        except Exception:
            pass
        await asyncio.wait_for(chrome.wait(), 10)
    except Exception:
        await stop_process(chrome)


async def headless():
    cfg = Config.load()
    port = cfg.chrome.cdp_port
    chrome = await asyncio.create_subprocess_exec(
        cfg.chrome.chrome_path, f"--remote-debugging-port={port}",
        f"--user-data-dir={cfg.chrome.user_data_dir}",
        "--headless=new", "--no-first-run", "--no-default-browser-check",
        "--window-size=1280,900", *cfg.chrome.extra_args,
        "https://chatgpt.com/?model=auto",
    )
    api = None
    try:
        deadline = time.monotonic() + 55
        target = None
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
            while time.monotonic() < deadline:
                if chrome.returncode is not None:
                    raise RuntimeError("Headless browser exited")
                try:
                    target = await session_target(http, port, require_composer=True)
                    if target:
                        break
                except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
                    pass
                await asyncio.sleep(1)
        if not target:
            raise LoginRequired("Sign-in or verification required")
        print("Headless browser ready; no graphical services running.", flush=True)
        api = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "chatgpt_web2api", "start",
            "--host", "0.0.0.0", "--port", "8080", "--cdp-port", str(port),
            env={**os.environ, "W2A_EXISTING_TARGET": target["id"],
                 "W2A_TAB_MODE": "adopt", "W2A_HEADLESS": "1", "W2A_REQUIRE_API_KEY": "1"},
        )
        tasks = [asyncio.create_task(p.wait()) for p in (chrome, api)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            raise RuntimeError("Browser or API exited")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        if api is not None:
            await stop_process(api)
        await close_browser(chrome, port)


async def run():
    marker = Path(os.environ["RUNTIME_DIRECTORY"]) / "request-graphical"
    if marker.exists():
        marker.unlink()
        await run_login(persistent_password=True)
    try:
        await headless()
    except LoginRequired:
        print("Open noVNC to sign in or complete verification manually.", flush=True)
        await run_login(persistent_password=True)
        await headless()


async def main():
    task = asyncio.create_task(run())
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    loop.add_signal_handler(signal.SIGINT, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        loop.remove_signal_handler(signal.SIGINT)
