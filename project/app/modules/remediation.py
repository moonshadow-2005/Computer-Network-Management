"""Fixed, evidence-bound repair plans. Never accept executable input or target addresses."""
from __future__ import annotations

import json
import logging
import threading
import time
from uuid import uuid4

from app.core.db import encode
from app.modules.collector_recovery import CollectorRecovery
from app.modules.remediation_lab import LabUnavailable, RemediationLab

PLANS = {
    "lab_link": ("隔离链路", "对端接口已关闭", "开启实验对端 peer-link",
                 "复读两端运行状态，再从独立端点测试连通性。", "恢复对端关闭状态，实验链路会再次断开。"),
    "lab_address": ("地址配置", "实验地址与登记配置不符", "将 peer-config 恢复到 192.0.2.6/30",
                    "复读地址和直连路由，独立验证目标可达。", "恢复原地址与路由，实验目标会再次不可达。"),
    "collector": ("采集线程", "本项目的周期采集线程已停止", "只重建当前进程已停止的周期线程",
                  "核对线程归属、数据库读取和新的采集记录。", "仅撤回本次创建的线程，原有进程与其他线程不变。"),
}
TTL = 120
UNDO = 300
PENDING = {"detected", "preview", "applying", "verifying", "rolling_back"}
LOG = logging.getLogger(__name__)


class Reject(Exception):
    def __init__(self, message, status=409):
        self.status = status
        super().__init__(message)


def public(value):
    if isinstance(value, dict):
        return {k: public(v) for k, v in value.items() if k not in {"session", "owner"}}
    if isinstance(value, list):
        return [public(v) for v in value]
    return value


class Center:
    """One process owns the poll loop and private namespaces. State changes commit before effects."""
    def __init__(self, service, clock=time.time):
        settings = service.settings
        self.db, self.clock = service.database, clock
        self.lab = settings.remediation_lab and not settings.enable_live
        self.enabled = self.lab or (settings.enable_live and settings.recover_collector and
                                    settings.poll_interval_s > 0 and not settings.remediation_lab)
        self.auto = bool(self.enabled and settings.auto_recover_collector)
        self.network = RemediationLab()
        self.poller = CollectorRecovery(service, self.lab)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.misses = 0
        self.last_attempt = None

    def start(self):
        with self.db.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS remediation_jobs(
                   id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, doc TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS remediation_log(
                   seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES remediation_jobs(id),
                   at REAL NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS remediation_history ON remediation_log(job_id,seq);
                CREATE TABLE IF NOT EXISTS remediation_heartbeat(
                   id INTEGER PRIMARY KEY, seq INTEGER, observed_at TEXT, active_events INTEGER);
            """)
        for row in self.db.rows("SELECT doc FROM remediation_jobs WHERE state IN ('detected','preview','applying','verifying','rolling_back')"):
            job = json.loads(row["doc"])
            pending = job["state"] in {"preview", "detected"}
            self._save(job, "expired" if pending else "interrupted", "system", "进程已重启，旧计划禁止重放，请重新核实。")
        if self.enabled:
            self.poller.start()
            self.worker = threading.Thread(target=self._watch, daemon=True, name="nms-remediation")
            self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(6)
        with self.lock:
            self.network.close()
            self.poller.close()

    def _save(self, job, state, actor, note):
        at = self.clock()
        job.update(state=state, updated=at)
        with self.db.connect() as db:
            db.execute("""INSERT INTO remediation_jobs VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET state=excluded.state,updated=excluded.updated,doc=excluded.doc""",
                (job["id"], job["kind"], state, at, encode(job)))
            db.execute("INSERT INTO remediation_log(job_id,at,actor,state,note) VALUES(?,?,?,?,?)",
                       (job["id"], at, actor, state, note))
        return job

    def _job(self, job_id):
        row = self.db.row("SELECT doc FROM remediation_jobs WHERE id=?", (job_id,))
        if not row:
            raise Reject("未找到处置记录。", 404)
        return json.loads(row["doc"])

    def _latest(self, kind):
        row = self.db.row("SELECT doc FROM remediation_jobs WHERE kind=? ORDER BY rowid DESC LIMIT 1", (kind,))
        return json.loads(row["doc"]) if row else None

    def _adapter(self, kind):
        if self.stop.is_set() or not self.enabled or kind not in PLANS or (not self.lab and kind != "collector"):
            raise Reject("该环境未开放这项处置。", 403)
        return self.poller if kind == "collector" else self.network

    def _detect(self, kind, before, actor):
        job = dict(id=uuid4().hex, kind=kind, before=before, lab=self.lab, created=self.clock())
        return self._save(job, "detected", actor, PLANS[kind][1])

    def _expire(self, job):
        if job and job["state"] == "preview" and self.clock() >= job["expires"]:
            self._save(job, "expired", "system", "预览已超过两分钟，未执行。")

    def prepare(self, kind, actor, inject=False):
        with self.lock:
            executor = self._adapter(kind)
            job = self._latest(kind)
            self._expire(job)
            if job and job["state"] in PENDING - {"detected"}:
                raise Reject("同一对象已有待处理计划，请先核对记录。")
            if inject:
                if not self.lab:
                    raise Reject("禁止向正式采集进程注入故障。", 403)
                if executor is self.network:
                    executor.start()
                if not executor.observe(kind)["healthy"]:
                    raise Reject("已处于异常状态，请先诊断。")
                # Record the intent before even a disposable lab mutation.
                job = dict(id=uuid4().hex, kind=kind, lab=True, created=self.clock())
                self._save(job, "applying", actor, "仅在隔离环境模拟故障。")
                try:
                    snapshot = executor.inject(kind)
                    if snapshot["healthy"]:
                        raise RuntimeError()
                    job["before"] = snapshot
                except Exception:
                    return self._save(job, "failed", actor, "隔离演练启动失败，需人工复核。")
                return self._save(job, "detected", actor, PLANS[kind][1])
            observed = executor.observe(kind)
            if observed["healthy"]:
                raise Reject("当前对象正常，无需修复。")
            if not job or job["state"] != "detected" or observed != job.get("before"):
                job = self._detect(kind, observed, actor)
            # A preview is bound to exactly one owner, generation and namespace.
            if kind != "collector":
                probe = executor.verify(kind, observed)
                job["diagnosis"] = probe
                if not probe["ok"]:
                    return self._save(job, "failed", actor, "独立诊断与观测不一致，禁止执行。")
            else:
                job["diagnosis"] = {"worker_stopped": True, "database_read": True,
                                    "last_run": self._run_id()}
            job.update(owner=actor, expires=self.clock()+TTL)
            return self._save(job, "preview", actor, "已复读故障证据并保存操作前快照，等待确认。")

    def _run_id(self):
        return self.db.row("SELECT COALESCE(MAX(run_id),0) AS id FROM collector_runs")["id"]

    def _restore(self, job, actor, note):
        kind = job["kind"]
        executor = self._adapter(kind)
        self._save(job, "rolling_back", actor, note)
        try:
            executor.rollback(kind, job["before"])
            result = executor.verify(kind, job["before"])
            job["rollback_check"] = result
            if result["ok"]:
                return self._save(job, "rolled_back", actor, "已复测操作前状态。原故障仍需处理。")
        except Exception:
            pass
        return self._save(job, "rollback_failed", actor, "回滚未获验证，停止重试，请人工核查。")

    def _verify(self, job, actor):
        kind, original = job["kind"], job["state"]
        adapter = self._adapter(kind)
        try:
            if adapter.observe(kind) != job["after"]:
                return self._save(job, "superseded", actor, "对象已改变，不覆盖后续状态。")
            result = adapter.verify(kind, True)
            job["verification"] = result
            if result["ok"] and not self.lab:
                service = self.poller.service
                scheduled = service._scheduled_success
                run = None
                if scheduled and scheduled[0] is service._thread and scheduled[1] > job["run_before"]:
                    run = self.db.row("""SELECT run_id,state,finished_at FROM collector_runs
                        WHERE run_id=? AND state='succeeded' AND finished_at IS NOT NULL""", (scheduled[1],))
                result["new_run"] = run
                if not run:
                    if self.clock() < job["deadline"]:
                        return self._save(job, "verifying", actor, "线程已就绪，等待下一次计划采集成功。")
                    # Never stop a functioning live collector just because a target timed out.
                    return self._save(job, "inconclusive", actor, "尚无完整成功轮次，保留运行中的采集线程，转人工核实。")
            if result["ok"]:
                job.setdefault("undo_until", self.clock()+UNDO)
                return self._save(job, "succeeded", actor, "独立复测通过，已归档。")
        except Exception:
            job["verification"] = {"ok": False}
        if not self.lab and self.poller.observe(kind)["healthy"]:
            return self._save(job, "inconclusive", actor, "复测证据不足，保留运行中的线程，请人工核实。")
        if original == "succeeded":
            return self._save(job, "inconclusive", actor, "复测异常，不自动改动已归档对象。")
        return self._restore(job, actor, "复测未通过，尝试撤回本次变更。")

    def act(self, job_id, action, actor):
        with self.lock:
            job = self._job(job_id)
            kind = job["kind"]
            executor = self._adapter(kind)
            self._expire(job)
            if job.get("owner") != actor:
                raise Reject("只能处理本人预览的方案。", 403)
            if job["lab"] != self.lab or self._latest(kind)["id"] != job_id:
                raise Reject("请使用当前环境的最新计划。")
            state = job["state"]
            if action == "verify" and state in {"succeeded", "verifying"}:
                return self._verify(job, actor)
            if action == "rollback" and state == "succeeded" and self.lab:
                if self.clock() >= job["undo_until"] or executor.observe(kind) != job["after"]:
                    raise Reject("已超过回滚期限或对象已变化。")
                return self._restore(job, actor, "操作者要求恢复处置前快照。")
            if state != "preview" or action not in {"confirm", "cancel"}:
                raise Reject("计划已处理、已过期或当前状态不允许此操作。")
            if action == "cancel":
                return self._save(job, "cancelled", actor, "操作者已取消，未执行变更。")
            try:
                match = executor.observe(kind) == job["before"]
            except Exception:
                match = False
            if not match:
                return self._save(job, "superseded", actor, "与预览证据不符，拒绝执行。")
            job["run_before"] = self._run_id()
            job["deadline"] = self.clock() + self.poller.service.settings.poll_interval_s + 300
            self._save(job, "applying", actor, "确认通过，执行预定义操作。")
            try:
                job["after"] = executor.repair(kind, job["before"])
            except Exception:
                try:
                    current = executor.observe(kind)
                    if current == job["before"]:
                        return self._save(job, "failed", actor, "执行未完成，已核实原状态未改变。")
                    if (current["session"] == job["before"]["session"] and
                            current["generation"] == job["before"]["generation"]+1 and current["healthy"]):
                        return self._restore(job, actor, "执行异常，撤回已完成的部分。")
                except Exception:
                    pass
                return self._save(job, "interrupted", actor, "执行结果未知，不重放，请人工核对。")
            self._save(job, "verifying", actor, "执行已返回，开始独立复测。")
            return self._verify(job, actor)

    def tick(self):
        with self.lock:
            for kind in PLANS:
                self._expire(self._latest(kind))
            job = self._latest("collector")
            if job and job["state"] == "verifying":
                scheduled = self.poller.service._scheduled_success
                if (scheduled and scheduled[1] > job["run_before"]) or self.clock() >= job["deadline"]:
                    self._verify(job, "system")
                return
            if self.poller.observe("collector")["healthy"]:
                self.misses = 0
                return
            self.misses += 1
            if self.misses < 3 or (job and job["state"] in PENDING - {"detected"}):
                return
            if not job or job["state"] != "detected":
                job = self._detect("collector", self.poller.observe("collector"), "system")
            if self.auto and self.last_attempt is None:
                self.last_attempt = self.clock()
                plan = self.prepare("collector", "system")
                if plan["state"] == "preview":
                    self.act(plan["id"], "confirm", "system")

    def _watch(self):
        while not self.stop.wait(5):
            try:
                self.tick()
            except Exception:
                LOG.warning("Collector recovery paused; check the local audit log.")

    def describe(self, job):
        # The owner fingerprint is only for authorization, never a public bearer.
        item = public(job)
        item["history"] = self.db.rows("""SELECT at,CASE WHEN actor='system' THEN 'system' ELSE 'operator' END actor,
                       state,note FROM remediation_log WHERE job_id=? ORDER BY seq""", (job["id"],))
        times = {x["state"]: x["at"] for x in reversed(item["history"])}
        def duration(start, end):
            if start not in times or end not in times or times[end] < times[start]:
                return None
            return round(times[end] - times[start], 2)
        item["timing"] = dict(wait_s=duration("detected", "applying"),
                              execution_s=duration("applying", "verifying"),
                              verification_s=duration("verifying", "succeeded"),
                              total_s=duration("detected", "succeeded"))
        return item

    def overview(self):
        jobs = self.db.rows("SELECT doc FROM remediation_jobs ORDER BY rowid DESC LIMIT 30")
        cards = []
        for kind, (title, diagnosis, change, verify, undo) in PLANS.items():
            if not self.lab and kind != "collector":
                continue
            monitor = self.poller if kind == "collector" else self.network
            obs = None
            if (monitor is self.poller and (self.enabled or (self.poller.service.settings.enable_live
                    and self.poller.service.settings.poll_interval_s > 0))) or (
                    monitor is self.network and monitor.available):
                try:
                    obs = monitor.observe(kind)
                except LabUnavailable:
                    pass
            cards.append(dict(kind=kind, title=title, diagnosis=diagnosis, change=change,
                              verify=verify, undo=undo, snapshot=public(obs)))
        return dict(now=self.clock(), enabled=self.enabled, lab=self.lab, auto=self.auto,
                    targets=cards, jobs=[self.describe(json.loads(row["doc"])) for row in jobs])
