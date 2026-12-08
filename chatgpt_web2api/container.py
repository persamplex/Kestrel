"""Docker entry point and local readiness probe."""

import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

from .config import Config


def profile_state(config):
    return Path(config.chrome.user_data_dir).parent


def main():
    mode_file = Path("/app/kestrel-driver-mode")
    if mode_file.is_file():
        os.environ.setdefault("KESTREL_ASYNC_DRIVER_QUEUE", mode_file.read_text().strip())
    # Local deployment opt-in; the environment can explicitly disable it.
    send_mode_file = Path("/app/kestrel-dom-send-mode")
    if send_mode_file.is_file():
        send_mode = send_mode_file.read_text().strip()
        if send_mode not in {"0", "1"}:
            raise SystemExit("Invalid local DOM send mode")
        os.environ.setdefault("W2A_DOM_FUNCTION_SEND", send_mode)
    ui_mode_file = Path("/app/kestrel-ui-mode")
    if ui_mode_file.is_file():
        ui_mode = ui_mode_file.read_text().strip()
        if ui_mode not in {"foreground", "background"}:
            raise SystemExit("Invalid local UI execution mode")
        os.environ.setdefault("KESTREL_UI_EXECUTION_MODE", ui_mode)
    config = Config.load()
    if not config.server.api_keys:
        raise SystemExit("Set W2A_API_KEYS to one or more comma-separated API keys")

    if sys.argv[1:] == ["health"]:
        runtime=profile_state(config)/".login"
        if (runtime/"engine-paused").exists() and (runtime/"engine-state").is_file() and (runtime/"engine-state").read_text().strip()=="paused":
            import socket
            with socket.create_connection(("127.0.0.1",6080),timeout=3):
                pass
            with socket.create_connection(("127.0.0.1",config.chrome.cdp_port),timeout=3):
                pass
            return
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(
            "http://127.0.0.1:8080/health",
            headers={"Authorization": f"Bearer {config.server.api_keys[0]}"},
        )
        with opener.open(request, timeout=5) as response:
            status = json.load(response)
        if (not (status["chrome_running"] and status["cdp_connected"]) or status["open_breakers"]
                or status.get("pool", {}).get("pool_closed", False)
                or ("pool" in status and status["pool"] is not None
                    and not status.get("ready", False))):
            raise SystemExit(1)
        return

    os.umask(0o077)
    runtime = profile_state(config) / ".login"
    runtime.mkdir(mode=0o700, exist_ok=True)
    os.environ["RUNTIME_DIRECTORY"] = str(runtime)
    os.environ["W2A_USER_DATA_DIR"] = config.chrome.user_data_dir
    if os.getenv("W2A_BROWSER_MODE") == "hybrid":
        from .hybrid_browser import main as hybrid_main
        asyncio.run(hybrid_main())
        return
    from .server_login import main as run_browser

    asyncio.run(run_browser(keep_browser=True))


if __name__ == "__main__":
    main()
