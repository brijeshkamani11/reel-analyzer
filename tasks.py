"""Background tasks (cloud uploads, edits/conversions) that may outlast one tool call.

A tool call starts or finds the task by a stable key, waits up to the time budget, and otherwise
returns progress plus "call again with the same arguments": the task keeps running and the next call
picks up its result. The same idempotent pattern as analysis and download jobs.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import health


class Task:
    def __init__(self, key: str, label: str):
        self.key, self.label = key, label
        self.started = time.time()
        self.finished: float | None = None
        self.progress = ""
        self.result = None
        self.error: health.Failure | None = None
        self.cancelled = False
        self.done = threading.Event()

    def set_progress(self, text: str) -> None:
        self.progress = text

    @property
    def running(self) -> bool:
        return not self.done.is_set()


_tasks: dict[str, Task] = {}
_lock = threading.Lock()


def start(key: str, label: str, fn: Callable[[Task], object]) -> Task:
    """Start fn(task) in the background, or return the existing task with that key (running, or finished
    within the last hour, so a repeated call collects the result instead of redoing the work)."""
    with _lock:
        t = _tasks.get(key)
        if t and (t.running or (t.error is None and time.time() - (t.finished or 0) < 3600)):
            return t
        t = Task(key, label)
        _tasks[key] = t

    def run():
        try:
            t.result = fn(t)
        except Exception as e:
            t.error = e.failure if hasattr(e, "failure") else health.classify(e)
            health.record(f"task:{label.split(':')[0]}", False, t.error.message, t.error.fix)
        finally:
            t.finished = time.time()
            t.done.set()

    threading.Thread(target=run, name=f"task-{key[:20]}", daemon=True).start()
    return t


def running() -> list[Task]:
    return [t for t in _tasks.values() if t.running]


def forget(key: str) -> None:
    with _lock:
        _tasks.pop(key, None)
