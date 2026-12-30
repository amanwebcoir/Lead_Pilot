"""
Single, non-overlapping background scheduler for:
1. `sync_all_enabled_imap_accounts()` — configurable via IMAP_SYNC_INTERVAL_SEC (default 300s)
2. `process_due_followups()` — configurable via FOLLOWUP_INTERVAL_SEC (default 300s)

Safely prevents duplicate threads, handles all worker errors without crashing the
app, and shuts down cleanly via a `threading.Event`.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_stop_event = threading.Event()
_imap_thread: threading.Thread | None = None
_followup_thread: threading.Thread | None = None
_imap_running = threading.Lock()
_followup_running = threading.Lock()


def _interval(env_name: str, default_sec: int = 300) -> int:
    try:
        return max(30, int(os.getenv(env_name, str(default_sec))))
    except (TypeError, ValueError):
        return default_sec


def _imap_loop() -> None:
    from backend.services_tracking.imap_sync import sync_all_enabled_imap_accounts

    wait_sec = _interval("IMAP_SYNC_INTERVAL_SEC", 300)
    logger.info("IMAP background sync worker started (interval=%ss).", wait_sec)
    while not _stop_event.is_set():
        if _imap_running.acquire(blocking=False):
            try:
                sync_all_enabled_imap_accounts()
            except Exception as exc:
                logger.warning("IMAP background sync cycle failed (%s).", type(exc).__name__)
            finally:
                _imap_running.release()
        _stop_event.wait(wait_sec)
    logger.info("IMAP background sync worker stopped.")


def _followup_loop() -> None:
    from backend.services_tracking.followup_service import process_due_followups

    wait_sec = _interval("FOLLOWUP_INTERVAL_SEC", 300)
    require_approval = (os.getenv("FOLLOWUP_REQUIRE_APPROVAL", "true").strip().lower() != "false")
    logger.info(
        "Follow-up background worker started (interval=%ss, require_approval=%s).",
        wait_sec,
        require_approval,
    )
    while not _stop_event.is_set():
        if _followup_running.acquire(blocking=False):
            try:
                process_due_followups(require_approval=require_approval)
            except Exception as exc:
                logger.warning("Follow-up background cycle failed (%s).", type(exc).__name__)
            finally:
                _followup_running.release()
        _stop_event.wait(wait_sec)
    logger.info("Follow-up background worker stopped.")


def start_tracking_workers() -> dict[str, bool]:
    """Start IMAP sync and follow-up scheduler threads once (idempotent)."""
    global _imap_thread, _followup_thread
    if os.getenv("DISABLE_BACKGROUND_WORKERS", "").strip() in ("1", "true", "yes"):
        return {"imap_started": False, "followup_started": False}

    with _lock:
        _stop_event.clear()
        imap_started = False
        followup_started = False

        if _imap_thread is None or not _imap_thread.is_alive():
            _imap_thread = threading.Thread(
                target=_imap_loop,
                name="leadpilot-imap-sync",
                daemon=True,
            )
            _imap_thread.start()
            imap_started = True

        if _followup_thread is None or not _followup_thread.is_alive():
            _followup_thread = threading.Thread(
                target=_followup_loop,
                name="leadpilot-followup-worker",
                daemon=True,
            )
            _followup_thread.start()
            followup_started = True

        return {"imap_started": imap_started, "followup_started": followup_started}


def stop_tracking_workers(timeout: float = 5.0) -> None:
    """Signal both tracking workers to stop cleanly."""
    global _imap_thread, _followup_thread
    _stop_event.set()
    with _lock:
        for thread in (_imap_thread, _followup_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=timeout)
        _imap_thread = None
        _followup_thread = None
