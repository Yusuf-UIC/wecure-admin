"""Lightweight Server-Sent Events (SSE) realtime hub with PostgreSQL LISTEN/NOTIFY fan-out.

- Uses SQLAlchemy session hooks (`before_commit` for transactional `pg_notify`, `after_commit`
  for immediate in-process dispatch) so rolled-back transactions never emit phantom events.
- Safe to call from both sync FastAPI endpoints (threadpool) and async SSE generators.
- Zero external broker (Redis) required; works identically on PostgreSQL (multi-worker)
  and SQLite (unit tests).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from typing import Any, AsyncIterator, Iterable, Iterator

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from . import config

log = logging.getLogger("wcg.realtime")

CHANNEL_NAME = "wcg_realtime_events"
_PROCESS_PID = os.getpid()


class RealtimeHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._patient_subs: dict[int, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._staff_subs: dict[int, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._stop_event = threading.Event()
        self._listener_thread: threading.Thread | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _deliver_local(self, payload: dict[str, Any]) -> None:
        patient_id = payload.get("patient_id")
        staff_ids = payload.get("staff_user_ids") or []

        with self._lock:
            targets: list[asyncio.Queue[dict[str, Any]]] = []
            if isinstance(patient_id, int):
                targets.extend(self._patient_subs.get(patient_id, ()))
            for sid in staff_ids:
                if isinstance(sid, int):
                    targets.extend(self._staff_subs.get(sid, ()))
            loop = self._loop

        if not targets or loop is None or loop.is_closed():
            return

        def _enqueue() -> None:
            for q in targets:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    # Drop oldest event if a slow consumer fell behind
                    try:
                        q.get_nowait()
                        q.put_nowait(payload)
                    except Exception:
                        pass

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            pass

    def publish_local(self, payload: dict[str, Any]) -> None:
        self._deliver_local(payload)

    def is_patient_online(self, patient_id: int) -> bool:
        with self._lock:
            return bool(self._patient_subs.get(patient_id))

    def broadcast_staff(self, payload: dict[str, Any]) -> None:
        with self._lock:
            targets = [q for qs in self._staff_subs.values() for q in qs]
            loop = self._loop
        if not targets or loop is None or loop.is_closed():
            return

        def _enqueue() -> None:
            for q in targets:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            pass

    @contextmanager
    def patient_queue(self, patient_id: int) -> Iterator[asyncio.Queue[dict[str, Any]]]:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        became_online = False
        with self._lock:
            was_online = bool(self._patient_subs.get(patient_id))
            self._patient_subs[patient_id].add(q)
            became_online = not was_online
        if became_online:
            self.broadcast_staff({"type": "patient_presence", "patient_id": patient_id, "online": True})
        try:
            yield q
        finally:
            became_offline = False
            with self._lock:
                self._patient_subs[patient_id].discard(q)
                if not self._patient_subs[patient_id]:
                    self._patient_subs.pop(patient_id, None)
                    became_offline = True
            if became_offline:
                self.broadcast_staff({"type": "patient_presence", "patient_id": patient_id, "online": False})

    @contextmanager
    def staff_queue(self, user_id: int) -> Iterator[asyncio.Queue[dict[str, Any]]]:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        with self._lock:
            self._staff_subs[user_id].add(q)
        try:
            yield q
        finally:
            with self._lock:
                self._staff_subs[user_id].discard(q)
                if not self._staff_subs[user_id]:
                    self._staff_subs.pop(user_id, None)

    async def subscribe_patient(self, patient_id: int) -> AsyncIterator[dict[str, Any]]:
        with self.patient_queue(patient_id) as q:
            while True:
                yield await q.get()

    async def subscribe_staff(self, user_id: int) -> AsyncIterator[dict[str, Any]]:
        with self.staff_queue(user_id) as q:
            while True:
                yield await q.get()

    def start_pg_listener(self) -> None:
        """Listen on PostgreSQL LISTEN/NOTIFY so multi-worker deployments share events."""
        if not config.DATABASE_URL.startswith("postgresql"):
            return
        if self._listener_thread and self._listener_thread.is_alive():
            return
        self._stop_event.clear()
        self._listener_thread = threading.Thread(
            target=self._pg_listen_loop,
            name="wcg-pg-realtime-listener",
            daemon=True,
        )
        self._listener_thread.start()

    def stop_pg_listener(self) -> None:
        self._stop_event.set()
        # Wake and close all open SSE streams so Uvicorn --reload shuts down cleanly
        with self._lock:
            all_queues = [q for qs in self._patient_subs.values() for q in qs] + [
                q for qs in self._staff_subs.values() for q in qs
            ]
            loop = self._loop
        if all_queues and loop and not loop.is_closed():
            def _close_all() -> None:
                for q in all_queues:
                    try:
                        q.put_nowait({"_shutdown": True})
                    except Exception:
                        pass
            try:
                loop.call_soon_threadsafe(_close_all)
            except RuntimeError:
                pass

    def _pg_listen_loop(self) -> None:
        import psycopg  # psycopg3 (already installed with SQLAlchemy psycopg driver)

        conninfo = config.DATABASE_URL.replace("postgresql+psycopg://", "postgresql://", 1)
        while not self._stop_event.is_set():
            try:
                with psycopg.connect(conninfo, autocommit=True) as conn:
                    conn.execute(f"LISTEN {CHANNEL_NAME}")
                    log.info("PostgreSQL realtime listener attached to channel %s", CHANNEL_NAME)
                    for notify in conn.notifies(timeout=2.0):
                        if self._stop_event.is_set():
                            break
                        try:
                            data = json.loads(notify.payload)
                        except Exception:
                            continue
                        # Skip events already delivered locally in this worker process
                        if data.get("_pid") == _PROCESS_PID:
                            continue
                        self._deliver_local(data)
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                log.warning("PostgreSQL realtime listener disconnected (%s); retrying in 5s", exc)
                self._stop_event.wait(5.0)


hub = RealtimeHub()


def queue_event(
    db: Session,
    event_type: str,
    *,
    patient_id: int | None = None,
    staff_user_ids: Iterable[int | None] = (),
    case_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Attach an event to the current SQLAlchemy transaction (published only if it commits)."""
    staff_clean = sorted({int(sid) for sid in staff_user_ids if sid})
    if patient_id is None and not staff_clean:
        return
    payload: dict[str, Any] = {
        "type": event_type,
        "case_id": case_id or "",
        "patient_id": patient_id,
        "staff_user_ids": staff_clean,
        "ts": int(time.time() * 1000),
        "_pid": _PROCESS_PID,
    }
    if extra:
        payload.update(extra)
    db.info.setdefault("_rt_events", []).append(payload)


@event.listens_for(Session, "before_commit")
def _emit_pg_notify_before_commit(session: Session) -> None:
    events = session.info.get("_rt_events")
    if not events:
        return
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    for evt in events:
        encoded = json.dumps(evt, separators=(",", ":"))
        if len(encoded) < 7500:
            session.execute(
                text("SELECT pg_notify(:ch, :payload)"),
                {"ch": CHANNEL_NAME, "payload": encoded},
            )


@event.listens_for(Session, "after_commit")
def _dispatch_after_commit(session: Session) -> None:
    events = session.info.pop("_rt_events", None)
    if not events:
        return
    for evt in events:
        hub.publish_local(evt)


@event.listens_for(Session, "after_rollback")
def _clear_on_rollback(session: Session) -> None:
    session.info.pop("_rt_events", None)

