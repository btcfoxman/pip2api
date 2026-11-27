from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from app.catalog import normalize_request
from app.client import MediaPreparationSlots, PippitClient
from app.service import Service
from app.store import Store


def test_two_jobs_on_same_account_prepare_submit_and_poll_independently(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "pip.db"))
    service = Service(store)
    acc = store.upsert_account({"name": "test", "cdp_port": 19301, "proxy_url": "socks5://test:1234",
                                "max_concurrency": 2})
    store.update_account(acc["id"], {"status": "active", "balance": 1000})
    monkeypatch.setattr(service.browser_runtime, "acquire", lambda account: (account, False))
    prepare, submit, poll = (Barrier(2, timeout=5) for _ in range(3))
    calls = []
    client = Mock()
    client.account_state.return_value = {"available_balance": 1000}
    def prepare_inputs(task):
        prepare.wait()
        return {"images": [], "videos": [], "audios": []}
    def submit_run(task, assets):
        submit.wait()
        calls.append(task["prompt"])
        return {"run_id": task["prompt"], "thread_id": "thread-" + task["prompt"]}
    def poll_run(run_id, thread_id):
        assert thread_id == "thread-" + run_id
        poll.wait()
        return {"status": "succeeded", "result_urls": ["https://example.test/" + run_id]}
    client.upload_inputs.side_effect = prepare_inputs
    client.submit.side_effect = submit_run
    client.poll.side_effect = poll_run
    monkeypatch.setattr("app.service.PippitClient", lambda *a, **kw: client)
    try:
        for task_id in ("one", "two"):
            req = {"model": "sd-2-0-mini", "prompt": task_id, "duration": 4}
            store.create_task(task_id, req, normalize_request(req))
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(service._run, ("one", "two")))
        assert sorted(calls) == ["one", "two"]
        for task_id in calls:
            task = store.task(task_id)
            assert task["status"] == "succeeded" and task["run_id"] == task_id
            assert task["result_urls"] == ["https://example.test/" + task_id]
        assert service._active[acc["id"]] == 0
    finally:
        service.stop()


def test_concurrent_identical_content_uploads_once(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "pip.db"))
    account = {"id": 1, "cdp_port": 12345, "project_id": "123", "proxy_url": "socks5://test:1234"}
    download = Barrier(2, timeout=5)
    def fetch(*args):
        download.wait()
        return b"same", "image/png", "a.png"
    monkeypatch.setattr("app.client._download", fetch)
    upload = Mock(return_value={"pippit_asset_id": "asset", "bytes": 4})
    monkeypatch.setattr("app.client.upload_media_bytes", upload)
    monkeypatch.setattr(PippitClient, "_query_asset_ref", lambda self, media, *_: media["pippit_asset_id"])
    slots = MediaPreparationSlots(2)
    def prepare(url):
        client = PippitClient(account, store=store, media_slots=slots)
        return client.upload_inputs({"images": [url], "videos": [], "audios": []})["images"]
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(prepare, ["a", "b"])) == [["asset"], ["asset"]]
    assert upload.call_count == 1


def test_shared_media_slots_resize_and_release_after_error():
    slots = MediaPreparationSlots(1)
    started, entered = Event(), Event()
    def work():
        started.set()
        with slots.slot():
            entered.set()
    with ThreadPoolExecutor(1) as pool, slots.slot():
        future = pool.submit(work)
        assert started.wait(2) and not entered.is_set()
        slots.resize(2)
        future.result(timeout=2)
    slots.resize(1)
    with pytest.raises(ValueError), slots.slot():
        raise ValueError("failed upload")
    with slots.slot():
        assert entered.is_set()
