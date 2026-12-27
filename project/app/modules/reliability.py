"""Independent, bounded reachability sampler. Only registered course identities.
All measurements, rule updates and the heartbeat become visible together.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

from app.collectors import ping
from app.core.db import decode, utc_now
from app.core.network_inventory import NODES
from app.modules import independent_alerts, incidents
from app.modules.alarm_status import AlarmSnapshot, _streak
from app.modules.fault_config import record_ping

PRIMARY = {n["device_id"]: n["node_id"] for n in NODES}
ALLOWED = {n["device_id"]: n["address"] for n in NODES}
ALLOWED["host-1"] = "192.168.1.1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS reachability_clock(
    id INTEGER PRIMARY KEY CHECK(id=1), observer TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0, completed_at TEXT);
CREATE TABLE IF NOT EXISTS reachability_gaps(
    seq INTEGER PRIMARY KEY, previous_at TEXT NOT NULL, resumed_at TEXT NOT NULL,
    seconds INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reachability_marks(
    event_id INTEGER PRIMARY KEY REFERENCES events(event_id),
    first_failure TEXT, confirmed_at TEXT);
"""


def epoch(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timezone missing")
    return dt.timestamp()


def elapsed(start, end):
    if not start or not end:
        return None
    seconds = epoch(end) - epoch(start)
    return int(seconds) if seconds >= 0 else None


def _measure(row):
    try:
        result = ping.probe(row["address"], 3)
    except Exception:
        result = dict(query_status="error", packets_sent=None, packets_received=None,
                      loss_pct=None, rtt_ms=None, error="probe unavailable")
    return row, utc_now(), result


def _targets(db):
    return [r for r in db.rows("""SELECT device_id,address FROM devices
        WHERE role IN ('router-candidate','test-host','dev') AND data_source!='sample'
        ORDER BY device_id""") if ALLOWED.get(r["device_id"]) == r["address"]]


def _evidence(snapshot, key, limit):
    rows = snapshot.pings[key]
    if not rows:
        return "unknown", None
    top = rows[0]
    stamp = top["sampled_at"]
    age = snapshot.now.timestamp() - epoch(stamp)
    if not 0 <= age <= limit:
        return "unknown", stamp
    if snapshot.replied(key):
        return "reply", stamp
    def lost(r):
        return (r["target"] == ALLOWED[key] and (r["packets_sent"] or 0) > 0
                and r["packets_received"] == 0 and r["loss_pct"] == 100)
    if _streak(rows, {"last_seen": stamp}, lost):
        return "loss", stamp
    return "unknown", stamp


def _mark(db, snapshot, at):
    for e in snapshot.events:
        if e["type"] != "ping_unreachable" or e["data_source"] != "live":
            continue
        key = e["event_id"]
        if not db.execute("SELECT 1 FROM reachability_marks WHERE event_id=?", (key,)).fetchone():
            ids = decode(db.execute("SELECT evidence_sample_ids FROM events WHERE event_id=?",
                                    (key,)).fetchone()[0], [])
            sample = ids and db.execute(
                "SELECT sampled_at FROM ping_samples WHERE sample_id=? AND device_id=?",
                (ids[0], e["device_id"])).fetchone()
            db.execute("INSERT INTO reachability_marks(event_id,first_failure) VALUES(?,?)",
                       (key, sample[0] if sample else None))
        if e["alarm_state"] == "confirmed":
            db.execute("""UPDATE reachability_marks SET confirmed_at=?
                       WHERE event_id=? AND confirmed_at IS NULL""", (at, key))


class Pulse:
    def __init__(self, database, settings, stop):
        self.db, self.settings, self.stop = database, settings, stop
        self.interval = settings.pulse_interval_s
        if self.interval and not 15 <= self.interval <= 60:
            raise ValueError("NMS_PULSE_INTERVAL must be 0 or 15..60")
        self.enabled = bool(settings.enable_live and settings.poll_interval_s > 0 and self.interval)
        self.limit = max(45, self.interval * 3)
        self.worker = self.last = self.inventory = None
        self.failed = False
        self.started = time.monotonic()

    def start(self):
        if not self.enabled or self.worker:
            return
        with self.db.connect() as db:
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO reachability_clock(id,observer) VALUES(1,?)",
                       (uuid4().hex,))
        self.started = time.monotonic()
        self.worker = threading.Thread(target=self._loop, name="nms-reachability", daemon=True)
        self.worker.start()

    def join(self):
        if self.worker:
            self.worker.join(timeout=20)

    def inventory_finished(self, run_id, state):
        self.inventory = (time.monotonic(), run_id, state)

    def _loop(self):
        while not self.stop.is_set():
            began = time.monotonic()
            try:
                self.tick()
            except Exception as exc:
                self.failed = True
                logging.getLogger(__name__).warning("Pulse could not commit (%s)", type(exc).__name__)
            # Never overlap runs or issue a burst after a slow write.
            self.stop.wait(max(3.0, self.interval - (time.monotonic() - began)))

    def tick(self):
        if not self.enabled:
            raise RuntimeError("pulse disabled")
        targets = _targets(self.db)
        if not targets:
            raise RuntimeError("no registered targets")
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="nms-ping") as pool:
            observations = list(pool.map(_measure, targets))
        if self.stop.is_set():
            return
        results = {}
        with self.db.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            for row, at, result in observations:
                key = row["device_id"]
                other = db.execute("""SELECT sampled_at FROM ping_samples WHERE device_id=?
                    ORDER BY sampled_at DESC,sample_id DESC LIMIT 1""", (key,)).fetchone()
                # A manual measurement completed first. Do not duplicate its second
                # or move the active event backwards with late negative evidence.
                if other and epoch(other[0]) >= epoch(at):
                    continue
                saved = record_ping(self.db, key, row["address"], at, result, self.settings.fault_threshold)
                independent_alerts.check_latency(self.db, key, saved["sample_id"])
                results[key] = dict(status=result["query_status"], sampled_at=at,
                                    ping_sample_id=saved["sample_id"], loss_pct=result["loss_pct"],
                                    active_event_id=saved["active_event_id"], origin="pulse")
            if not results:
                raise RuntimeError("pulse did not advance")
            now = utc_now()
            snapshot = AlarmSnapshot(self.db, datetime.fromtimestamp(epoch(now), timezone.utc))
            _mark(db, snapshot, now)
            clock = db.execute("SELECT * FROM reachability_clock WHERE id=1").fetchone()
            seq = clock["seq"] + 1
            gap = elapsed(clock["completed_at"], now)
            if gap is not None and gap > self.limit:
                db.execute("INSERT INTO reachability_gaps VALUES(?,?,?,?)",
                           (seq, clock["completed_at"], now, gap))
            db.execute("UPDATE reachability_clock SET seq=?,completed_at=? WHERE id=1", (seq, now))
            nodes = {}
            for key, node in PRIMARY.items():
                if key not in results:
                    continue
                state, at = _evidence(snapshot, key, self.limit)
                nodes[node] = dict(state=state, at=at)
        # The independent watchdog can read the last *committed* cycle even when
        # all SQLite writers block. Never publish a partial or rolled-back batch.
        self.last = dict(observer=clock["observer"], seq=seq, at=now, nodes=nodes,
                         measurements=results, expected=len(targets), gap_s=gap,
                         committed=time.monotonic())
        self.failed = False

    def latest(self, row):
        last = self.last
        key = row["device_id"]
        value = last and last["measurements"].get(key)
        if (value and row["address"] == ALLOWED.get(key)
                and 0 <= time.time() - epoch(value["sampled_at"]) <= self.limit):
            return value.copy()
        return dict(status="unavailable", origin="pulse", ping_sample_id=None,
                    active_event_id=None, loss_pct=None)

    def heartbeat(self):
        if not self.enabled:
            return {"state": "disabled", "nodes": {}, "interval_s": 0}
        last, inventory = self.last, self.inventory
        mono, wall = time.monotonic(), time.time()
        age = mono - (last["committed"] if last else self.started)
        valid = sum(r["status"] == "ok" and 0 <= wall - epoch(r["sampled_at"]) <= self.limit
                    for r in last["measurements"].values()) if last else 0
        stopped = not self.worker or not self.worker.is_alive()
        if stopped or age > self.limit or (last and not 0 <= wall - epoch(last["at"]) <= self.limit):
            state = "stale"
        elif self.failed:
            state = "write_error"
        elif not last:
            state = "starting"
        else:
            state = "ok" if valid == last["expected"] else "partial"
        inv_age = int(mono - (inventory[0] if inventory else self.started))
        if last and state in ("ok", "partial"):
            # A delayed commit can leave just one old sample in an otherwise
            # timely batch. Do not send stale positive/negative node evidence.
            nodes = {key: (n if n["at"] and 0 <= wall - epoch(n["at"]) <= self.limit
                           else dict(at=n["at"], state="unknown"))
                     for key, n in last["nodes"].items()}
        else:
            nodes = {}
        return dict(state=state, nodes=nodes, interval_s=self.interval, deadline_s=self.limit,
                    age_s=int(age) if last else None, expected=last["expected"] if last else 0,
                    measured=valid, inventory_age_s=inv_age,
                    inventory_late=inv_age > max(180, self.settings.poll_interval_s * 3),
                    inventory_run=inventory[1] if inventory else None,
                    inventory_state=inventory[2] if inventory else None,
                    **({k: last[k] for k in ("observer", "seq", "at", "gap_s")}
                       if last else {}))


def witness(path, local, now):
    """A trusted local snapshot only. No fetching remote URLs or accepting API writes."""
    if not path:
        return "unconfigured", {}
    try:
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            return "unavailable", {}
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            return "invalid", {}
        data = json.loads(raw)
        identity = data["observer"]
        if not isinstance(identity, str) or len(identity) != 32 or not local.get("observer"):
            return "invalid", {}
        if identity == local["observer"]:
            return "same_site", {}
        if data["state"] not in ("ok", "partial") or not 0 <= now - epoch(data["at"]) <= 45:
            return "stale", {}
        peers = {}
        for node, primary in local["nodes"].items():
            item = data["nodes"].get(node)
            if not item or item["state"] not in ("reply", "loss"):
                continue
            t = epoch(item["at"])
            if (0 <= now - t <= 45 and t <= epoch(data["at"]) and primary.get("at")
                    and abs(t - epoch(primary["at"])) <= 30):
                peers[node] = {"state": item["state"], "at": item["at"]}
        return ("ready" if peers else "no_overlap"), peers
    except (OSError, AttributeError, ValueError, TypeError, OverflowError, KeyError, RecursionError):
        return "invalid", {}


def correlate(events, nodes, peers):
    """Cluster similar onsets, retaining every event and its individual lifecycle."""
    groups = []
    for event in sorted(events, key=lambda x: (x["first_failure"] or x["first_seen"], x["node"])):
        key = event["node"]
        row = nodes.get(key, {})
        if (event["state"] != "active" or row.get("state") != "loss"
                or event["last_seen"] != row.get("at")):
            continue
        onset = event["first_failure"] or event["first_seen"]
        remote = peers.get(key, {}).get("state")
        if remote == "reply":
            category = "different_paths"
        elif remote == "loss":
            category = "both_loss"
        else:
            category = "single_site"
        group = next((g for g in groups if g["basis"] == category
                      and 0 <= epoch(onset) - epoch(g["since"]) <= 60), None)
        if group is None:
            group = dict(basis=category, since=onset, nodes=[], event_ids=[], confirmed=0)
            groups.append(group)
        group["nodes"].append(key)
        group["event_ids"].append(event["event_id"])
        group["confirmed"] += int(event["alarm_state"] == "confirmed")
    for g in groups:
        multi = len(g["nodes"]) >= 2
        if g["basis"] == "different_paths":
            cause = "第二观测点有响应，优先核对 DEV 到目标的路径和 ICMP 策略。"
        elif g["basis"] == "both_loss":
            cause = ("两个观测点同时失联，先查共同路径和接入设备。" if multi else
                     "两个观测点均失联，核对目标控制台及接入链路。")
        elif multi:
            cause = "多台设备在 60 秒内相继失联，先核对 DEV 出口和共同上游。"
        else:
            cause = "仅有本地连续丢包证据，先核对目标管理协议与接入路径。"
        g.update(summary=cause, root_cause_confirmed=False)
    return groups


def report(pulse):
    heartbeat = pulse.heartbeat()
    if not pulse.enabled:
        return dict(heartbeat=heartbeat, witness="unconfigured", peers={}, groups=[], events=[], gaps=[])
    db = pulse.db
    now = datetime.now(timezone.utc)
    status, peers = witness(pulse.settings.witness_file, heartbeat, now.timestamp())
    # Never aggregate stale cached observations into a current network incident.
    nodes = heartbeat["nodes"] if heartbeat["state"] in ("ok", "partial") else {}
    snapshot = AlarmSnapshot(db, now)
    rows = db.rows("""SELECT e.event_id,e.device_id,e.state,e.first_seen,e.last_seen,
                e.acknowledged_at,e.recovered_at,m.first_failure,m.confirmed_at
            FROM events e LEFT JOIN reachability_marks m USING(event_id)
            WHERE e.type='ping_unreachable' AND e.data_source='live'
            ORDER BY (e.state='active') DESC,e.event_id DESC LIMIT 42""")
    for row in rows:
        snapshot.annotate(row)
        row.update(node=PRIMARY.get(row["device_id"], row["device_id"]),
                   detection_s=elapsed(row["first_failure"], row["confirmed_at"]),
                   acknowledgement_s=elapsed(row["confirmed_at"], row["acknowledged_at"]),
                   recovery_s=elapsed(row["first_failure"], row["recovered_at"]))
    groups = correlate(rows, nodes, peers)
    if groups:
        risks = db.rows("""SELECT risk_id,device_id,rule_id,last_seen,state,data_source FROM risks
            WHERE data_source='live' AND state IN ('open','acknowledged')
            ORDER BY last_seen DESC LIMIT 200""")
        incidents.enrich(groups, snapshot, nodes, rows, risks)
    gaps = db.rows("SELECT * FROM reachability_gaps ORDER BY seq DESC LIMIT 10")
    return dict(heartbeat=heartbeat, witness=status, peers=peers, groups=groups, events=rows, gaps=gaps)
