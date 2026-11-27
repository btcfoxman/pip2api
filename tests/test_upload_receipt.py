import base64
import json
from collections import deque
from unittest.mock import Mock

import pytest

from app.browser import BrowserError, BrowserRejected, CDPBrowser
from app.client import PippitClient
from app.media import MediaError


URL = "https://www.pippit.ai/api/biz/v3/asset/create_v2"


class UploadSocket:
    def __init__(self, reply, streamed, http, *, missing_body=False):
        self.events = deque()
        self.reply = json.dumps(reply).encode()
        self.streamed = streamed
        self.http = http
        self.missing_body = missing_body
        self.body_reads = []

    def event(self, method, request_id, **fields):
        self.events.append({"method": "Network." + method, "params": {"requestId": request_id, **fields}})

    def send(self, message):
        msg = json.loads(message)
        method, params = msg["method"], msg["params"]
        result, error = {}, None
        if method == "Runtime.evaluate":
            result = {"result": {"value": "getBoundingClientRect" in params["expression"]}}
        elif method == "DOM.getDocument":
            result = {"root": {"nodeId": 1}}
        elif method == "DOM.querySelector":
            result = {"nodeId": 2}
        elif method == "DOM.setFileInputFiles":
            self.event("requestWillBeSent", "options", request={"method": "OPTIONS", "url": URL})
            self.event("responseReceived", "options", response={"status": 204, "url": URL})
            self.event("loadingFinished", "options")
            for name in ("current", "later"):
                self.event("requestWillBeSent", name, request={"method": "POST", "url": URL,
                           "postData": json.dumps({"source": name})})
            self.event("responseReceived", "current", response={"status": self.http, "url": URL})
        elif method == "Network.streamResourceContent":
            assert params["requestId"] == "current"
            if self.streamed:
                result = {"bufferedData": base64.b64encode(self.reply[:6]).decode()}
                self.event("dataReceived", "current", data=base64.b64encode(self.reply[6:]).decode())
            else:
                error = {"message": "method not found"}
            self.event("loadingFinished", "current")
        elif method == "Network.getResponseBody":
            self.body_reads.append(params["requestId"])
            if self.missing_body or self.streamed or params["requestId"] != "current":
                error = {"message": "No resource with given identifier found"}
            else:
                result = {"body": self.reply.decode()}
        self.events.append({"id": msg["id"], **({"error": error} if error else {"result": result})})

    def recv(self):
        return json.dumps(self.events.popleft())

    def settimeout(self, timeout):
        pass

    def close(self):
        pass


def upload(monkeypatch, tmp_path, socket, post):
    monkeypatch.setattr("app.browser._upload_page", lambda _: {"webSocketDebuggerUrl": "mock"})
    monkeypatch.setattr("app.browser.websocket.create_connection", lambda *a, **kw: socket)
    browser = CDPBrowser(10001)
    monkeypatch.setattr(browser, "post", post)
    path = tmp_path / "input.png"
    path.write_bytes(b"image")
    return browser.upload_file(path)


@pytest.mark.parametrize("streamed", [False, True])
def test_only_read_the_matching_post_receipt(monkeypatch, tmp_path, streamed):
    sock = UploadSocket({"ret": 0, "data": {"PippitAssetID": "ok"}}, streamed, 200)
    post = Mock()
    assert upload(monkeypatch, tmp_path, sock, post) == {"PippitAssetID": "ok"}
    assert sock.body_reads == ([] if streamed else ["current"])
    post.assert_not_called()


def test_registration_reply_uses_its_own_post_body(monkeypatch, tmp_path):
    sock = UploadSocket({"ret": 1}, True, 200)
    post = Mock(side_effect=BrowserRejected("Pippit ret=1: Something went wrong. Try again."))
    with pytest.raises(BrowserRejected, match="ret=1:"):
        upload(monkeypatch, tmp_path, sock, post)
    post.assert_called_once_with("/api/biz/v3/asset/create_v2", {"source": "current"})


def test_http_rejection_does_not_repeat_registration(monkeypatch, tmp_path):
    post = Mock()
    with pytest.raises(BrowserRejected, match="HTTP 403"):
        upload(monkeypatch, tmp_path, UploadSocket({}, False, 403), post)
    post.assert_not_called()


def test_missing_receipt_does_not_replay_ambiguous_registration(monkeypatch, tmp_path):
    sock = UploadSocket({}, False, 200, missing_body=True)
    post = Mock()
    with pytest.raises(BrowserError, match="registration receipt unavailable"):
        upload(monkeypatch, tmp_path, sock, post)
    assert sock.body_reads == ["current"]
    post.assert_not_called()


def test_reference_failure_identifies_position_without_disclosing_url(monkeypatch):
    client = PippitClient({"cdp_port": 10001, "project_id": "42", "proxy_url": "http://localhost:10809"})
    monkeypatch.setattr(client, "_prepare_reference", Mock(side_effect=[{}, MediaError("Pippit web upload failed")]))
    with pytest.raises(MediaError, match=r"^images 2/2: Pippit web upload failed$"):
        client.upload_inputs({"images": ["a", "b"], "videos": [], "audios": []})
