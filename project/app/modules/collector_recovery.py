"""Bounded recovery of this process's poll loop. No host or systemd controls."""
from __future__ import annotations

from dataclasses import replace
import threading
import time
from uuid import uuid4

from app.core.db import utc_now
from app.service import CollectorService


class LocalHealthCollector(CollectorService):
    """Exercise the actual poll loop against this application's local SQLite store."""

    def _run_locked(self, device_id=None):
        with self.database.connect() as db:
            events = db.execute("SELECT count(*) FROM events WHERE state='active'").fetchone()[0]
            db.execute("""INSERT INTO remediation_heartbeat(id,seq,observed_at,active_events)
                VALUES (1,1,?,?) ON CONFLICT(id) DO UPDATE SET seq=seq+1,
                observed_at=excluded.observed_at,active_events=excluded.active_events""", (utc_now(), events))


class CollectorRecovery:
    def __init__(self, service, lab):
        self.lab = lab
        self.service = service
        if lab:
            self.service = LocalHealthCollector(service.database, replace(
                service.settings, enable_live=True, snmp_community=None, poll_interval_s=1))
        self.session = uuid4().hex
        self.generation = 0
        self.replaced = None

    def start(self):
        if self.lab:
            self.service.start()

    def close(self):
        if self.lab:
            self.service.stop()

    def observe(self, kind):
        service = self.service
        alive = bool(service._thread and service._thread.is_alive())
        return dict(kind=kind, session=self.session, generation=self.generation, healthy=alive,
                    interval=service.settings.poll_interval_s, lab=self.lab)

    def _stop_poll(self):
        worker = self.service._thread
        self.service._poll_stop.set()
        if worker:
            worker.join(3)
            if worker.is_alive():
                raise RuntimeError("worker still busy")
        self.generation += 1

    def inject(self, kind):
        if not self.lab or not self.observe(kind)["healthy"]:
            raise RuntimeError("only an active laboratory worker may be paused")
        self._stop_poll()
        return self.observe(kind)

    def _heartbeat(self):
        r = self.service.database.row("SELECT seq FROM remediation_heartbeat WHERE id=1")
        return r["seq"] if r else 0

    def repair(self, kind, backup):
        s = self.service
        if (self.observe(kind) != backup or backup["healthy"] or s._stop.is_set()
                or not s.settings.enable_live or s.settings.poll_interval_s <= 0 or s._lock.locked()):
            raise RuntimeError("worker state changed")
        before = self._heartbeat()
        s._poll_stop = threading.Event()
        ready = threading.Event()

        def resume():
            # Confirm that the new worker can read the store before entering the
            # ordinary scheduled loop. Never launch an extra live device poll.
            if s.database.row("SELECT 1 AS ok")["ok"]:
                ready.set()
                s._loop()

        worker = threading.Thread(target=resume, name="nms-collector", daemon=True)
        self.replaced = (worker, backup.copy(), ready, before)
        self.generation += 1
        s._thread = worker
        worker.start()
        return self.observe(kind)

    def rollback(self, kind, backup):
        if not self.replaced or self.replaced[:2] != (self.service._thread, backup):
            raise RuntimeError("worker ownership changed")
        self._stop_poll()
        self.replaced = None
        return self.observe(kind)

    def verify(self, kind, expected):
        if expected is not True:
            after = self.observe(kind)
            return {"ok": not after["healthy"] and after["session"] == expected["session"], "observed": after}
        worker, _, ready, before = self.replaced
        ready.wait(2)
        if self.lab:
            deadline = time.monotonic() + 3
            while self._heartbeat() <= before and time.monotonic() < deadline:
                time.sleep(.08)
        after = self.observe(kind)
        advanced = self._heartbeat() > before if self.lab else None
        return {"ok": bool(ready.is_set() and worker is self.service._thread and after["healthy"]
                           and advanced is not False), "heartbeat_advanced": advanced, "observed": after,
                "database_read": ready.is_set()}
