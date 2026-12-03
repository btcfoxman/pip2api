"""Cooperative preparation deadlines shared by resource waits and browser I/O."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import time


class PreparationTimeout(Exception):
    pass


@dataclass
class Budget:
    deadline: float
    report: object = None
    upload_seconds: float = 180
    cancelled: object = None


_current = ContextVar("pip_preparation", default=None)


def remaining(limit=90.0):
    budget = _current.get()
    if budget is None:
        return float(limit)
    left = budget.deadline - time.monotonic()
    if left <= 0 or (budget.cancelled and budget.cancelled()):
        raise PreparationTimeout("Pippit preparation budget exhausted before generation")
    return min(float(limit), left)


def report(stage, **details):
    remaining()
    budget = _current.get()
    if budget and budget.report:
        budget.report(stage, details)


def upload_seconds():
    budget = _current.get()
    return budget.upload_seconds if budget else 180


@contextmanager
def preparation_budget(seconds, callback=None, *, upload_seconds=180, cancelled=None):
    parent = _current.get()
    deadline = time.monotonic() + seconds
    if parent:
        deadline = min(deadline, parent.deadline)
        callback = callback or parent.report
        cancelled = cancelled or parent.cancelled
    token = _current.set(Budget(deadline, callback, upload_seconds, cancelled))
    try:
        remaining()
        yield
        remaining()
    finally:
        _current.reset(token)


@contextmanager
def bounded_lock(lock, stage):
    report(stage)
    while not lock.acquire(timeout=remaining(.25)):
        remaining()
    try:
        remaining()
        yield
    finally:
        lock.release()
