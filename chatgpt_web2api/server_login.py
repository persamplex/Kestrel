"""Run a temporary remote browser and hand its profile back to the API service."""

import asyncio
import json
import os
import secrets
import signal
import stat
import string
import sys
from tempfile import NamedTemporaryFile
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .config import Config
from .selectors import selectors, visible_editor

LOGIN_TIMEOUT = 900
VNC_PORT = 5908
WEB_PORT = 6080
def live_renderer_flags(config, *, keep_browser):
    """Prioritize rendering in the dedicated persistent API browser only."""
    if not keep_browser or os.getenv("KESTREL_LIVE_RENDERER_PRIORITY","1")!="1":
        return []
    flags=("--disable-background-timer-throttling",
           "--disable-renderer-backgrounding",
           "--disable-backgrounding-occluded-windows")
    # Keep explicit operator options authoritative.
    existing={a.split("=",1)[0] for a in config.chrome.extra_args}
    return [flag for flag in flags if flag not in existing]


SESSION_CHECK = """(async () => {
    if (location.origin !== "https://chatgpt.com") return false;
    const response = await fetch("/api/auth/session", {cache: "no-store"});
    if (!response.ok) return false;
    const session = await response.json();
    return typeof session.accessToken === "string" && session.accessToken.length > 100;
})()"""


async def cdp_command(ws_url, method, params=None):
    """Issue a single CDP command to a local Chrome target."""
    endpoint = urlsplit(ws_url)
    if endpoint.scheme != "ws" or endpoint.hostname != "127.0.0.1":
        raise ValueError("Unexpected Chrome debugger endpoint")
    async with asyncio.timeout(8):
        async with connect(ws_url) as websocket:
            await websocket.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
            while True:
                result = json.loads(await websocket.recv())
                if result.get("id") == 1:
                    return result.get("result", {})


async def session_target(http, port, *, require_composer=False):
    expression = """(() => {
        if (location.origin !== "https://chatgpt.com" || document.readyState !== "complete") return false;
        const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== "hidden");
        const login = [...document.querySelectorAll('button, a, [role="button"], [data-testid*="login"], [data-testid*="log-in"]')].some(e =>
            visible(e) && (/^(log in|login|sign in|ورود)$/i.test((e.innerText || e.getAttribute("aria-label") || "").trim()) ||
            /login|log-in|sign-in/i.test(e.getAttribute("data-testid") || "") ||
            /\/auth\/login|\/login(?:[/?#]|$)/i.test(e.getAttribute("href") || "")));
        const shell = document.querySelector('main, [role="main"]');
        return !!shell && shell.getClientRects().length > 0 && !login;
    })()"""
    async with http.get(f"http://127.0.0.1:{port}/json/list") as response:
        pages = await response.json(content_type=None)
    for page in pages:
        if page.get("type") == "page" and urlsplit(page.get("url", "")).netloc == "chatgpt.com":
            result = await cdp_command(page["webSocketDebuggerUrl"], "Runtime.evaluate", {
                "expression": expression, "awaitPromise": True, "returnByValue": True,
            })
            if result.get("result", {}).get("value") is True:
                return page
    return None


async def session_ready(http, port):
    return await session_target(http, port) is not None


async def stop_process(process):
    if process.returncode is None:
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), 5)
        except ProcessLookupError:
            pass
        except TimeoutError:
            process.kill()
            await process.wait()


async def start_xvnc(runtime_dir, password):
    """Run a password-protected virtual X display inside Docker."""
    display = ":99"
    authority = runtime_dir / "Xauthority"
    authority.touch(mode=0o600)
    env = os.environ
    env["DISPLAY"] = display
    env["XAUTHORITY"] = str(authority)
    auth = await asyncio.create_subprocess_exec(
        "xauth", "add", display, ".", secrets.token_hex(16),
    )
    if await auth.wait():
        raise RuntimeError("Could not configure X display authentication")
    vnc_auth = runtime_dir / "vnc-auth"
    with vnc_auth.open("wb") as target:
        generator = await asyncio.create_subprocess_exec(
            "tigervncpasswd", "-f", stdin=asyncio.subprocess.PIPE, stdout=target,
        )
        await generator.communicate(password.encode() + b"\n")
    if generator.returncode:
        raise RuntimeError("Could not configure VNC authentication")
    return await asyncio.create_subprocess_exec(
        "Xtigervnc", display, "-geometry", "1280x900", "-depth", "24",
        "-nolisten", "tcp", "-localhost", "yes", "-rfbport", str(VNC_PORT),
        "-SecurityTypes", "VncAuth", "-PasswordFile", str(vnc_auth), "-auth", str(authority),
    )


async def wait_for_xvnc(process):
    async with asyncio.timeout(15):
        while process.returncode is None:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)
                try:
                    if (await asyncio.wait_for(reader.readexactly(12), 2)).startswith(b"RFB "):
                        return
                finally:
                    writer.close()
                    await writer.wait_closed()
            except (OSError, EOFError, TimeoutError):
                await asyncio.sleep(0.3)
    raise RuntimeError("TigerVNC exited before the display was ready")


def novnc_url(origin):
    origin = origin or f"http://127.0.0.1:{WEB_PORT}"
    url = urlsplit(origin)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment
            or any(char.isspace() or not char.isprintable() for char in origin)):
        raise ValueError("W2A_NOVNC_ORIGIN must be an HTTP(S) origin without credentials or a path")
    return f"{url.scheme}://{url.netloc}/vnc.html?autoconnect=1"


def vnc_password(path, *, persistent):
    def generate():
        return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))

    if not persistent:
        password = generate()
        path.write_text(password + "\n")
        return password

    if not path.exists():
        # Publish a complete credential without replacing a password created
        # by a previous invocation or another process.
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="ascii") as pending:
            pending.write(generate() + "\n")
            pending.flush()
            try:
                os.link(pending.name, path)
            except FileExistsError:
                pass

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as saved:
        info = os.fstat(saved.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError("noVNC password file must be owned by the runtime user with mode 0600")
        password = saved.read(10)
    if len(password) != 9 or not password.endswith(b"\n") or not password[:-1].isalnum():
        raise RuntimeError("Invalid persisted noVNC password file")
    return password[:-1].decode("ascii")


async def forward_chromium_stderr(stream):
    while True:
        line = await stream.readline()
        if not line:
            return
        if b"gpu/command_buffer/service/context_group.cc:" in line and (b"WebGL2 blocklisted" in line or b"WebGL1 blocklisted" in line):
            continue
        sys.stderr.buffer.write(line)
        sys.stderr.buffer.flush()


async def run_login(*, keep_browser=False, persistent_password=False):
    profile = Path(os.environ["W2A_USER_DATA_DIR"])
    runtime_dir = Path(os.environ["RUNTIME_DIRECTORY"])
    password_file = runtime_dir / "password"
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    debugger_file = profile / "DevToolsActivePort"
    debugger_file.unlink(missing_ok=True)
    persistent = keep_browser or persistent_password
    password = vnc_password(password_file, persistent=persistent)

    config = Config.load()
    web_host = os.getenv("W2A_LOGIN_WEB_HOST", "127.0.0.1")
    connection_url = novnc_url(os.getenv("W2A_NOVNC_ORIGIN"))
    processes = []
    chrome_stderr_task = None
    port = config.chrome.cdp_port if keep_browser else 0
    home = "https://chatgpt.com/?model=auto" if keep_browser else "https://chatgpt.com/"
    browser_path = None
    try:
        xvnc = os.getenv("W2A_LOGIN_XVNC") == "1"
        if xvnc:
            server = await start_xvnc(runtime_dir, password)
            processes.append(server)
            await wait_for_xvnc(server)
        chrome = await asyncio.create_subprocess_exec(
            config.chrome.chrome_path, f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--start-maximized", "--disable-3d-apis", "--disable-webgl", "--disable-webgl2",
            *live_renderer_flags(config,keep_browser=keep_browser), *config.chrome.extra_args, home,
            stderr=asyncio.subprocess.PIPE,
        )
        processes.append(chrome)
        chrome_stderr_task = asyncio.create_task(forward_chromium_stderr(chrome.stderr))
        if not xvnc:
            processes.append(await asyncio.create_subprocess_exec(
                "x11vnc", "-localhost", "-rfbport", str(VNC_PORT), "-passwdfile",
                str(password_file), "-forever", "-shared", "-noremote",
            ))
        processes.append(await asyncio.create_subprocess_exec(
            "websockify", "--web=/usr/share/novnc", f"{web_host}:{WEB_PORT}",
            f"127.0.0.1:{VNC_PORT}",
        ))

        print(f"noVNC: {connection_url}", flush=True)
        print(f"noVNC password is available in {password_file}", flush=True)

        async with asyncio.timeout(None if keep_browser else LOGIN_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as http:
                while True:
                    if any(process.returncode is not None for process in processes):
                        raise RuntimeError("A browser login process exited before sign-in")
                    try:
                        if not keep_browser:
                            port_text, browser_path = debugger_file.read_text().splitlines()[:2]
                            port = int(port_text)
                        target = await session_target(http, port, require_composer=keep_browser)
                        if target:
                            break
                    except (FileNotFoundError, ValueError, TimeoutError, aiohttp.ClientError, WebSocketException):
                        pass
                    await asyncio.sleep(2)

        if keep_browser:
            print("ChatGPT ready. Attaching the API to the open browser tab.", flush=True)
            desktop = tuple(processes)
            pause_file = runtime_dir / "engine-paused"
            state_file = runtime_dir / "engine-state"

            def state(value):
                pending = state_file.with_suffix(".tmp")
                pending.write_text(value + "\n")
                pending.replace(state_file)

            def desktop_alive():
                if any(p.returncode is not None for p in desktop):
                    raise RuntimeError("A desktop process exited")

            while True:
                desktop_alive()
                if pause_file.exists():
                    state("paused")
                    print("ENGINE_PAUSED: Chromium and VNC remain running", flush=True)
                    while pause_file.exists():
                        desktop_alive()
                        await asyncio.sleep(.25)
                    state("starting")
                    # Reuse the original tab when still present; otherwise wait
                    # for a user-opened, signed-in ChatGPT tab without navigation.
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as http:
                        while not pause_file.exists():
                            desktop_alive()
                            try:
                                async with http.get(f"http://127.0.0.1:{port}/json/list") as resp:
                                    pages=await resp.json()
                                if any(p.get("id")==target["id"] and urlsplit(p.get("url","")).netloc=="chatgpt.com" for p in pages):
                                    break
                                candidate=await session_target(http,port,require_composer=True)
                                if candidate:
                                    target=candidate
                                    break
                            except (OSError,ValueError,TimeoutError,aiohttp.ClientError,WebSocketException):
                                pass
                            await asyncio.sleep(.5)
                    if pause_file.exists():
                        continue
                state("starting")
                api = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "chatgpt_web2api", "start", "--host", "127.0.0.1",
                    "--port", "8081", "--cdp-port", str(port),
                    env={**os.environ, "W2A_EXISTING_TARGET": target["id"], "W2A_TAB_MODE": "adopt",
                         "W2A_HEADLESS": "0", "W2A_REQUIRE_API_KEY": "1"},
                )
                processes.append(api)
                state("running")
                pausing=False
                while api.returncode is None:
                    desktop_alive()
                    if pause_file.exists() and not pausing:
                        state("pausing")
                        pausing=True
                        print("ENGINE_PAUSING: stopping API and draining workers",flush=True)
                        try:
                            api.terminate()
                        except ProcessLookupError:
                            pass
                    await asyncio.sleep(.25)
                processes.remove(api)
                if pausing:
                    print(f"ENGINE_STOPPED exit={api.returncode}",flush=True)
                else:
                    print(f"API exited ({api.returncode}); restarting API only",flush=True)
                    await asyncio.sleep(5)

        # The standalone systemd login unit hands off a persisted profile.
        try:
            await cdp_command(f"ws://127.0.0.1:{port}{browser_path}", "Browser.close")
        except ConnectionClosed:
            pass
        if await asyncio.wait_for(chrome.wait(), 20) != 0:
            raise RuntimeError("Chrome failed to close cleanly after sign-in")
        print("ChatGPT sign-in completed. Starting the API service.", flush=True)
    finally:
        for process in reversed(processes):
            await stop_process(process)
        if chrome_stderr_task is not None:
            chrome_stderr_task.cancel()
            await asyncio.gather(chrome_stderr_task, return_exceptions=True)
        if not persistent:
            password_file.unlink(missing_ok=True)
        for name in ("Xauthority", "vnc-auth"):
            (runtime_dir / name).unlink(missing_ok=True)


async def main(*, keep_browser=False):
    async def persistent():
        from .api_gateway import Gateway
        gateway=Gateway(Config.load())
        await gateway.start()
        try:
            while True:
                try:
                    await run_login(keep_browser=True)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"DESKTOP_RESTART: {type(exc).__name__}; API gateway remains live",flush=True)
                await asyncio.sleep(5)
        finally:
            await gateway.close()
    login = asyncio.create_task(persistent() if keep_browser else run_login())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, login.cancel)
    try:
        await login
    except asyncio.CancelledError:
        raise SystemExit(1) from None
    except TimeoutError:
        raise SystemExit("Browser sign-in timed out. Start the login service again.") from None


if __name__ == "__main__":
    asyncio.run(main())
