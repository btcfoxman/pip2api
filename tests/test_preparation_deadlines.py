from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import Mock
import json
import pytest

from app.browser import BrowserError, CDPBrowser
from app.catalog import normalize_request
from app.client import MediaPreparationSlots, PippitClient
from app.errors import public_error
from app.preparation import PreparationTimeout, bounded_lock, preparation_budget, remaining
from app.service import Service
from app.store import Store


def test_account_waiters_do_not_occupy_another_accounts_global_slots():
    slots = MediaPreparationSlots(2, per_account_limit=1)
    entered_a, entered_b, waiting_a = Event(), Event(), Event()
    def waiter(account, event):
        if account == 1:
            waiting_a.set()
        with slots.slot(account):
            event.set()
    with ThreadPoolExecutor(2) as pool:
        with slots.slot(1):
            a = pool.submit(waiter, 1, entered_a)
            assert waiting_a.wait(2)
            b = pool.submit(waiter, 2, entered_b)
            b.result(timeout=2)
            assert entered_b.is_set() and not entered_a.is_set()
        a.result(timeout=2)
    assert slots._active == 0 and slots._accounts == {}


def test_expired_slot_wait_does_not_consume_capacity():
    slots = MediaPreparationSlots(1, 1)
    with slots.slot(1):
        with pytest.raises(PreparationTimeout), preparation_budget(.02):
            with slots.slot(2):
                pytest.fail("expired waiter entered")
        assert slots._active == 1 and slots._accounts == {1: 1}
    with slots.slot(2):
        assert slots._active == 1
    assert slots._active == 0


def test_upload_lock_wait_is_bounded_before_touching_browser(tmp_path, monkeypatch):
    import app.browser as browser
    path = tmp_path / "image.png"
    path.write_bytes(b"fixture")
    lock = Lock()
    monkeypatch.setitem(browser._UPLOAD_LOCKS, 12345, lock)
    lock.acquire()
    try:
        with pytest.raises(PreparationTimeout), preparation_budget(.02):
            CDPBrowser(12345).upload_file(path)
        assert lock.locked()
    finally:
        lock.release()


def test_cdp_event_traffic_cannot_extend_command_deadline(monkeypatch):
    import app.browser as browser
    clock = [0.0]
    class Socket:
        closed = False
        timeouts = []
        def send(self, *_): pass
        def settimeout(self, value): self.timeouts.append(value)
        def recv(self):
            clock[0] += .2
            return json.dumps({"method": "Network.dataReceived"})
        def close(self): self.closed = True
    ws = Socket()
    monkeypatch.setattr(browser.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(browser, "_page", lambda _: {"webSocketDebuggerUrl": "fixture"})
    monkeypatch.setattr(browser.websocket, "create_connection", lambda *a, **kw: ws)
    with pytest.raises(BrowserError, match="deadline"):
        CDPBrowser(12345, timeout=.5).command("Runtime.evaluate")
    assert ws.closed and clock[0] < 1
    assert ws.timeouts[-1] < ws.timeouts[0]


def test_parent_preparation_deadline_is_not_reset_by_upload(monkeypatch):
    import app.preparation as budget
    clock = [0.0]
    monkeypatch.setattr(budget.time, "monotonic", lambda: clock[0])
    with pytest.raises(PreparationTimeout), preparation_budget(10):
        clock[0] = 9
        with preparation_budget(180):
            assert remaining(180) == 1
            clock[0] = 11
            remaining()


def test_expired_preparation_never_dispatches_generation(tmp_path, monkeypatch):
    import app.preparation as budget
    clock = [0.0]
    monkeypatch.setattr(budget.time, "monotonic", lambda: clock[0])
    store = Store(str(tmp_path / "pip.db"))
    service = Service(store)
    service.update_settings({"preparation_timeout_seconds": 60})
    account = store.upsert_account({"name": "fixture", "cdp_port": 12345,
        "proxy_url": "socks5://fixture:1234", "max_concurrency": 2})
    store.update_account(account["id"], {"status": "active", "balance": 1000})
    monkeypatch.setattr(service.browser_runtime, "acquire", lambda a: (a, False))
    client = Mock()
    client.account_state.return_value = {"available_balance": 1000}
    def prepare(_):
        clock[0] += 61
        return {"images": [], "videos": [], "audios": []}
    client.upload_inputs.side_effect = prepare
    monkeypatch.setattr("app.service.PippitClient", lambda *a, **kw: client)
    req = {"model": "sd-2-0-mini", "prompt": "fixture", "duration": 4}
    store.create_task("expired", req, normalize_request(req))
    try:
        service._run("expired")
        task = store.task("expired")
        assert task["status"] == "failed" and task["error_code"] == "PREPARATION_TIMEOUT"
        assert not task["run_id"] and not task["thread_id"]
        assert service._active[account["id"]] == 0
        client.submit.assert_not_called()
        assert public_error(task["error_code"], task["error_message"])["message"] == "视频生成提交失败，请稍后重试~"
    finally:
        service.stop()


def test_each_completed_reference_reports_progress(monkeypatch):
    account = {"id": 1, "cdp_port": 12345, "project_id": "123", "proxy_url": "socks5://fixture:1234"}
    client = PippitClient(account, media_slots=MediaPreparationSlots(2, 1))
    monkeypatch.setattr(client, "_prepare_reference", lambda *a: {"pippit_asset_id": "fixture"})
    events = []
    with preparation_budget(60, lambda stage, detail: events.append((stage, detail))):
        client.upload_inputs({"images": ["first", "second"], "videos": [], "audios": []})
    assert [d["completed"] for stage, d in events if stage == "media_ready"] == [1, 2]
    assert all(d["total"] == 2 for stage, d in events if stage == "media_ready")


def test_preparation_settings_persist_with_defaults_and_dashboard_controls(tmp_path):
    store = Store(str(tmp_path / "pip.db"))
    service = Service(store)
    try:
        defaults = service.settings()
        assert defaults["media_preparation_per_account"] == 2
        assert defaults["preparation_timeout_seconds"] == 600
        assert defaults["media_upload_timeout_seconds"] == 180
        changed = {"media_preparation_per_account": 3, "preparation_timeout_seconds": 900,
                   "media_upload_timeout_seconds": 240}
        service.update_settings(changed)
        assert all(Store(str(store.path)).get_settings()[k] == v for k, v in changed.items())
        from pathlib import Path
        html = Path("app/static/index.html").read_text()
        js = Path("app/static/app.js").read_text()
        for key in changed:
            assert 'name="'+key+'"' in html and 'field("'+key+'")' in js
        with pytest.raises(ValueError): service.update_settings({"preparation_timeout_seconds": 0})
        with pytest.raises(ValueError): service.update_settings({"media_preparation_per_account": 99})
    finally:
        service.stop()
