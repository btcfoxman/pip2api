"""Pippit Web direct-video RPC built from captured browser requests."""

from __future__ import annotations

from .reference_usage import probe_bytes, positive_seconds, usage_record, cached_bytes_duration

import json
import ast
import hashlib
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from weakref import WeakValueDictionary
from typing import Any
from zoneinfo import ZoneInfo

from websocket import WebSocketException

from .browser import BrowserError, CDPBrowser, account_proxy_url
from .catalog import bind_prompt
from .media import MediaError, _download, upload_media, upload_media_bytes
from .store import Store
from .membership import subscription_observation
from .preparation import bounded_lock, remaining, report


_RESOURCE_LOCK_GUARD = threading.Lock()
_RESOURCE_LOCKS = WeakValueDictionary()


def _resource_lock(*key):
    # Callers own a strong reference while waiting or working. Idle keys expire.
    with _RESOURCE_LOCK_GUARD:
        lock = _RESOURCE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _RESOURCE_LOCKS[key] = lock
        return lock


class MediaPreparationSlots:
    """Bound files resident in memory across tasks, including files awaiting upload."""
    def __init__(self, limit: int, per_account_limit: int | None = None):
        self._condition = threading.Condition()
        self._active = 0
        self._limit = limit
        self._per_account_limit = per_account_limit
        self._accounts: dict[int, int] = {}

    def resize(self, limit: int, per_account_limit: int | None = None) -> None:
        with self._condition:
            self._limit = limit
            if per_account_limit is not None:
                self._per_account_limit = per_account_limit
            self._condition.notify_all()

    @contextmanager
    def slot(self, account_id=None):
        report("media_slot")
        with self._condition:
            # Waiting for one account never reserves a global memory slot.
            while (self._active >= self._limit or
                   (account_id is not None and self._per_account_limit is not None and
                    self._accounts.get(account_id, 0) >= self._per_account_limit)):
                self._condition.wait(timeout=remaining(.25))
            remaining()
            self._active += 1
            self._accounts[account_id] = self._accounts.get(account_id, 0) + 1
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._accounts[account_id] -= 1
                if not self._accounts[account_id]:
                    del self._accounts[account_id]
                self._condition.notify_all()


class PippitError(Exception):
    pass


def validate_checkin_result(result: Any) -> None:
    if not isinstance(result, dict):
        raise PippitError("Pippit daily check-in response is not confirmed")
    if "receive_quota" in result:
        quota = result["receive_quota"]
        if isinstance(quota, bool) or not isinstance(quota, (int, float)) or not math.isfinite(quota) or quota < 0:
            raise PippitError("Pippit daily check-in quota is invalid")
        return
    if any(result.get(key) is True for key in ("already_received", "already_checked_in")):
        return
    raise PippitError("Pippit daily check-in response is not confirmed")


class PippitAssetMismatch(PippitError):
    """The upstream asset record belongs to a different uploaded file."""


def _uuid() -> str:
    return str(uuid.uuid4())


def _asset_ref(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items()
            if key not in {"mime", "bytes"}}


def build_video_param(normalized: dict[str, Any], assets: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    ids = {kind: [str(item["pippit_asset_id"]) for item in assets[kind]]
           for kind in ("images", "videos", "audios")}
    prompt = bind_prompt(normalized["prompt"], ids)
    if ids["videos"] and normalized["aspect_ratio"] != "adaptive":
        # The agent may otherwise interpret a reference clip as a video-editing
        # request, for which Pippit rejects an explicitly requested ratio and
        # duration. Keep the caller's structured settings authoritative.
        prompt += ("\n\n参考视频仅作画面与动作参考；这是生成一条全新视频的任务，"
                   "不要剪辑或修改参考视频，也不要沿用参考视频的时长或画幅。"
                   f"最终只生成一条视频，模型 {normalized['upstream_model']}，"
                   f"时长 {normalized['duration']} 秒，分辨率 {normalized['resolution']}，"
                   f"画幅 {normalized['aspect_ratio']}。")
    result: dict[str, Any] = {
        "prompt": prompt,
        "images": [_asset_ref(item) for item in assets["images"]],
        "videos": [_asset_ref(item) for item in assets["videos"]],
        "audios": [_asset_ref(item) for item in assets["audios"]],
        "duration_sec": normalized["duration"],
        "ratio": normalized["aspect_ratio"],
        "resolution": normalized["resolution"],
        "model": normalized["upstream_model"],
        "language": "zh",
    }
    # The direct web tool sends these optional fields explicitly as null.
    result.update({key: None for key in (
        "imitation_videos", "extend_type", "characters", "generate_type", "seed",
        "mini_tool_param", "node_asset_refs", "style_snapshot",
        "partial_edit_videos", "storyboard_param", "task_type",
        "file_pippit_asset_ids", "links", "sug_id",
    )})
    return result


def build_submit_body(param: dict[str, Any], project_id: str,
                      user_info: dict[str, str]) -> dict[str, Any]:
    thread_id, run_id, message_id = _uuid(), _uuid(), _uuid()
    message = {
        "content": [{
            "type": "data", "sub_type": "biz/x_data_direct_tool_call_req",
            "data": json.dumps({"tool_name": "biz/x_tool_name_video_part",
                                "param": json.dumps(param, ensure_ascii=False, separators=(",", ":")),
                                "extra": "{}"},
                               ensure_ascii=False, separators=(",", ":")),
        }],
        "role": "user", "thread_id": thread_id, "run_id": run_id,
        "message_id": message_id, "created_at": int(time.time() * 1000),
    }
    return {
        "project_id": int(project_id), "message": message, "user_info": user_info,
        "agent_name": "pippit_video_part_agent",
        "concurrency_control": {"policy": 1, "conflict_key": run_id},
        "entrance_from": "web_video_direct",
        "run_extra": json.dumps({"babi_param": {"edit_type": "integrated_agent",
            "generate_id": run_id, "user_message_id": message_id, "section_id": run_id,
            "scene_lv1": "ai_agent", "scene_lv2": "front_tool",
            "tool_id": "integrated_agent_canvas", "tab_name": "canvas",
            "enter_from": "home_page_integrated_agent_combo_input_box"},
            "client_extra": {"current_page": "/home", "entrance_from":
                             "home_page_integrated_agent_combo_input_box",
                             "generate_mode": "video_gen", "generate_position": "home",
                             "canvas_type": "integrated_agent", "edit_type": "integrated_agent",
                             "project_id": int(project_id), "position": "canvas",
                             "tab_name": "canvas", "target": "video",
                             "run_source": "video_part", "placement_name": "canvas"}},
            ensure_ascii=False, separators=(",", ":")),
        "request_id": _uuid(),
    }


def _walk_urls(value: Any, result: list[str], parent_key: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item.startswith("https://") and (
                key.lower() in {"url", "video_url", "download_url", "preview_url", "result_url"}
                and ("video" in parent_key.lower() or key.lower() != "url")
            ):
                if item not in result:
                    result.append(item)
            else:
                _walk_urls(item, result, key)
    elif isinstance(value, list):
        for item in value:
            _walk_urls(item, result, parent_key)
    elif isinstance(value, str) and value.startswith(("{", "[")):
        try:
            _walk_urls(json.loads(value), result, parent_key)
        except ValueError:
            pass


def extract_result_urls(run: dict[str, Any]) -> list[str]:
    result: list[str] = []
    for entry in run.get("entry_list") or []:
        if not isinstance(entry, dict):
            continue
        artifact = entry.get("artifact") or {}
        for content in artifact.get("content") or []:
            data = content.get("data") if isinstance(content, dict) else None
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except ValueError:
                    data = None
            if isinstance(data, dict):
                video = data.get("video") or {}
                if isinstance(video, dict):
                    url = video.get("download_url") or video.get("url")
                    if isinstance(url, str) and url.startswith("https://") and url not in result:
                        result.append(url)
        if result:
            continue
        for container in (entry.get("message"), entry.get("artifact")):
            if container:
                _walk_urls(container, result)
    return result


def extract_failure(run: dict[str, Any]) -> tuple[str, str]:
    reason = run.get("fail_reason")
    if isinstance(reason, str) and reason.startswith("{"):
        for decode in (json.loads, ast.literal_eval):
            try:
                reason = decode(reason)
                break
            except (ValueError, SyntaxError):
                continue
    if isinstance(reason, dict):
        code = str(reason.get("code") or "")
        message = str(reason.get("detail") or reason.get("message") or "")
        return code, message[:500]
    return "", str(reason or "")[:500]


class PippitClient:
    def __init__(self, account: dict[str, Any], *, store: Store | None = None,
                 media_slots: MediaPreparationSlots | None = None):
        account_proxy_url(account)
        self.account = account
        self.store = store
        self.media_slots = media_slots
        self._task_project = str(account.get("project_id") or "")
        self.browser = CDPBrowser(int(account["cdp_port"]))

    def account_state(self) -> dict[str, Any]:
        data = self.browser.post("/commerce/v1/benefits/user_credit", {})
        credit = data.get("credit") or {}
        balance = sum(float(credit.get(key) or 0) for key in
                      ("vip_credit", "gift_credit", "purchase_credit"))
        return {"available_balance": balance, "buckets": credit}

    def membership(self, expected_uid: str = "") -> dict[str, Any] | None:
        # Optional during account verification; keep its timeout separate from generation.
        checked_at = time.time()
        try:
            browser = CDPBrowser(int(self.account["cdp_port"]), timeout=5)
            identity = browser.user_info()
            uid = identity["consumer_uid"]
            if not uid or (expected_uid and uid != expected_uid):
                return None
            data = browser.post("/commerce/v1/subscription/user_info", {
                "aid": int(identity["app_id"]), "scene": "vip", "need_sign_info": True,
            })
            return subscription_observation(data, uid, checked_at)
        except (BrowserError, WebSocketException, OSError, KeyError, TypeError, ValueError):
            return None

    def ensure_no_watermark(self) -> str:
        """Enable the account-level no-watermark option when the plan permits it."""
        uid = self.browser.user_info()["consumer_uid"]

        def settings() -> dict[str, Any]:
            data = self.browser.post("/api/biz/v1/user/mget_user_setting", {})
            value = data.get(uid)
            if not isinstance(value, dict) or not isinstance(
                    value.get("aigc_watermark_ban_enabled"), bool):
                raise PippitError("Pippit no-watermark setting could not be read")
            return value

        current = settings()
        if current.get("must_pippit_ai_watermark_enabled") is True:
            return "plan_requires_watermark"
        if current["aigc_watermark_ban_enabled"]:
            return "enabled"
        self.browser.post("/api/biz/v1/user/update_user_setting", {
            "user_settings": {"aigc_watermark_ban_enabled": True},
        })
        updated = settings()
        if (updated.get("must_pippit_ai_watermark_enabled") is True
                or updated["aigc_watermark_ban_enabled"] is not True):
            raise PippitError("Pippit no-watermark setting did not stay enabled")
        return "enabled"

    def daily_checkin(self) -> dict[str, Any]:
        # Standard XHR keeps the website's installed SDK context. Never copy
        # signatures or replay a failed request inside this invocation.
        identity = self.login_identity()
        expected = self.account.get('login_user_id')
        if expected and identity != expected:
            raise PippitError('Pippit daily check-in identity does not match the saved profile')
        timezone = os.getenv('PIP_TIME_ZONE', 'Asia/Taipei')
        ZoneInfo(timezone)
        result = self.browser.daily_checkin_from_page(identity, timezone)
        validate_checkin_result(result)
        return result

    def login_identity(self) -> str:
        deadline = time.monotonic() + 10
        while True:
            try:
                value = self.browser.user_info().get("consumer_uid")
                break
            except BrowserError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.25, remaining))
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) or value == "0":
            raise PippitError("Pippit account identity could not be verified")
        return value

    def _project(self) -> str:
        if not self._task_project:
            with bounded_lock(_resource_lock("project", self.account["cdp_port"]), "project"):
                self._task_project = str(self.browser.ensure_project_id())
        return self._task_project

    def upload_inputs(self, normalized: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        proxy = str(self.account.get("proxy_url") or "")
        project_id = self._project()
        result: dict[str, list[dict[str, Any]]] = {}
        total = sum(len(normalized[k]) for k in ("images", "videos", "audios"))
        completed = 0
        self._reference_durations, self._reference_hashes = [], []
        self.reference_usage = None
        for kind in ("images", "videos", "audios"):
            result[kind] = []
            for index, source in enumerate(normalized[kind], 1):
                report("media", completed=completed, total=total, kind=kind, index=index)
                if source.startswith("pippit:"):
                    uploaded = upload_media(source, kind, browser=self.browser, proxy_url=proxy)
                    reference = self._query_asset_ref(uploaded, kind, project_id)
                    if kind == "videos":
                        # Asset-only references have no staged bytes; omit uncertain units.
                        self._reference_durations.append(None)
                        self._reference_hashes.append(None)
                else:
                    with self.media_slots.slot(self.account.get("id")) if self.media_slots is not None else nullcontext():
                        try:
                            reference = self._prepare_reference(source, kind, proxy, project_id)
                        except MediaError as exc:
                            raise MediaError(f"{kind} {index}/{len(normalized[kind])}: {exc}") from exc
                result[kind].append(reference)
                completed += 1
                report("media_ready", completed=completed, total=total)
        self.reference_usage = usage_record(self._reference_durations,
            expected_count=len(normalized.get("videos") or []), hashes=self._reference_hashes)
        return result

    def _prepare_reference(self, source: str, kind: str, proxy: str, project_id: str) -> dict[str, Any]:
        report("download")
        data, mime, filename = _download(source, kind, proxy)
        remaining()
        def measure(uploaded):
            if kind != "videos":
                return
            seconds = positive_seconds(uploaded.get("_verified_video_seconds"))
            if seconds is None:
                directory = self.store.path.parent / "reference-durations" if self.store is not None and hasattr(self.store, "path") else None
                seconds = cached_bytes_duration(data, filename, directory, measure=probe_bytes)
            uploaded["_verified_video_seconds"] = seconds
            # Also supports direct calls from maintenance/upload tests.
            if not hasattr(self, "_reference_durations"):
                self._reference_durations, self._reference_hashes = [], []
            self._reference_durations.append(seconds)
            self._reference_hashes.append(hashlib.sha256(data).hexdigest())
        if self.store is None:
            uploaded = upload_media_bytes(data, mime, filename, kind, browser=self.browser)
            reference = self._query_asset_ref(uploaded, kind, project_id)
            measure(uploaded)
            return reference
        digest = hashlib.sha256(data).hexdigest()
        account_id = int(self.account["id"])
        with bounded_lock(_resource_lock("asset", account_id, kind, digest), "asset_queue"):
            cached = self.store.media_cache_get(account_id, kind, digest)
            if cached:
                try:
                    reference = self._query_asset_ref(cached, kind, project_id)
                    measure(cached)
                    self.store.media_cache_put(account_id, kind, digest, cached)
                    return reference
                except PippitError:
                    self.store.media_cache_delete(account_id, kind, digest)
            for attempt in range(2):
                uploaded = upload_media_bytes(data, mime, filename, kind, browser=self.browser)
                try:
                    reference = self._query_asset_ref(uploaded, kind, project_id)
                    break
                except PippitAssetMismatch:
                    if attempt:
                        raise
            measure(uploaded)
            self.store.media_cache_put(account_id, kind, digest, uploaded)
            return reference

    def _query_asset_ref(self, uploaded: dict[str, Any], kind: str,
                         project_id: str) -> dict[str, Any]:
        report("asset_verify")
        asset_id = str(uploaded["pippit_asset_id"])
        data = self.browser.post("/api/biz/v1/asset/query", {
            "Base": {"Client": "web"}, "project_id": int(project_id),
            "pippit_asset_ids": [asset_id],
        })
        matches = [record for record in data.get("Assets") or []
                   if str(record.get("PippitAssetID")) == asset_id]
        if not matches:
            raise PippitError("Pippit uploaded asset is not available for submission")
        record = matches[0]
        expected_type = {"images": 1, "videos": 2, "audios": 3}[kind]
        if str(record.get("AssetType")) != str(expected_type):
            raise PippitAssetMismatch(f"Pippit asset type mismatch: expected {kind} asset")
        if kind == "images":
            image_metadata = (record.get("Image") or {}).get("metadata") or {}
            size = image_metadata.get("size")
            if size and uploaded.get("bytes") and int(size) != int(uploaded["bytes"]):
                raise PippitAssetMismatch("Pippit asset content mismatch: image size differs")
            upstream_md5 = str(image_metadata.get("md5") or "").lower()
            if upstream_md5 and uploaded.get("md5") and upstream_md5 != uploaded["md5"]:
                raise PippitAssetMismatch("Pippit asset content mismatch: image checksum differs")
        base = {"asset_id": str(record.get("SourceID") or uploaded.get("asset_id") or ""),
                "pippit_asset_id": asset_id}
        if kind == "images":
            image = record.get("Image") or {}
            metadata = dict(image.get("metadata") or {})
            metadata.setdefault("mime", uploaded.get("mime") or "image/png")
            metadata.setdefault("name", record.get("Name") or "image")
            metadata.setdefault("frame_cnt", 1)
            return {**base, "metadata": metadata, "url": None, "caption": None,
                    "uri": None, "scene_urls": None, "description": None,
                    "name": record.get("Name"), "security_check_scene": None,
                    "securityCheckScene": None}
        if kind == "videos":
            video = record.get("Video") or {}
            metadata = dict(video.get("metadata") or {})
            metadata.setdefault("mime", uploaded.get("mime") or "video/mp4")
            metadata.setdefault("name", record.get("Name") or "video")
            return {**base, "metadata": metadata, "url": None,
                    "description": None, "frames": None,
                    "cover_preview_url": None, "cover_preview_key": None,
                    "player_info": None, "security_check_scene": None,
                    "share_url": None, "time_range": None,
                    "securityCheckScene": None}
        audio = record.get("Audio") or {}
        return {**base, "metadata": None, "url": audio.get("download_url"),
                "description": None, "frames": None, "cover_preview_url": None,
                "cover_preview_key": None, "player_info": None,
                "securityCheckScene": None, "share_url": None,
                "time_range": None, "security_check_scene": None}

    def submit(self, normalized: dict[str, Any], assets: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        project_id = self._project()
        if not project_id.isdigit():
            raise PippitError("open a Pippit video project before submitting")
        param = build_video_param(normalized, assets)
        body = build_submit_body(param, project_id, self.browser.user_info())
        response = self.browser.post("/api/biz/v1/agent/submit_run", body)
        run = response.get("run") or {}
        if not run.get("run_id") or not run.get("thread_id"):
            raise PippitError("Pippit submit response has no run ID or thread ID")
        return {"run_id": str(run["run_id"]), "thread_id": str(run["thread_id"]),
                "state": run.get("state"), "param": param}

    def poll(self, run_id: str, thread_id: str) -> dict[str, Any]:
        data = self.browser.post("/api/biz/v1/agent/get_run",
                                 {"scopes": ["all"], "run_id": run_id, "thread_id": thread_id})
        run = data.get("run") or {}
        if not run:
            raise PippitError("Pippit get_run response has no run")
        state = str(run.get("state") or "")
        status = {"3": "succeeded", "4": "failed", "5": "failed", "9": "failed"}.get(state, "running")
        error_code, error = extract_failure(run)
        return {"status": status, "state": state,
                "result_urls": extract_result_urls(run),
                "error_code": error_code, "error": error}
