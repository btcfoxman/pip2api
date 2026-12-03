"""Use an authenticated native Chromium tab as the Pippit Web API transport."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any

import websocket

from .preparation import bounded_lock, remaining, report, preparation_budget, upload_seconds


BASE = "https://www.pippit.ai"
_PROCESS_LOCK = threading.RLock()
_PROCESSES: dict[int, subprocess.Popen[Any]] = {}
_UPLOAD_LOCKS: dict[int, threading.RLock] = {}
_UPLOAD_TAB_URL = BASE + "/home#pip2api-upload"


class BrowserError(Exception):
    pass


class BrowserRejected(BrowserError):
    """A complete HTTP response established that the upstream rejected a call."""


def account_proxy_url(account: dict[str, Any]) -> str:
    value = str(account.get("proxy_url") or "").strip()
    parsed = urllib.parse.urlsplit(value)
    try:
        valid = parsed.scheme in {"socks5", "http", "https"} and bool(parsed.hostname) and bool(parsed.port)
    except ValueError:
        valid = False
    if not valid or parsed.path or parsed.query or parsed.fragment:
        raise BrowserError("account proxy must be a SOCKS5 or HTTP proxy with host and port")
    return value


def _targets(port: int) -> list[dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json", timeout=remaining(4)) as response:
            return json.load(response)
    except Exception as exc:
        raise BrowserError(f"Pippit CDP port {port} is unavailable: {type(exc).__name__}") from exc


def _page(port: int) -> dict[str, Any]:
    pages = [target for target in _targets(port) if target.get("type") == "page" and
             (urllib.parse.urlsplit(target.get("url") or "").hostname or "").endswith("pippit.ai")]
    pages.sort(key=lambda target: int("projectId=" in str(target.get("url") or "")), reverse=True)
    if pages:
        return pages[0]
    raise BrowserError("open and log in to www.pippit.ai in the account browser")


def _upload_page(port: int) -> dict[str, Any]:
    """Use a home composer tab without moving the account's current project tab."""
    pages = [item for item in _targets(port) if item.get("type") == "page" and
             urllib.parse.urlsplit(item.get("url") or "").hostname == "www.pippit.ai"]
    home = [item for item in pages if urllib.parse.urlsplit(item.get("url") or "").path == "/home"]
    if home:
        home.sort(key=lambda item: urllib.parse.urlsplit(item.get("url") or "").fragment != "pip2api-upload")
        return home[0]
    # Target.createTarget is issued through the existing page so its cookies and
    # account proxy remain the same. A separate tab preserves an open project.
    source = _page(port)
    ws = websocket.create_connection(source["webSocketDebuggerUrl"], timeout=remaining(10),
                                     suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Target.createTarget",
                            "params": {"url": _UPLOAD_TAB_URL, "background": True}}))
        deadline = time.monotonic() + remaining(10)
        while True:
            left = min(remaining(10), deadline - time.monotonic())
            if left <= 0:
                raise BrowserError("Pippit upload tab command timed out")
            ws.settimeout(left)
            reply = json.loads(ws.recv())
            if reply.get("id") == 1:
                if reply.get("error") or not (reply.get("result") or {}).get("targetId"):
                    raise BrowserError("Pippit upload home tab could not be opened")
                target_id = reply["result"]["targetId"]
                break
    except (OSError, websocket.WebSocketException) as exc:
        raise BrowserError("Pippit upload home tab could not be opened") from exc
    finally:
        ws.close()
    until = time.monotonic() + 20
    while time.monotonic() < until:
        target = next((item for item in _targets(port) if item.get("id") == target_id), None)
        if target and target.get("webSocketDebuggerUrl"):
            return target
        time.sleep(.2)
    raise BrowserError("Pippit upload home tab did not become available")


def browser_alive(port: int) -> bool:
    try:
        _page(port)
        return True
    except BrowserError:
        return False


def _remove_stale_profile_locks(profile: Path) -> None:
    """Discard Chromium singleton links left by a stopped container."""
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        link = profile / name
        if link.is_symlink():
            link.unlink()


def start_managed_browser(account: dict[str, Any], *, chrome: str, profiles: Path) -> int:
    account_id = int(account["id"])
    port = 19300 + account_id
    profile = profiles / str(account_id)
    profile.mkdir(parents=True, exist_ok=True)
    args = [chrome, f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", "--no-first-run",
            "--no-default-browser-check", "--password-store=basic", "--window-size=1280,960"]
    if os.name != "nt":
        args += ["--no-sandbox", "--disable-dev-shm-usage"]
    proxy_url = account_proxy_url(account)
    args.append("--proxy-server=" + proxy_url)
    args.append(BASE + "/home")
    with _PROCESS_LOCK:
        if browser_alive(port):
            return port
        existing = _PROCESSES.get(account_id)
        if existing and existing.poll() is None:
            existing.terminate()
            try:
                existing.wait(timeout=4)
            except subprocess.TimeoutExpired:
                existing.kill()
                existing.wait(timeout=4)
        _remove_stale_profile_locks(profile)
        _PROCESSES[account_id] = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL,
                                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if browser_alive(port):
                return port
            time.sleep(.1)
        try:
            pages = [item for item in _targets(port) if item.get("type") == "page"]
            hosts = {urllib.parse.urlsplit(str(item.get("url") or "")).hostname for item in pages}
            redirected = sorted(host for host in hosts if host and not host.endswith("pippit.ai"))
            if redirected:
                raise BrowserError(f"Pippit browser reached {redirected[0]}; configure an account proxy")
        except BrowserError as exc:
            if "configure an account proxy" in str(exc):
                raise
    raise BrowserError("managed Pippit Chrome did not start")


def close_browser_port(port: int) -> None:
    """Ask a local CDP browser to exit, including one orphaned by a restart."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=2) as response:
            endpoint = json.load(response).get("webSocketDebuggerUrl")
        if endpoint:
            ws = websocket.create_connection(endpoint, timeout=2, suppress_origin=True)
            try:
                ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
            finally:
                ws.close()
    except (OSError, ValueError, KeyError, websocket.WebSocketException):
        pass


def stop_managed_browser(account_id: int) -> None:
    with _PROCESS_LOCK:
        process = _PROCESSES.pop(account_id, None)
    close_browser_port(19300 + account_id)
    if process and process.poll() is None:
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


def clear_managed_profile(account: dict[str, Any], profiles: Path) -> None:
    """Delete only the service-owned profile for this numeric account ID."""
    account_id = int(account["id"])
    port = int(account.get("cdp_port") or 0)
    if port == 19300 + account_id and browser_alive(port):
        try:
            CDPBrowser(port).command("Browser.close")
        except BrowserError:
            pass
        for _ in range(30):
            if not browser_alive(port):
                break
            time.sleep(.1)
        if browser_alive(port):
            raise BrowserError("managed Chrome is still running; profile was not removed")
    stop_managed_browser(account_id)
    root = profiles.resolve()
    profile = (root / str(account_id)).resolve()
    if profile.parent != root:
        raise BrowserError("profile path is outside the configured profile root")
    if profile.exists():
        shutil.rmtree(profile)


class CDPBrowser:
    def daily_checkin_from_page(self, expected_user_id: str, timezone: str) -> dict[str, Any]:
        """Use the page's standard XHR and its naturally installed SDK context."""
        payload = {'source': 'web', 'time_zone': timezone}
        expression = '(async()=>{const expected=' + json.dumps(expected_user_id) + ',body=' + json.dumps(payload) + ';' + r"""
          const uid=()=>{try{return String(JSON.parse(window.__businessUserInfoStringify||'{}')
            .data?.consumer_user?.user_info?.user_id||'')}catch(_){return ''}};
          if(location.origin!=='https://www.pippit.ai'||!expected||uid()!==expected)
            return {transport_error:'identity_before'};
          return await new Promise(resolve=>{
            const request=new XMLHttpRequest();let finished=false;
            const done=value=>{if(!finished){finished=true;resolve(value)}};
            request.open('POST','https://www.pippit.ai/commerce/v1/benefits/credit_receive',true);
            request.withCredentials=true;request.timeout=15000;
            request.setRequestHeader('Content-Type','application/json');
            request.onload=()=>{try{
              const url=new URL(request.responseURL);
              if(url.origin!=='https://www.pippit.ai'||url.pathname!=='/commerce/v1/benefits/credit_receive')
                return done({transport_error:'response_origin'});
              if(uid()!==expected)return done({transport_error:'identity_after'});
              if(typeof request.responseText!=='string'||request.responseText.length>1048576)
                return done({transport_error:'response_body'});
              done({http:request.status,body:JSON.parse(request.responseText)});
            }catch(_){done({transport_error:'response_body'})}};
            request.onerror=()=>done({transport_error:'network'});
            request.ontimeout=()=>done({transport_error:'timeout'});
            request.onabort=()=>done({transport_error:'aborted'});
            request.send(JSON.stringify(body));
          });
        })()"""
        result = self.evaluate(expression, await_promise=True)
        if not isinstance(result, dict) or result.get('transport_error'):
            raise BrowserError('Pippit daily check-in page identity or request could not be verified')
        if result.get('http') != 200:
            raise BrowserRejected(f"Pippit daily check-in HTTP {result.get('http')}")
        envelope = result.get('body')
        if not isinstance(envelope, dict) or 'ret' not in envelope:
            raise BrowserError('Pippit daily check-in response envelope is invalid')
        if str(envelope['ret']) != '0':
            raise BrowserRejected(f"Pippit ret={envelope['ret']}: {str(envelope.get('errmsg') or 'daily check-in rejected')[:200]}")
        if not isinstance(envelope.get('data'), dict):
            raise BrowserError('Pippit daily check-in response payload is invalid')
        return envelope['data']

    def __init__(self, port: int, timeout: float = 90) -> None:
        self.port = int(port)
        self.timeout = timeout

    def command(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        target = _page(self.port)
        ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=remaining(self.timeout),
                                         suppress_origin=True)
        try:
            deadline = time.monotonic() + remaining(self.timeout)
            ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
            while True:
                left = min(remaining(self.timeout), deadline - time.monotonic())
                if left <= 0:
                    raise BrowserError(f"CDP {method} command deadline exceeded")
                ws.settimeout(left)
                result = json.loads(ws.recv())
                if result.get("id") != 1:
                    continue
                if "error" in result:
                    raise BrowserError(f"CDP {method}: {result['error'].get('message', 'unknown error')}")
                return result.get("result") or {}
        except (OSError, websocket.WebSocketException) as exc:
            raise BrowserError(f"CDP {method} failed: {type(exc).__name__}") from exc
        finally:
            ws.close()

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        result = self.command("Runtime.evaluate", {"expression": expression,
                                                   "awaitPromise": await_promise,
                                                   "returnByValue": True})
        if "exceptionDetails" in result:
            raise BrowserError("Pippit browser JavaScript request failed")
        value = result.get("result") or {}
        if value.get("subtype") == "error":
            raise BrowserError("Pippit browser JavaScript request returned an error")
        return value.get("value")

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Pippit API path must be same-origin")
        payload = json.dumps(body, ensure_ascii=True, separators=(",", ":"))
        expression = (
            "(async()=>{const r=await fetch(" + json.dumps(path) + ","
            "{method:'POST',credentials:'include',headers:{'content-type':'application/json'},"
            "body:JSON.stringify(" + payload + ")});"
            "return JSON.stringify({http:r.status,body:await r.json()})})()"
        )
        value = self.evaluate(expression, await_promise=True)
        try:
            response = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise BrowserError("Pippit returned an unreadable JSON response") from exc
        if int(response.get("http") or 0) >= 400:
            raise BrowserRejected(f"Pippit HTTP {response['http']}")
        data = response.get("body")
        if not isinstance(data, dict):
            raise BrowserError("Pippit returned an invalid response envelope")
        if str(data.get("ret")) != "0":
            raise BrowserRejected(f"Pippit ret={data.get('ret')}: {str(data.get('errmsg') or 'upstream error')[:300]}")
        return data.get("data") or {}

    def screenshot(self) -> str:
        result = self.command("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
        if not result.get("data"):
            raise BrowserError("Pippit Chrome returned no screenshot")
        return "data:image/png;base64," + result["data"]

    def click(self, x: float, y: float) -> None:
        for count, kind in enumerate(("mousePressed", "mouseReleased"), 1):
            self.command("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y,
                                                      "button": "left", "clickCount": 1})

    def scroll(self, delta_y: float) -> None:
        self.command("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": 700, "y": 500,
                                                  "deltaX": 0, "deltaY": delta_y})

    def cookies(self) -> list[dict[str, Any]]:
        return self.command("Network.getCookies", {"urls": [BASE + "/"]}).get("cookies") or []

    def project_id(self) -> str:
        value = self.evaluate("new URL(location.href).searchParams.get('projectId')||''")
        return str(value or "")

    def ensure_project_id(self) -> str:
        """Open an empty Canvas project from the logged-in home page if needed."""
        project_id = self.project_id()
        if project_id.isdigit():
            return project_id
        path = self.evaluate("location.pathname")
        if path == "/home":
            opened = self.evaluate("""(()=>{
              const button = Array.from(document.querySelectorAll(
                'button[data-slot="sidebar-menu-button"]')).find(item =>
                  /^(Canvas|画布)$/.test((item.innerText || '').trim()));
              if (!button || button.disabled) return false;
              button.click();
              return true;
            })()""")
            if not opened:
                raise BrowserError("open a Pippit video project in the account browser")
        elif path != "/nest-agent-project":
            raise BrowserError("open a Pippit video project in the account browser")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            project_id = self.project_id()
            if project_id.isdigit():
                return project_id
            time.sleep(.5)
        raise BrowserError("Pippit video project did not finish opening")

    def user_info(self) -> dict[str, str]:
        """Read the logged-in web identity injected by Pippit into its page."""
        result = self.evaluate("""(()=>{let d=JSON.parse(window.__businessUserInfoStringify||'{}').data||{};
          return {consumer_uid:String(d.consumer_user?.user_info?.user_id||''),
            workspace_id:String(d.space_info?.workspace_id||''),
            space_id:String(d.space_info?.space_id||''), app_id:'573081'}})()""")
        if not isinstance(result, dict) or not all(result.values()):
            raise BrowserError("Pippit login identity is not available in the browser")
        return result

    def upload_file(self, path: Path) -> dict[str, Any]:
        """Upload through the logged-in web composer's real file input."""
        if not path.is_file():
            raise BrowserError("local upload file is missing")
        with _PROCESS_LOCK:
            lock = _UPLOAD_LOCKS.setdefault(self.port, threading.RLock())
        with bounded_lock(lock, "upload_queue"):
            with preparation_budget(upload_seconds()):
                report("upload")
                return self._upload_file_locked(path)

    def _upload_file_locked(self, path: Path) -> dict[str, Any]:
        target = _upload_page(self.port)
        ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=remaining(90),
                                         suppress_origin=True)
        sequence = 0
        pending: deque[dict[str, Any]] = deque()

        def command(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal sequence
            deadline = time.monotonic() + remaining(90)
            ws.settimeout(remaining(90))
            sequence += 1
            current = sequence
            ws.send(json.dumps({"id": current, "method": method, "params": params or {}}))
            while True:
                left = min(remaining(90), deadline - time.monotonic())
                if left <= 0:
                    raise BrowserError(f"CDP {method} command deadline exceeded")
                ws.settimeout(left)
                event = json.loads(ws.recv())
                if event.get("id") == current:
                    if event.get("error"):
                        raise BrowserError(f"CDP {method}: {event['error'].get('message', 'failed')}")
                    return event.get("result") or {}
                pending.append(event)

        def evaluate(expression: str) -> Any:
            return command("Runtime.evaluate", {"expression": expression,
                "returnByValue": True}).get("result", {}).get("value")

        def click(point: dict[str, float]) -> None:
            for kind in ("mousePressed", "mouseReleased"):
                command("Input.dispatchMouseEvent", {"type": kind, "x": point["x"],
                    "y": point["y"], "button": "left", "clickCount": 1})

        def clear_composer_attachments() -> None:
            count_js = "document.querySelectorAll('[data-pip2api-upload-composer=\"1\"] [data-slot=\"attachment-preview-media-shell\"]').length"
            click_js = "(()=>{const x=document.querySelector('[data-pip2api-upload-composer=\"1\"] [data-slot=\"attachment-preview-remove-button\"]');x?.click();return !!x})()"
            for _ in range(50):
                count = int(evaluate(count_js) or 0)
                if count == 0:
                    return
                if not evaluate(click_js):
                    raise BrowserError("Pippit composer attachment cannot be removed")
                until = time.monotonic() + 3
                while time.monotonic() < until:
                    if int(evaluate(count_js) or 0) < count:
                        break
                    time.sleep(.1)
                else:
                    raise BrowserError("Pippit composer attachment did not clear")
            raise BrowserError("Pippit composer has too many stale attachments")

        create_body: dict[str, Any] | None = None
        create_result: dict[str, Any] | None = None
        upload_phases = {"prepare": 0, "chunks": 0, "cloud_asset": 0, "registration": 0,
                         "network_failed": 0}
        upload_failures: list[str] = []
        request_phases: dict[str, str] = {}
        registration_requests: dict[str, dict | None] = {}
        registration_streams: dict[str, bytearray] = {}

        def capture_chunk(request_id: str, encoded: str) -> None:
            buf = registration_streams[request_id]
            # Registration receipts are small JSON documents. Fall back to the
            # normal CDP body lookup if a browser supplies an unexpected stream.
            if len(buf) + len(encoded) > 1024 * 1024:
                del registration_streams[request_id]
                return
            try:
                buf.extend(base64.b64decode(encoded, validate=True))
            except ValueError:
                del registration_streams[request_id]

        intercept_chooser = False
        try:
            command("Page.enable")
            command("Network.enable")
            until_ready = time.monotonic() + 35
            while time.monotonic() < until_ready:
                ready = evaluate("""(()=>{document.querySelectorAll('[data-pip2api-upload-composer]')
                  .forEach(x=>x.removeAttribute('data-pip2api-upload-composer'));
                  const composer=[...document.querySelectorAll('[data-slot="prompt-composer"]')]
                    .find(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0&&
                      !!x.querySelector('[data-slot="prompt-composer-resource-runtime"] input[type="file"][multiple]')});
                  if(!composer)return false;
                  composer.setAttribute('data-pip2api-upload-composer','1');return true})()""")
                if ready:
                    break
                time.sleep(.3)
            else:
                raise BrowserError("Pippit home upload composer is unavailable")
            clear_composer_attachments()
            # Current Pippit keeps its composer input mounted even when the upload
            # dropdown does not open. Setting this input dispatches the same change
            # event as the browser file picker and preserves the account's proxy.
            root = command("DOM.getDocument").get("root", {}).get("nodeId")
            node = command("DOM.querySelector", {"nodeId": root,
                "selector": '[data-pip2api-upload-composer="1"] [data-slot="prompt-composer-resource-runtime"] input[type="file"][multiple]'})
            input_node_id = node.get("nodeId")
            if input_node_id:
                pending.clear()
                command("DOM.setFileInputFiles", {"files": [str(path.resolve())],
                        "nodeId": input_node_id})
            else:
                # Older composer versions expose the input only after opening a menu.
                command("Page.setInterceptFileChooserDialog", {"enabled": True})
                intercept_chooser = True
                menu_point = evaluate("""(()=>{let x=document.querySelector('[role=menuitem]');
                  let r=x?.getBoundingClientRect();return r?{x:r.x+r.width/2,y:r.y+r.height/2}:null})()""")
                if not menu_point:
                    button_point = evaluate(r"""(()=>{let x=[...document.querySelectorAll('[aria-label]')]
                      .find(x=>x.getAttribute('aria-label')==='\u4e0a\u4f20\u53c2\u8003\u7d20\u6750')
                      || document.querySelector('button:has([data-slot="home-input-add-icon"])');
                      let r=x?.getBoundingClientRect();return r?{x:r.x+r.width/2,y:r.y+r.height/2}:null})()""")
                    if not button_point:
                        raise BrowserError("Pippit reference upload button is unavailable")
                    click(button_point)
                    time.sleep(.2)
                    menu_point = evaluate("""(()=>{let x=document.querySelector('[role=menuitem]');
                      let r=x?.getBoundingClientRect();return r?{x:r.x+r.width/2,y:r.y+r.height/2}:null})()""")
                chooser = next((item for item in pending
                                if item.get("method") == "Page.fileChooserOpened"), None)
                if chooser is None and menu_point:
                    click(menu_point)
                if chooser is None and not menu_point:
                    raise BrowserError("Pippit upload input and menu are unavailable")
                until = time.monotonic() + 8
                while chooser is None and time.monotonic() < until:
                    ws.settimeout(min(remaining(5), max(.01, until - time.monotonic())))
                    item = json.loads(ws.recv())
                    pending.append(item)
                    if item.get("method") == "Page.fileChooserOpened":
                        chooser = item
                if not chooser or not chooser.get("params", {}).get("backendNodeId"):
                    raise BrowserError("Pippit did not open the expected file chooser")
                pending.clear()
                command("DOM.setFileInputFiles", {"files": [str(path.resolve())],
                        "backendNodeId": chooser["params"]["backendNodeId"]})
            tracked: set[str] = set()
            # Large image references can take longer than 90 seconds through
            # the account proxy. Keep the wait bounded by the task timeout.
            megabytes = (path.stat().st_size + (1 << 20) - 1) // (1 << 20)
            until = time.monotonic() + min(240, max(90, 60 + megabytes * 8))
            idle_until = time.monotonic() + max(45, min(75, 30 + megabytes * 2))
            upload_started = False
            while time.monotonic() < until and (upload_started or time.monotonic() < idle_until) and create_result is None:
                remaining()
                if pending:
                    item = pending.popleft()
                else:
                    ws.settimeout(min(remaining(5), max(0.01, until - time.monotonic())))
                    try:
                        item = json.loads(ws.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                method = item.get("method")
                params = item.get("params") or {}
                request_id = str(params.get("requestId") or "")
                if method == "Network.requestWillBeSent":
                    request = params.get("request") or {}
                    route = urllib.parse.urlsplit(str(request.get("url") or "")).path
                    if "redirectResponse" in params:
                        registration_requests.pop(request_id, None)
                        tracked.discard(request_id)
                        registration_streams.pop(request_id, None)
                        request_phases.pop(request_id, None)
                    if route.endswith("/asset/prepare_upload_cloud"):
                        request_phases[request_id] = "prepare"
                        upload_started = True
                    elif route.startswith("/upload/v1/"):
                        request_phases[request_id] = "chunk"
                        upload_started = True
                    elif route.endswith("/asset/create_cloud_asset"):
                        request_phases[request_id] = "cloud_asset"
                        upload_started = True
                    if route.endswith("/asset/create_v2") and request.get("method") == "POST":
                        request_phases[request_id] = "registration"
                        upload_started = True
                        try:
                            body = json.loads(request.get("postData") or "null")
                        except ValueError:
                            body = None
                        registration_requests[request_id] = body if isinstance(body, dict) else None
                elif method == "Network.responseReceived":
                    response = params.get("response") or {}
                    route = urllib.parse.urlsplit(str(response.get("url") or "")).path
                    phase = request_phases.get(request_id)
                    status = int(response.get("status") or 0)
                    if phase and status >= 400 and len(upload_failures) < 4:
                        upload_failures.append(f"{phase}:HTTP {status}")
                    if route.endswith("/asset/prepare_upload_cloud"):
                        upload_phases["prepare"] += 1
                    elif route.startswith("/upload/v1/"):
                        upload_phases["chunks"] += 1
                    elif route.endswith("/asset/create_cloud_asset"):
                        upload_phases["cloud_asset"] += 1
                    if route.endswith("/asset/create_v2") and request_id in registration_requests:
                        upload_phases["registration"] += 1
                        if status >= 400:
                            raise BrowserRejected(f"Pippit asset registration HTTP {status}")
                        if 200 <= status < 300:
                            tracked.add(request_id)
                            try:
                                stream = command("Network.streamResourceContent", {"requestId": request_id})
                            except BrowserError:
                                # Older Chrome versions still support getResponseBody.
                                continue
                            registration_streams[request_id] = bytearray()
                            capture_chunk(request_id, stream.get("bufferedData") or "")
                elif method == "Network.dataReceived" and request_id in registration_streams:
                    capture_chunk(request_id, params.get("data") or "")
                elif method == "Network.loadingFailed":
                    upload_phases["network_failed"] += 1
                    phase = request_phases.get(request_id)
                    if phase and len(upload_failures) < 4:
                        error = str(params.get("errorText") or "network failed")
                        upload_failures.append(f"{phase}:{error[:80]}")
                elif method == "Network.loadingFinished" and request_id in tracked:
                    raw = registration_streams.pop(request_id, None)
                    if not raw:
                        try:
                            result = command("Network.getResponseBody", {"requestId": request_id})
                        except BrowserError as exc:
                            raise BrowserError(f"Pippit asset registration receipt unavailable: {exc}") from exc
                        raw = result.get("body") or ""
                        if result.get("base64Encoded"):
                            raw = base64.b64decode(raw)
                    try:
                        create_result = json.loads(raw)
                    except ValueError as exc:
                        raise BrowserError("Pippit asset creation returned invalid JSON") from exc
                    if not isinstance(create_result, dict) or "ret" not in create_result:
                        raise BrowserError("Pippit asset registration returned an invalid receipt")
                    create_body = registration_requests[request_id]
            if create_result is None and not upload_started and urllib.parse.urlsplit(target.get("url") or "").fragment == "pip2api-upload":
                with preparation_budget(5):
                    command("Page.reload", {"ignoreCache": True})
        except (OSError, websocket.WebSocketException) as exc:
            raise BrowserError(f"Pippit browser upload failed: {type(exc).__name__}") from exc
        finally:
            try:
                with preparation_budget(5):
                    clear_composer_attachments()
            except Exception:
                # A failed upload must retain its original error. The next upload
                # will try to clear any remaining composer attachments first.
                pass
            if intercept_chooser:
                try:
                    command("Page.setInterceptFileChooserDialog", {"enabled": False})
                except Exception:
                    pass
            ws.close()
        if create_result is None:
            phases = ", ".join(f"{key}={value}" for key, value in upload_phases.items())
            if not upload_started:
                phases += ", no upload request after file selection"
            if upload_failures:
                phases += ", failures=" + "; ".join(upload_failures)
            raise BrowserError(f"Pippit asset creation did not complete ({phases})")
        if str(create_result.get("ret")) != "0" and create_body:
            # This registration RPC is idempotent by source asset ID.
            return self.post("/api/biz/v3/asset/create_v2", create_body)
        if str(create_result.get("ret")) != "0":
            raise BrowserRejected(f"Pippit asset registration: {str(create_result.get('errmsg') or 'failed')[:200]}")
        return create_result.get("data") or {}
