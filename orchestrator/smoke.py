"""Run-the-app gate: start what the project built, and fail when it does not work.

Project tests are written by the same agents whose work they judge, so a green suite
can still ship an app that shows a black screen or exits without doing anything. This
check starts the real thing in the sandbox, after the build:

- a web app (a built index.html) is served locally and opened in headless Chrome or
  Edge; uncaught exceptions, console errors, failed requests and an empty page fail it;
- any other app with an entry point is started with stdin closed and a free PORT; it
  passes when it answers HTTP on that port, keeps running, or exits cleanly after
  printing output, and fails when it crashes or a declared entry exits having done
  nothing.

No new dependencies: the browser already installed on the machine is driven over the
DevTools protocol with a minimal standard-library WebSocket client.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import cancellation
from .commands import command_env, resolve_argv

DEFAULT_TIMEOUT = 120
STARTUP_SECONDS = 30   # a process has this long to answer HTTP or finish on its own
SETTLE_SECONDS = 3     # a page keeps running this long after its load event before judging
LAUNCH_SECONDS = 20    # the browser must open DevTools within this
PAGE_DIRS = ("dist", "build", "out")
_IGNORED_URLS = ("/favicon.ico",)   # browsers request it on their own
_RENDERED = ("(() => { const b = document.body; if (!b) return 0; "
             "return b.innerText.trim().length + "
             "b.querySelectorAll('canvas,img,svg,video,iframe,input,button').length; })()")
_BROWSER_PATHS = (
    r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
    r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
    r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_BROWSER_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                  "microsoft-edge", "msedge", "chrome")


def item(**overrides) -> dict:
    """The acceptance item that runs this gate (options left as None are dropped)."""
    base = {"kind": "smoke", "stage": "verify", "target": "auto", "timeout": DEFAULT_TIMEOUT,
            "run": "start the built app and check that it runs (web pages: headless browser)"}
    return {**base, **{key: value for key, value in overrides.items() if value is not None}}


def run(spec: dict, folder: str | Path) -> tuple[bool, str]:
    """Start the app in `folder` the way `spec` says (or detect it). Returns (ok, report)."""
    folder = Path(folder)
    timeout = int(spec.get("timeout") or DEFAULT_TIMEOUT)
    target = spec.get("target") or "auto"
    package = _package(folder)
    if target in ("auto", "web"):
        page = built_page(folder, spec, package)
        if page is not None:
            return check_page(page, timeout=timeout)
        if target == "web":
            return False, ("no built page to open: looked for index.html in "
                           + ", ".join(spec.get("dirs") or PAGE_DIRS))
    if target in ("auto", "process"):
        command, declared = entry_command(folder, spec, package)
        if command:
            return check_process(command, folder, timeout=timeout, must_output=declared,
                                 startup=float(spec.get("startup_seconds") or STARTUP_SECONDS))
        if target == "process":
            return False, "nothing to start: add a start script, bin or main, or set smoke.command"
    if target == "auto" and "build" not in (package.get("scripts") or {}) \
            and (folder / "index.html").is_file():
        return check_page(folder / "index.html", timeout=timeout)   # a static site, no build step
    return True, ("nothing to start (no built index.html and no start/dev script, bin or main); "
                  "run check skipped")


# --- what to run ------------------------------------------------------------------

def _package(folder: Path) -> dict:
    try:
        return json.loads((folder / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def built_page(folder: Path, spec: dict, package: dict) -> Path | None:
    candidates = []
    main = str(package.get("main") or "")
    if main.lower().endswith(".html"):
        candidates.append(folder / main)
    for name in spec.get("dirs") or PAGE_DIRS:
        base = folder / name
        candidates.append(base / "index.html")
        if base.is_dir():   # Angular: dist/<app>/browser/index.html, or dist/<app>/index.html
            candidates += sorted(base.glob("*/browser/index.html")) + sorted(base.glob("*/index.html"))
    return next((path for path in candidates if path.is_file()), None)


def entry_command(folder: Path, spec: dict, package: dict) -> tuple[list[str] | None, bool]:
    """The command that starts the app, and whether the project declares it runnable.

    A declared entry (start/dev script, bin, configured command) that exits silently
    did not start. A bare `main` may be a library index, which legitimately prints
    nothing, so it is only required not to crash.
    """
    command = spec.get("command")
    if command:
        return ([str(part) for part in command] if isinstance(command, list)
                else shlex.split(str(command))), True
    scripts = package.get("scripts") or {}
    for name in ("start", "dev"):
        if str(scripts.get(name) or "").strip():
            # --silent: npm's own "> pkg@1.0.0 dev" banner must not count as the app's output
            return ["npm", "run", "--silent", name], True
    entry = package.get("bin")
    if isinstance(entry, dict):
        entry = next(iter(entry.values()), None)
    if isinstance(entry, str) and (folder / entry).is_file():
        return ["node", entry], True
    main = str(package.get("main") or "")
    if main.endswith((".js", ".mjs", ".cjs")) and (folder / main).is_file():
        return ["node", main], False
    return None, False


# --- processes --------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never via a proxy


def _http_status(port: int) -> int | None:
    try:
        with _LOCAL.open(f"http://127.0.0.1:{port}/", timeout=1) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (OSError, ValueError):
        return None


def check_process(argv: list[str], folder: Path, timeout: int = DEFAULT_TIMEOUT,
                  must_output: bool = True, startup: float = STARTUP_SECONDS) -> tuple[bool, str]:
    shown = " ".join(argv)
    port = _free_port()
    env = command_env()
    env["PORT"] = str(port)
    env.setdefault("BROWSER", "none")   # dev servers must not open a window
    try:
        proc = subprocess.Popen(resolve_argv(argv, folder), cwd=folder, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", start_new_session=os.name != "nt")
    except OSError as exc:
        return False, f"could not start `{shown}`: {exc}"
    output: list[str] = []

    def drain() -> None:
        for line in iter(proc.stdout.readline, ""):
            output.append(line)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    answered, running = None, True
    deadline = time.monotonic() + min(timeout, startup)
    try:
        while time.monotonic() < deadline and proc.poll() is None:
            answered = _http_status(port)
            if answered is not None:
                break
            time.sleep(0.3)
    finally:
        running = proc.poll() is None
        if running:
            cancellation.kill_tree(proc)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        reader.join(timeout=5)
        proc.stdout.close()
    text = "".join(output).strip()
    tail = f"\n{text[-1500:]}" if text else ""
    if answered is not None:
        if answered >= 500:
            return False, f"`{shown}` answered HTTP {answered} on port {port}{tail}"
        return True, f"`{shown}` started and answered HTTP {answered} on port {port}"
    if running:
        return True, (f"`{shown}` kept running for {startup:g}s without crashing "
                      f"(it did not answer HTTP on PORT={port}){tail}")
    if proc.returncode != 0:
        return False, f"`{shown}` exited with code {proc.returncode}{tail}"
    if must_output and not text:
        return False, (f"`{shown}` exited immediately without printing anything or serving "
                       "HTTP — the app did not start")
    return True, f"`{shown}` ran and exited cleanly{tail}"


# --- web pages --------------------------------------------------------------------

def find_browser() -> str | None:
    configured = os.environ.get("AGENT_TRACKER_BROWSER", "").strip()
    if configured:
        return configured if Path(configured).is_file() else shutil.which(configured)
    for raw in _BROWSER_PATHS:
        path = os.path.expandvars(raw)
        if "%" not in path and Path(path).is_file():
            return path
    return next((found for found in map(shutil.which, _BROWSER_NAMES) if found), None)


class _QuietHandler(SimpleHTTPRequestHandler):
    # Windows' registry can map .js to text/plain, which browsers refuse for modules.
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
                      ".json": "application/json", ".svg": "image/svg+xml",
                      ".wasm": "application/wasm"}

    def log_message(self, *args) -> None:
        pass


def check_page(page: Path, timeout: int = DEFAULT_TIMEOUT,
               settle: float = SETTLE_SECONDS) -> tuple[bool, str]:
    browser = find_browser()
    if not browser:
        return False, ("no Chrome, Edge or Chromium found to open the page; install one or set "
                       "AGENT_TRACKER_BROWSER to its executable")
    name = Path(browser).stem
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(page.parent)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/{page.name}"
    deadline = time.monotonic() + timeout
    profile = Path(tempfile.mkdtemp(prefix="agent-tracker-smoke-"))
    proc = ws = port = None
    try:
        proc = subprocess.Popen(
            [browser, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check", "--disable-extensions",
             "--mute-audio", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt")
        port = _devtools_port(profile, proc, deadline)
        target = json.loads(_LOCAL.open(urllib.request.Request(
            f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT"), timeout=10).read())
        ws = _WebSocket(target["webSocketDebuggerUrl"])
        problems = _load(_Cdp(ws), url, deadline, settle)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        return False, f"could not drive headless {name} to open {page.name}: {exc}"
    finally:
        if ws is not None:
            ws.close()
        _shutdown_browser(port, proc, profile)
        server.shutdown()
        server.server_close()
    if problems:
        return False, (f"{page.name} failed in headless {name}:\n"
                       + "\n".join(f"- {problem}" for problem in problems[:12]))
    return True, f"{page.name} loaded in headless {name} with no errors"


def _devtools_port(profile: Path, proc: subprocess.Popen, deadline: float) -> int:
    # Edge's launcher hands off to a detached browser process and exits 0 at once, so
    # the launcher exiting proves nothing: wait for the port file the browser writes.
    marker = profile / "DevToolsActivePort"
    until = min(deadline, time.monotonic() + LAUNCH_SECONDS)
    while time.monotonic() < until:
        if marker.is_file():
            lines = marker.read_text(encoding="utf-8", errors="replace").splitlines()
            if lines and lines[0].strip().isdigit():
                return int(lines[0])
        time.sleep(0.1)
    exited = f" (its launcher exited with code {proc.returncode})" if proc.poll() is not None else ""
    raise TimeoutError(f"the browser did not open DevTools within {LAUNCH_SECONDS}s{exited}")


def _shutdown_browser(port: int | None, proc: subprocess.Popen | None, profile: Path) -> None:
    """Close the browser and remove its throwaway profile, leaving nothing running.

    Browser.close reaches a detached browser too (Edge); killing the launcher's tree
    does not. If the profile still cannot be removed, something holds it open:
    stop every process started with it."""
    if port is not None:
        try:
            info = json.loads(_LOCAL.open(f"http://127.0.0.1:{port}/json/version", timeout=5).read())
            browser_ws = _WebSocket(info["webSocketDebuggerUrl"])
            try:
                _Cdp(browser_ws).send("Browser.close")
            finally:
                browser_ws.close()
        except (OSError, ValueError, KeyError):
            pass
    if proc is not None and proc.poll() is None:
        cancellation.kill_tree(proc)
    until = time.monotonic() + 10
    while profile.exists() and time.monotonic() < until:
        shutil.rmtree(profile, ignore_errors=True)
        if profile.exists():
            time.sleep(0.3)
    if profile.exists():
        _stop_profile_processes(profile)
        time.sleep(1)
        shutil.rmtree(profile, ignore_errors=True)


def _stop_profile_processes(profile: Path) -> None:
    try:
        if os.name == "nt":
            script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
                      f"$_.CommandLine.Contains('{profile.name}') }} | "
                      "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, timeout=30)
        else:
            subprocess.run(["pkill", "-f", str(profile)], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _load(cdp: "_Cdp", url: str, deadline: float, settle: float) -> list[str]:
    for domain in ("Page", "Runtime", "Log", "Network"):
        cdp.call(f"{domain}.enable")
    navigation = cdp.call("Page.navigate", {"url": url})
    problems = []
    if navigation.get("errorText"):
        problems.append(f"navigation failed: {navigation['errorText']}")
    elif not cdp.wait_for("Page.loadEventFired", deadline):
        problems.append("the page never finished loading")
    cdp.pump(max(0.0, min(settle, deadline - time.monotonic())))
    rendered = cdp.call("Runtime.evaluate", {"expression": _RENDERED, "returnByValue": True})
    problems += page_problems(cdp.events)
    if (rendered.get("result") or {}).get("value") == 0:
        problems.append("the page rendered nothing: its body has no text, canvas, image or controls")
    return problems


def _ignored(url: str) -> bool:
    return urlparse(url or "").path.endswith(_IGNORED_URLS)


def page_problems(events: list[tuple[str, dict]]) -> list[str]:
    """What went wrong on the page, from the DevTools events it produced."""
    requests: dict[str, str] = {}
    problems: list[str] = []

    def add(text: str) -> None:
        text = " ".join(str(text).split())[:300]
        if text not in problems:
            problems.append(text)

    for method, params in events:
        if method == "Network.requestWillBeSent":
            requests[params.get("requestId")] = (params.get("request") or {}).get("url", "")
        elif method == "Network.responseReceived":
            response = params.get("response") or {}
            if response.get("status", 0) >= 400 and not _ignored(response.get("url", "")):
                add(f"request failed: HTTP {response['status']} {response.get('url')}")
        elif method == "Network.loadingFailed":
            url = requests.get(params.get("requestId"), "")
            if not params.get("canceled") and not _ignored(url):
                add(f"request failed: {params.get('errorText')} {url}")
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = ((details.get("exception") or {}).get("description")
                    or details.get("text") or "uncaught exception").splitlines()[0]
            where = f" ({details['url']}:{details.get('lineNumber', 0) + 1})" if details.get("url") else ""
            add(f"uncaught exception: {text}{where}")
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            parts = [str(arg.get("value", arg.get("description", ""))) for arg in params.get("args") or []]
            add("console error: " + " ".join(parts))
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            # network-sourced entries repeat the Network events above
            if entry.get("level") == "error" and entry.get("source") != "network" \
                    and not _ignored(entry.get("url", "")):
                add(f"browser error: {entry.get('text')}")
    return problems


class _Cdp:
    """Request/response over the DevTools protocol; every event is kept in order."""

    def __init__(self, ws: "_WebSocket"):
        self.ws, self.events, self._id = ws, [], 0

    def send(self, method: str, params: dict | None = None) -> int:
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params or {}}))
        return self._id

    def _receive(self, until: float) -> dict | None:
        remaining = until - time.monotonic()
        text = self.ws.recv(remaining) if remaining > 0 else None
        if text is None:
            return None
        message = json.loads(text)
        if "method" in message:
            self.events.append((message["method"], message.get("params") or {}))
            if message["method"] == "Page.javascriptDialogOpening":   # an alert() would block
                self.send("Page.handleJavaScriptDialog", {"accept": True})
        return message

    def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        wanted, until = self.send(method, params), time.monotonic() + timeout
        while True:
            message = self._receive(until)
            if message is None:
                raise TimeoutError(f"{method} got no reply")
            if message.get("id") == wanted:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error'].get('message')}")
                return message.get("result") or {}

    def wait_for(self, event: str, until: float) -> bool:
        while not any(method == event for method, _ in self.events):
            if self._receive(until) is None:
                return False
        return True

    def pump(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while self._receive(until) is not None:
            pass


class _WebSocket:
    """Just enough RFC 6455 for the DevTools protocol: text frames, ping, close."""

    def __init__(self, url: str, timeout: float = 10.0):
        parts = urlparse(url)
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: {parts.hostname}:{parts.port}\r\n"
                           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("DevTools closed the WebSocket handshake")
            self.buffer += chunk
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise ConnectionError(f"DevTools refused the WebSocket: {head[:120]!r}")

    def send(self, data: str | bytes, opcode: int = 0x1) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        header = bytearray([0x80 | opcode])
        if len(payload) < 126:
            header.append(0x80 | len(payload))
        elif len(payload) < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", len(payload))
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", len(payload))
        mask = os.urandom(4)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _fill(self, size: int) -> None:
        while len(self.buffer) < size:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("DevTools closed the connection")
            self.buffer += chunk

    def recv(self, timeout: float) -> str | None:
        """The next text message, or None if none arrives within `timeout` seconds.
        A timeout leaves any partly received frame in the buffer for the next call."""
        deadline, parts = time.monotonic() + timeout, []
        while True:
            try:
                self.sock.settimeout(max(0.01, deadline - time.monotonic()))
                self._fill(2)
                first, second = self.buffer[0], self.buffer[1]
                length, offset = second & 0x7F, 2
                if length == 126:
                    self._fill(4)
                    length, offset = struct.unpack("!H", self.buffer[2:4])[0], 4
                elif length == 127:
                    self._fill(10)
                    length, offset = struct.unpack("!Q", self.buffer[2:10])[0], 10
                masked = bool(second & 0x80)
                self._fill(offset + (4 if masked else 0) + length)
            except TimeoutError:
                return None
            if masked:
                key, offset = self.buffer[offset:offset + 4], offset + 4
            payload = self.buffer[offset:offset + length]
            self.buffer = self.buffer[offset + length:]
            if masked:
                payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
            opcode = first & 0x0F
            if opcode == 0x8:
                raise ConnectionError("DevTools closed the connection")
            if opcode == 0x9:
                self.send(payload, opcode=0xA)
            elif opcode in (0x0, 0x1, 0x2):
                parts.append(payload)
                if first & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.send(b"", opcode=0x8)
        except OSError:
            pass
        self.sock.close()
