"""A bounded, real R1 -> R6 iperf3 exercise. No permanent listener or device writes."""
import json
import secrets
import subprocess
import threading
import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.core.db import decode, encode, utc_now
from app.modules.iperf_tasks import TaskConflict, TaskUnavailable
from app.modules.remediation import Reject

CLIENT = "host-1"
SERVER = "host-2"
PAIR = {CLIENT, SERVER}
KEY = "exercise.iperf.receiver.v1"
PARAMS = {"duration_s": 1, "target_bps": 2_000_000}
PENDING = {"baseline", "gap"}
RUNNING = {"starting", "retrying", "restoring"}


class ExerciseStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exercise: Literal["receiver_gap"]
    step: Literal["start", "retry", "restore", "cancel"]
    previous: str = Field(pattern=r"^([0-9a-f]{32}|none)$")
    approved: StrictBool


class ReceiverExercise:
    """Single application worker, sharing the regular task manager's endpoint lock."""

    def __init__(self, manager, clock=time.time):
        self.manager = manager
        self.db = manager.database
        self.lock = threading.Lock()
        self.clock = clock
        self.session = uuid4().hex

    def enabled(self):
        s = self.manager.settings
        return bool(s.enable_live and s.enable_iperf3 and s.enable_iperf_drill and not s.remediation_lab
                    and s.iperf_ssh_user == "test-user" and s.iperf_ssh_key
                    and PAIR.issubset(s.iperf_allowed_devices))

    def _read(self):
        item = self.db.row("SELECT value FROM metadata WHERE key=?", (KEY,))
        jobs = decode(item["value"]) if item else []
        if jobs:
            job = jobs[0]
            if job["state"] in PENDING | RUNNING and job["session"] != self.session:
                job.update(state="interrupted", message="服务已重启，旧操作不会重放。")
            elif job["state"] in PENDING and self.clock() >= job["expires"]:
                job.update(state="expired", message="确认期限已过，临时接收端不会自动启动。")
        return jobs

    def _save(self, jobs, state, message, **data):
        job = jobs[0]
        at = utc_now()
        job.update(state=state, message=message, updated=at, **data)
        if state in PENDING:
            job["expires"] = int(self.clock()) + 120
        job["history"].append(dict(at=at, state=state, message=message))
        with self.db.connect() as db:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)", (KEY, encode(jobs[:20])))

    @staticmethod
    def public(job):
        return {k: v for k, v in job.items() if k not in ("owner", "session", "port")}

    def status(self):
        jobs = self._read()
        return {"enabled": self.enabled(), "server_time": int(self.clock()),
                "jobs": [self.public(job) for job in jobs]}

    def _transfer(self, client, server, port):
        result = self.manager._execute(client, server, PARAMS, threading.Event(), exercise_port=port)
        return {k: result[k] for k in ("sent_bytes", "received_bytes", "received_bps", "server_bytes")}

    def _retry(self, client, server, port):
        # Same fixed job parameters, same client, same one-shot server address and port.
        command = self.manager.client_command(server, PARAMS, port)
        result = subprocess.run(self.manager._ssh(client["address"], command), capture_output=True,
                                text=True, timeout=12, check=False)
        return retry_evidence(result.returncode, result.stdout, result.stderr)

    def act(self, request, actor):
        if not self.enabled():
            raise TaskUnavailable("实网服务演练未启用。")
        if not request.approved:
            raise Reject("请明确确认本次演练操作。", 422)
        if not self.lock.acquire(blocking=False):
            raise TaskConflict("正在处理上一步，请稍后刷新。")
        try:
            jobs = self._read()
            step = request.step
            last = jobs[0] if jobs else None
            if request.previous != (last["id"] if last else "none"):
                raise TaskConflict("演练记录已变化，请刷新。")
            if step == "start":
                if last and last["state"] in PENDING:
                    raise TaskConflict("请先完成或取消上一次演练。")
                job = dict(id=uuid4().hex, session=self.session, owner=actor, history=[],
                           client=CLIENT, server=SERVER, port=52000 + secrets.randbelow(1000))
                jobs.insert(0, job)
            else:
                job = last
                if not job or job["state"] not in PENDING:
                    raise TaskConflict("当前阶段不允许该操作，或演练已过期。")
                if job["owner"] != actor:
                    raise Reject("仅发起演练的管理员可以继续。", 403)
                if step == "cancel":
                    self._save(jobs, "cancelled", "演练已取消，不再发起传输。")
                    return self.public(job)
                if job["state"] != {"retry": "baseline", "restore": "gap"}[step]:
                    raise TaskConflict("请按顺序操作，不能重复执行。")
            client, server = self.manager._device(CLIENT), self.manager._device(SERVER)
            if (client["address"], server["address"]) != ("192.168.1.1", "192.168.2.1"):
                raise TaskConflict("登记地址已变化，演练停止。")
            with self.manager.reserve_exercise(PAIR):
                self._perform(jobs, step, client, server)
            return self.public(job)
        finally:
            self.lock.release()

    def _perform(self, jobs, step, client, server):
        port = jobs[0]["port"]
        state, note = {"start": ("starting", "正在建立一次性接收端，验证初次传输。"),
                       "retry": ("retrying", "接收端已自然退出，正在重试同一传输。"),
                       "restore": ("restoring", "已确认重建一次性接收端，正在核对两端传输结果。")}[step]
        self._save(jobs, state, note)
        try:
            if step == "retry":
                evidence = self._retry(client, server, port)
                if evidence:
                    message = ("R1 收到明确的连接拒绝。" if evidence == "refused" else
                               "R1 未建立传输，客户端报告控制消息错误，无法确认 TCP 拒绝。")
                    self._save(jobs, "gap", message + "R6 一次性接收端已退出。", evidence=evidence)
                else:
                    self._save(jobs, "inconclusive", "未获得明确拒绝证据，不判定服务故障。")
                return
            metrics = self._transfer(client, server, port)
        except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
            self._save(jobs, "inconclusive", "未取得两端一致的有效传输记录，请核对授权和测试环境。")
            return
        if step == "start":
            self._save(jobs, "baseline", "初次传输成功，R6 一次性接收端已退出。", before=metrics)
        else:
            self._save(jobs, "restored", "重建接收端后传输成功。两份报告的接收字节数一致，临时接收端已退出。", after=metrics)

def retry_evidence(code, stdout, stderr):
    """Only classify an actual iperf report. SSH, deadlines and ambiguous failures stay unknown."""
    if code not in (0, 1):
        return None
    try:
        body = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("end") or body.get("intervals"):
        return None
    start = body.get("start")
    if not isinstance(start, dict) or start.get("connected") != []:
        return None
    error = body.get("error") or stderr.strip()
    if not isinstance(error, str):
        return None
    error = error.lower()
    if "unable to connect to server" in error and "connection refused" in error:
        return "refused"
    # iperf 3.9 can lose the original connect error during control socket teardown.
    # This only proves the scheduled transfer failed. It cannot prove an OS refusal.
    if code == 1 and error == "iperf3: error - unable to send control message: bad file descriptor":
        return "no_transfer"
    return None
