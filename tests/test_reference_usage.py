import json
import subprocess
import tempfile

import pytest

from app import reference_usage as usage


def test_local_mp4_with_tail_metadata_reuses_existing_file(tmp_path):
    path = tmp_path / "staged.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=10",
                    "-t", "1.6", "-c:v", "mpeg4", "-y", str(path)], check=True, timeout=20)
    # Ordinary MP4 has tail metadata; a partial remote range can miss it.
    assert path.read_bytes().find(b"moov") > path.read_bytes().find(b"mdat")
    assert usage.probe_path(path) == pytest.approx(1.6)
    with tempfile.TemporaryFile("w+b") as staged:
        staged.write(path.read_bytes())
        assert usage.probe_stream(staged) == pytest.approx(1.6)


def test_missing_invalid_or_partial_measurement_never_becomes_zero_or_estimate():
    for value in (None, False, -1, 0, float("nan"), float("inf")):
        assert usage.usage_record([value]) is None
    assert usage.usage_record([4], expected_count=2) is None
    assert usage.usage_record([2000, 2000]) is None
    assert usage.probe_path("https://example.test/video.mp4?private=secret") is None


def test_saved_facts_survive_json_roundtrip_and_terminal_projection():
    record = json.loads(json.dumps(usage.usage_record([4.015, 2], hashes=["a" * 64, "b" * 64])))
    assert usage.public_usage(record, "running") is None
    assert usage.public_usage(record, "failed") is None
    assert usage.public_usage(record, "succeeded") == {
        "version": 1, "input_video_seconds": 6.015, "input_video_seconds_source": "verified"}
    record["billing_usage"]["input_video_seconds"] = 60
    assert usage.public_usage(record, "succeeded") is None
    assert usage.public_usage(usage.usage_record([]), "succeeded")["input_video_seconds_source"] == "none"


def test_pippit_probes_downloaded_bytes_once_and_reuses_verified_content_cache(tmp_path, monkeypatch):
    from app.client import PippitClient
    from app.store import Store
    from app.service import Service
    store = Store(str(tmp_path / "pip.db"))
    calls = []
    client = PippitClient.__new__(PippitClient)
    client.account, client.store, client.browser, client.media_slots = {"id": 1}, store, object(), None
    monkeypatch.setattr(client, "_project", lambda: "1")
    monkeypatch.setattr(client, "_query_asset_ref", lambda *_: {"pippit_asset_id": "v1", "metadata": {}})
    monkeypatch.setattr("app.client._download", lambda *_: (b"existing-video", "video/mp4", "video.mp4"))
    monkeypatch.setattr("app.client.upload_media_bytes", lambda *_args, **_kwargs: {"pippit_asset_id": "v1"})
    monkeypatch.setattr("app.client.probe_bytes", lambda data, _name: calls.append(data) or 6.015)
    normalized = {"images": [], "videos": ["https://example.test/v.mp4"], "audios": [], "model": "fixture"}
    for _ in range(2):
        assert client.upload_inputs(normalized)["videos"] == [{"pippit_asset_id": "v1", "metadata": {}}]
    assert calls == [b"existing-video"]
    normalized.update(upstream_model="fixture", duration=4, resolution="480p", aspect_ratio="16:9")
    task = store.create_task("reference-facts", {}, normalized)
    store.update_task(task["id"], {"status": "succeeded", "cost_evidence": {"reference_usage": client.reference_usage}})
    restarted = Store(str(tmp_path / "pip.db")).task(task["id"])
    assert Service.public_task(restarted)["billing_usage"]["input_video_seconds"] == 6.015
