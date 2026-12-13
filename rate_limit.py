"""Pace ShopGoodwill HTTP requests while allowing limited concurrency."""
from __future__ import annotations

import os
import threading
import time
from typing import Callable

from config import SGW_REQUEST_DELAY_SEC

_lock = threading.Lock()
_last_start_mono: float = 0.0

try:
    SGW_MAX_CONCURRENT = int(os.environ.get("SHOPGOODWILL_MAX_CONCURRENT", "10"))
except ValueError:
    SGW_MAX_CONCURRENT = 10
SGW_MAX_CONCURRENT = max(1, min(SGW_MAX_CONCURRENT, 15))

_inflight = threading.Semaphore(SGW_MAX_CONCURRENT)


def sgw_request_delay_sec() -> float:
    return float(SGW_REQUEST_DELAY_SEC or 0.0)


def sgw_max_concurrent() -> int:
    return int(SGW_MAX_CONCURRENT)


def wait_for_sgw_slot(min_interval: float | None = None) -> None:
    """
    Stagger request *starts* by min_interval, then take an in-flight slot
    (up to SGW_MAX_CONCURRENT concurrent HTTP calls).

    Sleep happens outside the lock so other workers can schedule starts.
    """
    global _last_start_mono
    interval = sgw_request_delay_sec() if min_interval is None else float(min_interval)
    wait = 0.0
    with _lock:
        now = time.monotonic()
        if interval > 0:
            wait = interval - (now - _last_start_mono)
            if wait < 0:
                wait = 0.0
            # Reserve the start time so the next waiter spaces after us
            _last_start_mono = now + wait
        else:
            _last_start_mono = now
    if wait > 0:
        time.sleep(wait)
    _inflight.acquire()


def release_sgw_slot() -> None:
    """Release an in-flight HTTP slot (always pair with wait_for_sgw_slot)."""
    try:
        _inflight.release()
    except ValueError:
        pass


def install_session_delay(session, min_interval: float | None = None) -> None:
    """
    Wrap session.request so every HTTP call is paced and concurrency-capped.
    Safe to call more than once (idempotent marker on session).
    """
    if getattr(session, "_sgw_delay_installed", False):
        return
    original_request: Callable = session.request

    def paced_request(method, url, *args, **kwargs):
        wait_for_sgw_slot(min_interval)
        try:
            return original_request(method, url, *args, **kwargs)
        finally:
            release_sgw_slot()

    session.request = paced_request  # type: ignore[method-assign]
    session._sgw_delay_installed = True
    session._sgw_delay_sec = (
        sgw_request_delay_sec() if min_interval is None else float(min_interval)
    )
    session._sgw_max_concurrent = SGW_MAX_CONCURRENT
