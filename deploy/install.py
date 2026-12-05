"""Install or update ChatGPT-Web2API on a Debian/Ubuntu VPS."""

import argparse
import os
import pwd
import secrets
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener, urlopen

REPO = Path(__file__).resolve().parents[1]
SERVICE = "chatgpt-web2api"
LOGIN_SERVICE = f"{SERVICE}-login"
ENV_FILE = Path(f"/etc/{SERVICE}.env")
STATE = Path(f"/var/lib/{SERVICE}")
VENV = Path(f"/opt/{SERVICE}/venv")
PASSWORD_FILE = Path(f"/run/{LOGIN_SERVICE}/password")


def run(*args):
    subprocess.run(args, check=True)


def install():
    distro = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
    if distro.get("ID", "").strip('"') not in {"debian", "ubuntu"}:
        raise SystemExit("Use this installer on Debian or Ubuntu with Python 3.12+ and systemd.")
    if not Path("/run/systemd/system").is_dir():
        raise SystemExit("The installer needs a running systemd instance.")

    apt = ("apt-get", "install", "-y")
    run("apt-get", "update")
    run(*apt, "python3-venv", "xvfb", "xauth", "x11vnc", "novnc", "websockify")
    if not any(shutil.which(browser) for browser in ("google-chrome", "google-chrome-stable", "chromium")):
        if distro["ID"].strip('"') == "debian":
            run(*apt, "chromium")
        else:
            arch = subprocess.check_output(("dpkg", "--print-architecture"), text=True).strip()
            if arch != "amd64":
                raise SystemExit("Install a compatible Chrome/Chromium build before running on Ubuntu non-amd64.")
            with TemporaryDirectory() as directory:
                # The apt download helper needs access to a local package path.
                Path(directory).chmod(0o755)
                package = Path(directory) / "google-chrome.deb"
                with urlopen("https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb", timeout=60) as response:
                    with package.open("wb") as target:
                        shutil.copyfileobj(response, target)
                package.chmod(0o644)
                run(*apt, str(package))

    try:
        pwd.getpwnam(SERVICE)
    except KeyError:
        run("useradd", "--system", "--user-group", "--home-dir", str(STATE),
            "--shell", "/usr/sbin/nologin", SERVICE)
    run("install", "-d", "-o", SERVICE, "-g", SERVICE, "-m", "0700", str(STATE))

    if not ENV_FILE.exists():
        fd = os.open(ENV_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as config:
            config.write(f"W2A_API_KEYS={secrets.token_hex(32)}\n")
    ENV_FILE.chmod(0o600)

    run("python3", "-m", "venv", str(VENV))
    run(str(VENV / "bin/python"), "-m", "pip", "install", "--upgrade", str(REPO))
    for unit in (SERVICE, LOGIN_SERVICE):
        run("install", "-m", "0644", str(REPO / "deploy" / f"{unit}.service"), "/etc/systemd/system/")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", SERVICE)


def show_connection(with_login):
    connection = os.environ.get("SSH_CONNECTION", "").split()
    server = connection[2] if len(connection) == 4 else "SERVER"
    user = os.environ.get("SUDO_USER") or "ADMIN"
    tunnel = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
              "-L", "127.0.0.1:8080:127.0.0.1:8080"]
    if with_login:
        tunnel += ["-L", "127.0.0.1:6080:127.0.0.1:6080"]
    if len(connection) == 4 and connection[3] != "22":
        tunnel += ["-p", connection[3]]
    tunnel.append(f"{user}@{server}")
    print("\nRun on the computer where you will open the browser or use the API:")
    print(shlex.join(tunnel))
    if with_login:
        print("\nLogin: http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale")
        print(f"Temporary VNC password: {PASSWORD_FILE.read_text().strip()}")
    print("\nAPI base URL: http://127.0.0.1:8080/v1")
    print(f"Read the API key on the server: sudo cat {ENV_FILE}")


def start_login():
    run("systemctl", "start", LOGIN_SERVICE)
    opener = build_opener(ProxyHandler({}))
    for _ in range(60):
        try:
            with opener.open("http://127.0.0.1:6080/vnc.html", timeout=1) as response:
                if response.status == 200 and PASSWORD_FILE.exists():
                    show_connection(with_login=True)
                    return
        except (URLError, TimeoutError, FileNotFoundError):
            pass
        if not active(LOGIN_SERVICE):
            if active(SERVICE) and api_is_listening(opener):
                show_connection(with_login=False)
                return
            if subprocess.check_output(
                ("systemctl", "show", "-p", "Result", "--value", LOGIN_SERVICE), text=True
            ).strip() != "success":
                break
        time.sleep(1)
    raise SystemExit(f"Login did not become ready. See: sudo journalctl -u {LOGIN_SERVICE} -u {SERVICE} -n 50")


def active(unit):
    return subprocess.run(("systemctl", "is-active", "--quiet", unit), check=False).returncode == 0


def api_is_listening(opener):
    # A configured listener returns HTTP 401 only after the browser startup check.
    try:
        with opener.open("http://127.0.0.1:8080/health", timeout=1):
            return True
    except URLError as error:
        return getattr(error, "code", None) == 401


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login", action="store_true", help="Open a new sign-in window without reinstalling")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "Run this installer with sudo.\n")
    os.umask(0o022)
    if args.login:
        start_login()
        return
    install()
    if active(SERVICE):
        run("systemctl", "restart", SERVICE)
        show_connection(with_login=False)
    else:
        start_login()


if __name__ == "__main__":
    main()
