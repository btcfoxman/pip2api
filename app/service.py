"""Account-aware queue and durable Pippit video task execution."""

from __future__ import annotations

from .reference_usage import public_usage

from .cost_adapter import input_evidence, settle_failed_balance

import os
import logging
import statistics
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .browser import BrowserError, BrowserRejected, browser_alive, start_managed_browser, stop_managed_browser
from .browser_runtime import BrowserRuntime
from .catalog import normalize_request
from .client import PippitClient, PippitError, MediaPreparationSlots
from .errors import public_error
from .media import MediaError
from .preparation import PreparationTimeout, preparation_budget, report, remaining
from .store import Store
from .daily_checkin import AccountCheckinBusy, DailyCheckinMixin, identity_snapshot, validated_credit_state


TERMINAL = {"succeeded", "failed", "expired"}
MAX_CREDIT_ACCOUNT_ATTEMPTS = 2
logger = logging.getLogger(__name__)


class AccountCreditRejected(Exception):
    """The upstream explicitly rejected this account after a terminal result."""


class AccountPoolUnavailable(Exception):
    """No enabled account can accept a new task before upstream submission."""


def _credit_rejected(message: str) -> bool:
    value = message.lower()
    return any(token in value for token in (
        "credit not enough", "credits not enough", "not enough credits",
        "insufficient credits", "insufficient balance"))


def _estimate_cost(normalized: dict[str, Any], costs: list[dict[str, Any]]) -> float:
    """Use observed credits per second when exact media counts have no quote.

    The fallback is limited to observations with the same model, resolution,
    video count and audio count. It applies only when several durations show a
    stable rate, so image-count variants cannot invent a price from one task.
    """
    comparable = [item for item in costs if
                  item["model"] == normalized["model"] and
                  item["resolution"] == normalized["resolution"] and
                  item["video_count"] == len(normalized["videos"]) and
                  item["audio_count"] == len(normalized["audios"])]
    exact = [item for item in comparable if
             item["duration"] == normalized["duration"] and
             item["image_count"] == len(normalized["images"])]
    if exact:
        return max(float(item["cost"]) for item in exact)
    observations = [item for item in comparable if
                    float(item["cost"]) > 0 and int(item["duration"]) > 0]
    if len(observations) < 3 or len({item["duration"] for item in observations}) < 2:
        return 0.0
    rates = [float(item["cost"]) / int(item["duration"]) for item in observations]
    rate = statistics.median(rates)
    if any(abs(sample - rate) > rate * 0.05 for sample in rates):
        return 0.0
    return round(rate * int(normalized["duration"]), 2)


DEFAULT_SETTINGS: dict[str, Any] = {
    "task_workers": 10,
    "media_preparation_concurrency": 4,
    "media_preparation_per_account": 2,
    "preparation_timeout_seconds": 600,
    "media_upload_timeout_seconds": 180,
    "task_queue_capacity": 100,
    "poll_interval_seconds": 8,
    "task_timeout_seconds": 1800,
    "account_maintenance_interval_seconds": 300,
    "daily_checkin_enabled": False,
    "chrome_executable": os.getenv("PIP_CHROME_EXECUTABLE", "/usr/bin/chromium" if os.name != "nt" else "chrome.exe"),
    "chrome_user_data_root": os.getenv("PIP_CHROME_USER_DATA_ROOT", "/app/data/chrome-profiles"),
    "low_balance_disable_threshold": 0,
    "allow_video_reference_inputs": True,
    "excess_media_policy": "reject",
    "prompt_media_reference_cleanup_enabled": True,
}


class Service(DailyCheckinMixin):
    def __init__(self, store: Store):
        self.store = store
        self._pool = ThreadPoolExecutor(max_workers=50, thread_name_prefix="pip-task")
        self._lock = threading.RLock()
        self._active: dict[int, int] = {}
        self._media_slots = MediaPreparationSlots(int(self.settings()["media_preparation_concurrency"]),
            int(self.settings()["media_preparation_per_account"]))
        self._worker_slots = threading.BoundedSemaphore(50)
        self._started = False
        self._stop = threading.Event()
        self._maintenance: threading.Thread | None = None
        self.browser_runtime = BrowserRuntime(store, self.settings)
        self._browser_views: dict[int, tuple[dict[str, Any], bool, float]] = {}
        self._browser_views_lock = threading.RLock()
        self._health_inflight: set[int] = set()
        self._init_daily_checkins()

    def settings(self) -> dict[str, Any]:
        return {**DEFAULT_SETTINGS, **self.store.get_settings()}

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        allowed = set(DEFAULT_SETTINGS)
        filtered = {key: value for key, value in values.items() if key in allowed}
        for key in ("task_workers", "task_queue_capacity", "poll_interval_seconds", "task_timeout_seconds"):
            if key in filtered and not 1 <= int(filtered[key]) <= (3600 if key != "task_queue_capacity" else 10000):
                raise ValueError(f"invalid {key}")
        if "media_preparation_concurrency" in filtered:
            limit = filtered["media_preparation_concurrency"]
            if type(limit) is not int or not 1 <= limit <= 50:
                raise ValueError("media_preparation_concurrency must be an integer from 1 to 50")
        for key, lower, upper in (("media_preparation_per_account", 1, 8),
                                  ("preparation_timeout_seconds", 60, 1800),
                                  ("media_upload_timeout_seconds", 30, 300)):
            if key in filtered and (type(filtered[key]) is not int or not lower <= filtered[key] <= upper):
                raise ValueError(f"invalid {key}")
        with self._lock:
            self.store.update_settings(filtered)
            if {"media_preparation_concurrency", "media_preparation_per_account"} & filtered.keys():
                current = self.settings()
                self._media_slots.resize(current["media_preparation_concurrency"], current["media_preparation_per_account"])
        self._checkin_wakeup.set()
        return self.settings()

    def start(self) -> None:
        self._started = True
        self._maintenance = threading.Thread(target=self._maintain_accounts, daemon=True,
                                             name="pip-account-maintenance")
        self._maintenance.start()
        self._start_daily_checkins()
        for task in reversed(self.store.tasks(1000)):
            if task["status"] == "queued":
                self._pool.submit(self._run, task["id"])
            elif task["status"] in {"submitted", "running"} and task["run_id"] and task["thread_id"]:
                self._pool.submit(self._resume_poll, task["id"])
            elif task["status"] == "preparing":
                if int(task["progress"]) < 30 and not task["run_id"]:
                    # Reference upload has not reached the generation RPC. It is
                    # safe to repeat after a restart, including an interrupted
                    # browser upload; the external task ID stays the same.
                    self.store.update_task(task["id"], {"status": "queued", "progress": 0,
                        "account_id": None, "error_code": "", "error_message": ""})
                    self._pool.submit(self._run, task["id"])
                else:
                    self.store.update_task(task["id"], {"status": "failed", "progress": 100,
                        "error_code": "UPSTREAM_SUBMIT_OUTCOME_UNKNOWN",
                        "error_message": "service restarted during upstream submission; automatic resubmission is disabled",
                        "completed_at": time.time()})

    def stop(self) -> None:
        self._stop.set()
        self._stop_daily_checkins()
        if self._maintenance and self._maintenance.is_alive():
            self._maintenance.join(timeout=5)
        self._pool.shutdown(wait=False, cancel_futures=False)
        for account_id in list(self._browser_views):
            self.close_browser_view(account_id)
        self.browser_runtime.close_all_idle()

    def open_browser_view(self, account_id: int) -> dict[str, Any]:
        with self._browser_views_lock:
            if account_id in self._browser_views:
                account, owned, _ = self._browser_views[account_id]
                self._browser_views[account_id] = (account, owned, time.monotonic())
                return account
            account = self.store.account(account_id, private=True)
            if not account:
                raise KeyError(account_id)
            current, owned = self.browser_runtime.acquire(account)
            self._browser_views[account_id] = (current, owned, time.monotonic())
            return current

    def browser_view(self, account_id: int) -> dict[str, Any]:
        with self._browser_views_lock:
            if account_id not in self._browser_views:
                raise BrowserError("account browser view is closed")
            account, owned, _ = self._browser_views[account_id]
            self._browser_views[account_id] = (account, owned, time.monotonic())
            return account

    def close_browser_view(self, account_id: int) -> None:
        with self._browser_views_lock:
            entry = self._browser_views.pop(account_id, None)
        if entry:
            self.browser_runtime.release(entry[0], entry[1])

    def _maintain_accounts(self) -> None:
        while not self._stop.is_set():
            try:
                rapid = self._maintain_accounts_once()
            except Exception:
                logger.exception('PIP account maintenance failed; retrying')
                rapid = True
            try:
                interval = max(30, int(self.settings()["account_maintenance_interval_seconds"]))
            except (TypeError, ValueError):
                interval = 300
            self._stop.wait(min(15, interval) if rapid else interval)

    def _maintain_accounts_once(self) -> bool:
        with self._browser_views_lock:
            expired = [account_id for account_id, (_, _, touched) in self._browser_views.items()
                       if time.monotonic() - touched > 20 * 60]
        for account_id in expired:
            self.close_browser_view(account_id)
        needs_rapid_recheck = False
        for account in self.store.accounts(private=True):
            if self._stop.is_set():
                break
            if not account["enabled"] or not int(account["cdp_port"] or 0):
                continue
            with self._lock:
                if (self._active.get(int(account['id']), 0)
                        or int(account['id']) in self._checkin_owners):
                    continue
            try:
                checked = self.check_account(int(account["id"]))
                if checked["status"] == "login_required":
                    needs_rapid_recheck = True
            except Exception as exc:
                logger.warning('PIP account maintenance deferred account_id=%s error_type=%s',
                               account['id'], type(exc).__name__)
                needs_rapid_recheck = True
        return needs_rapid_recheck

    def create(self, request: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_request(request)
        settings = self.settings()
        if not bool(settings["allow_video_reference_inputs"]) and normalized["videos"]:
            raise ValueError("video reference inputs are disabled by service settings")
        estimated_cost = _estimate_cost(normalized, self.store.model_costs())
        if not self._has_eligible_account(estimated_cost, set()):
            raise AccountPoolUnavailable("no available Pippit account")
        if self.store.active_count() >= int(settings["task_workers"]) + int(settings["task_queue_capacity"]):
            raise RuntimeError("PIPAPI queue is full")
        task_id = "pip_" + uuid.uuid4().hex[:16]
        task = self.store.create_task(task_id, request, normalized)
        if estimated_cost:
            task = self.store.update_task(task_id, {"estimated_cost": estimated_cost})
        self._pool.submit(self._run, task_id)
        return self.public_task(task)

    def _reserve_account(self, estimated_cost: float = 0, *,
                         exclude_ids: set[int] | None = None) -> dict[str, Any] | None:
        excluded = exclude_ids or set()
        with self._lock:
            if sum(self._active.values()) >= int(self.settings()["task_workers"]):
                return None
            accounts = [item for item in self.store.accounts(private=True)
                        if int(item["id"]) not in excluded and item["enabled"]
                        and int(item['id']) not in self._checkin_owners
                        and item["status"] == "active" and item["proxy_url"]
                        and (item["balance"] is None or float(item["balance"]) >= estimated_cost)]
            accounts.sort(key=lambda item: (-int(item["priority"]), -(float(item["balance"] or 0)), item["id"]))
            for account in accounts:
                account_id = int(account["id"])
                active = self._active.get(account_id, 0)
                if active >= int(account["max_concurrency"]):
                    continue
                self._active[account_id] = active + 1
                return account
        return None

    def _has_eligible_account(self, estimated_cost: float, excluded: set[int]) -> bool:
        return any(int(item["id"]) not in excluded and item["enabled"]
                   and item["status"] == "active" and item["proxy_url"]
                   and (item["balance"] is None or float(item["balance"]) >= estimated_cost)
                   for item in self.store.accounts(private=True))

    def _release_account(self, account_id: int) -> None:
        with self._lock:
            self._active[account_id] = max(self._active.get(account_id, 1) - 1, 0)
            if not self._active[account_id]:
                self._checkin_wakeup.set()

    def check_account(self, account_id: int, *, start_browser: bool = False) -> dict[str, Any]:
        account = self.store.account(account_id, private=True)
        if not account:
            raise KeyError(account_id)
        with self._lock:
            if (account_id in self._checkin_owners or account_id in self._health_inflight
                    or account['status'] in {'logging_in', 'profile_resetting'}):
                raise AccountCheckinBusy('Account browser is busy; account health check is deferred')
            self._health_inflight.add(account_id)
        owned = False
        try:
            account, owned = self.browser_runtime.acquire(account, force_managed=start_browser)
            return self._check_account_live(account)
        finally:
            try:
                self.browser_runtime.release(account, owned)
            finally:
                with self._lock:
                    self._health_inflight.discard(account_id)
                self._checkin_wakeup.set()

    def _check_account_live(self, account: dict[str, Any]) -> dict[str, Any]:
        account_id = int(account["id"])
        def update_check(values, membership=None):
            return self.store.update_account(account_id, values, membership=membership,
                expected={**identity_snapshot(account), 'status': account['status']})
        port = int(account["cdp_port"] or 0)
        if not browser_alive(port):
            return update_check({"status": "login_required",
                                                         "last_error": "Pippit account browser is unavailable"})
        # Chrome exposes a CDP page before Pippit's JavaScript has finished
        # loading. After a service restart, one early fetch failure should not
        # put an otherwise valid account into login_required for an entire
        # maintenance interval. Complete HTTP rejections still fail promptly.
        client = PippitClient(account)
        for attempt in range(3):
            try:
                state = client.account_state()
                break
            except BrowserRejected as exc:
                return update_check({"status": "login_required", "last_error": str(exc)[:300]})
            except BrowserError as exc:
                if attempt == 2:
                    return update_check({"status": "login_required", "last_error": str(exc)[:300]})
                time.sleep(1)
        balance, buckets = validated_credit_state(state)
        project_id = client.browser.project_id()
        threshold = float(self.settings()["low_balance_disable_threshold"] or 0)
        values: dict[str, Any] = {"balance": balance, "balance_details": buckets,
                                  "status": "active", "last_error": ""}
        if project_id:
            values["project_id"] = project_id
        if threshold > 0 and balance < threshold:
            values.update({"enabled": False, "status": "disabled_low_balance",
                           "last_error": f"credit balance below {threshold}"})
        return update_check(values, client.membership(account.get("login_user_id") or ""))

    def _run(self, task_id: str) -> None:
        task = self.store.task(task_id)
        if not task or task["status"] != "queued":
            return
        estimated_cost = float(task.get("estimated_cost") or 0)
        if estimated_cost <= 0:
            estimated_cost = _estimate_cost(task["normalized"], self.store.model_costs())
            if estimated_cost > 0:
                self.store.update_task(task_id, {"estimated_cost": estimated_cost})
        attempted = list(task["attempted_account_ids"])
        credit_reason = task.get("error_message") or "Pippit account has insufficient credits"
        unavailable_code = "INSUFFICIENT_CREDITS" if attempted else "ACCOUNT_POOL_UNAVAILABLE"
        unavailable_message = credit_reason if attempted else "no available Pippit account"
        if not self._has_eligible_account(estimated_cost, set(attempted)):
            self._fail(task_id, unavailable_code, unavailable_message)
            return
        # The executor is only a waiter/dispatcher.  The configurable limit
        # applies to actual upstream work, not to the number of Python threads.
        while not self._stop.is_set():
            current = self.store.task(task_id)
            if not current or current["status"] != "queued":
                return
            if not self._has_eligible_account(estimated_cost, set(attempted)):
                self._fail(task_id, unavailable_code, unavailable_message)
                return
            if not self._worker_slots.acquire(timeout=1):
                continue
            with self._lock:
                if sum(self._active.values()) < int(self.settings()["task_workers"]):
                    break
            self._worker_slots.release()
            time.sleep(1)
        else:
            return
        try:
            while not self._stop.is_set():
                current = self.store.task(task_id)
                if not current or current["status"] != "queued":
                    return
                if len(attempted) >= MAX_CREDIT_ACCOUNT_ATTEMPTS:
                    self._fail(task_id, "INSUFFICIENT_CREDITS", credit_reason)
                    return
                account = None
                account_deadline = time.monotonic() + int(self.settings()["task_timeout_seconds"])
                while not self._stop.is_set() and time.monotonic() < account_deadline:
                    account = self._reserve_account(estimated_cost, exclude_ids=set(attempted))
                    if account or not self._has_eligible_account(
                            estimated_cost, set(attempted)):
                        break
                    self._stop.wait(1)
                if not account:
                    code = "INSUFFICIENT_CREDITS" if attempted else "ACCOUNT_POOL_UNAVAILABLE"
                    message = credit_reason if attempted else "no available Pippit account"
                    self._fail(task_id, code, message)
                    return
                account_id = int(account["id"])
                owned = False
                try:
                    if self._stop.is_set():
                        return
                    self.store.update_task(task_id, {"account_id": account_id,
                        "status": "preparing", "progress": 5, "balance_before": None,
                        "run_id": "", "thread_id": "", "error_code": "", "error_message": ""})
                    settings = self.settings()
                    detail = {"stage": "browser", "completed": 0,
                              "total": sum(len(task["normalized"][k]) for k in ("images", "videos", "audios")),
                              "deadline_at": time.time() + int(settings["preparation_timeout_seconds"])}
                    def progress(stage, changes):
                        detail.update(changes, stage=stage, updated_at=time.time())
                        value = 12 + int(16 * detail["completed"] / max(1, detail["total"]))
                        self.store.update_task(task_id, {"preparation": detail, "progress": value})
                    with preparation_budget(int(settings["preparation_timeout_seconds"]), progress,
                            upload_seconds=int(settings["media_upload_timeout_seconds"]),
                            cancelled=self._stop.is_set):
                        report("browser")
                        account, owned = self.browser_runtime.acquire(account)
                        client = PippitClient(account, store=self.store, media_slots=self._media_slots)
                        # A just-started Chrome can expose CDP before the app is ready.
                        for attempt in range(12):
                            try:
                                before = client.account_state()["available_balance"]
                                break
                            except BrowserError as exc:
                                if "JavaScript request failed" not in str(exc) or attempt == 11:
                                    raise
                                if self._stop.wait(2):
                                    return
                        self.store.update_account(account_id, {"balance": before, "status": "active"})
                        self.store.update_task(task_id, {"balance_before": before, "progress": 12})
                        assets = client.upload_inputs(task["normalized"])
                    self.store.update_task(task_id, {"cost_evidence": {**input_evidence(assets),
                        "reference_usage": (getattr(client, "reference_usage", None)
                            if isinstance(getattr(client, "reference_usage", None), dict) else None)}})
                    if self._stop.is_set():
                        return
                    self.store.update_task(task_id, {"progress": 30})
                    attempted.append(account_id)
                    self.store.update_task(task_id, {"attempted_account_ids": attempted})
                    try:
                        submitted = client.submit(task["normalized"], assets)
                    except BrowserRejected as exc:
                        if not _credit_rejected(str(exc)):
                            self._fail(task_id, "UPSTREAM_REJECTED", str(exc))
                            return
                        raise AccountCreditRejected(str(exc)) from exc
                    except BrowserError as exc:
                        self._fail(task_id, "UPSTREAM_SUBMIT_OUTCOME_UNKNOWN",
                                   str(exc) + "; automatic resubmission is disabled")
                        return
                    self.store.update_task(task_id, {"status": "submitted", "progress": 40,
                                                  "run_id": submitted["run_id"],
                                                  "thread_id": submitted["thread_id"]})
                    self._poll(task_id, client,
                               time.monotonic() + int(self.settings()["task_timeout_seconds"]))
                    return
                except AccountCreditRejected as exc:
                    credit_reason = str(exc)
                    self.store.update_account(account_id, {"last_error": credit_reason[:300]})
                    logger.warning("PIP task %s credit rejection on account %s (attempt %s/%s)",
                                   task_id, account_id, len(attempted), MAX_CREDIT_ACCOUNT_ATTEMPTS)
                    if len(attempted) >= MAX_CREDIT_ACCOUNT_ATTEMPTS:
                        self._fail(task_id, "INSUFFICIENT_CREDITS", credit_reason)
                        return
                    self.store.update_task(task_id, {"status": "queued", "progress": 0,
                        "account_id": None, "run_id": "", "thread_id": "",
                        "balance_before": None, "error_code": "INSUFFICIENT_CREDITS",
                        "error_message": credit_reason})
                    continue
                except PreparationTimeout as exc:
                    self._fail(task_id, "PREPARATION_TIMEOUT", str(exc))
                    return
                except (BrowserError, PippitError, MediaError, ValueError) as exc:
                    self._fail(task_id, type(exc).__name__.upper(), str(exc))
                    return
                except Exception as exc:
                    self._fail(task_id, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")
                    return
                finally:
                    self.browser_runtime.release(account, owned)
                    self._release_account(account_id)
        finally:
            self._worker_slots.release()

    def _resume_poll(self, task_id: str) -> None:
        task = self.store.task(task_id)
        if not task or not task["account_id"]:
            return
        account = self.store.account(task["account_id"], private=True)
        if not account:
            self._fail(task_id, "ACCOUNT_MISSING", "task account was removed")
            return
        self._worker_slots.acquire()
        with self._lock:
            self._active[int(task["account_id"])] = self._active.get(int(task["account_id"]), 0) + 1
        owned = False
        retry_on_other_account = False
        try:
            account, owned = self.browser_runtime.acquire(account)
            self._poll(task_id, PippitClient(account),
                       time.monotonic() + int(self.settings()["task_timeout_seconds"]))
        except AccountCreditRejected as exc:
            attempted = list(task["attempted_account_ids"])
            if int(task["account_id"]) not in attempted:
                attempted.append(int(task["account_id"]))
            reason = str(exc)
            self.store.update_account(int(task["account_id"]), {"last_error": reason[:300]})
            if len(attempted) >= MAX_CREDIT_ACCOUNT_ATTEMPTS:
                self._fail(task_id, "INSUFFICIENT_CREDITS", reason)
            else:
                self.store.update_task(task_id, {"status": "queued", "progress": 0,
                    "account_id": None, "run_id": "", "thread_id": "",
                    "attempted_account_ids": attempted, "balance_before": None,
                    "error_code": "INSUFFICIENT_CREDITS", "error_message": reason})
                retry_on_other_account = True
        except Exception as exc:
            self._fail(task_id, type(exc).__name__.upper(), str(exc))
        finally:
            self.browser_runtime.release(account, owned)
            self._release_account(int(task["account_id"]))
            self._worker_slots.release()
        if retry_on_other_account and not self._stop.is_set():
            self._pool.submit(self._run, task_id)

    def _poll(self, task_id: str, client: PippitClient, deadline: float) -> None:
        errors = 0
        while time.monotonic() < deadline and not self._stop.is_set():
            task = self.store.task(task_id)
            if not task or task["status"] in TERMINAL:
                return
            try:
                state = client.poll(task["run_id"], task["thread_id"])
                errors = 0
            except (BrowserError, PippitError):
                errors += 1
                if errors >= 8:
                    raise
                time.sleep(min(60, 2 ** errors))
                continue
            if state["status"] == "succeeded":
                if not state["result_urls"]:
                    errors += 1
                    if errors < 4:
                        time.sleep(3)
                        continue
                    self._fail(task_id, "RESULT_MISSING", "Pippit completed without a video URL")
                    return
                after = None
                try:
                    after = client.account_state()["available_balance"]
                    self.store.update_account(int(task["account_id"]), {"balance": after})
                except BrowserError:
                    pass
                before = task.get("balance_before")
                finished_at = time.time()
                isolated = not self.store.has_account_overlap(
                    int(task["account_id"]), task_id, task["created_at"], finished_at)
                self.store.update_task(task_id, {"status": "succeeded", "progress": 100,
                    "result_urls": state["result_urls"], "balance_after": after,
                    "actual_cost": max(0, float(before) - float(after))
                        if isolated and before is not None and after is not None else None,
                    "completed_at": finished_at,
                    "cost_evidence": {"balance_isolated": isolated and before is not None and after is not None}})
                return
            if state["status"] == "failed":
                reason = state["error"] or "Pippit video generation failed"
                if _credit_rejected(reason):
                    raise AccountCreditRejected(reason)
                upstream_code = state.get("error_code") or ""
                if upstream_code in {"12009", "12011"}:
                    code = "CONTENT_MODERATION_FAILED"
                elif "video editing task" in reason.lower():
                    code = "VIDEO_EDIT_CONSTRAINT"
                elif (upstream_code == "10001" and
                      "agent callback execute failed: submit generatevideo failed" in reason.lower()):
                    # The agent run is terminal, but its callback does not
                    # establish whether a video job was accepted. Never
                    # resubmit automatically on this ambiguous boundary.
                    code = "UPSTREAM_TEMPORARY"
                elif upstream_code == "99999":
                    code = "UPSTREAM_TEMPORARY"
                else:
                    code = "UPSTREAM_FAILED"
                settle_failed_balance(self.store, task, client)
                self._fail(task_id, code, reason)
                return
            self.store.update_task(task_id, {"status": "running", "progress": max(45, task["progress"])})
            time.sleep(max(2, int(self.settings()["poll_interval_seconds"])))
        if not self._stop.is_set():
            self.store.update_task(task_id, {"status": "expired", "progress": 100,
                "error_code": "UPSTREAM_TIMEOUT", "error_message": "Pippit task timed out; upstream run may continue",
                "completed_at": time.time()})

    def _fail(self, task_id: str, code: str, message: str) -> None:
        self.store.update_task(task_id, {"status": "failed", "progress": 100,
            "error_code": code, "error_message": message[:600], "completed_at": time.time()})

    @staticmethod
    def public_task(task: dict[str, Any]) -> dict[str, Any]:
        result = {"id": task["id"], "object": "video", "created_at": task["created_at"],
                  "status": task["status"], "model": task["model"], "progress": task["progress"],
                  "data": [{"url": url} for url in task["result_urls"]],
                  "account_id": task.get("account_id")}
        if task["status"] in {"failed", "expired"}:
            result["error"] = public_error(task["error_code"], task["error_message"])
        evidence = (task.get("normalized") or {}).get("_cost_evidence") or {}
        usage = public_usage(evidence.get("reference_usage"), task["status"])
        if usage is not None:
            result["billing_usage"] = usage
        return result
