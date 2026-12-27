"""Operator-only state changes. No endpoints for scripts, addresses or uploaded backups."""
from typing import Literal

from fastapi import Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, StrictBool

from app.modules.remediation import Reject
from app.modules.remediation_lab import LabConflict, LabUnavailable


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["lab_link", "lab_address", "collector"]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: StrictBool = False


def register_remediation(app, center, guard, reply):
    def run(fn, *args):
        try:
            return reply(center.describe(fn(*args)), data_source="sample" if center.lab else "live")
        except Reject as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except LabUnavailable as exc:
            raise HTTPException(503, "隔离环境不可用。请在支持用户和网络命名空间的 Linux 或 WSL 中启动演练。") from exc
        except LabConflict as exc:
            raise HTTPException(409, "目标已变化，请刷新并重新获取证据。") from exc

    @app.get("/api/v1/remediation")
    def remediation():
        return reply(center.overview(), data_source="sample" if center.lab else "live" if center.enabled else "none")

    @app.get("/api/v1/remediation/{job_id}")
    def detail(job_id: str = Path(pattern="^[0-9a-f]{32}$")):
        return run(center._job, job_id)

    @app.post("/api/v1/remediation/inject")
    def inject(body: Target, actor: str = Depends(guard)):
        return run(center.prepare, body.kind, actor, True)

    @app.post("/api/v1/remediation/preview")
    def preview(body: Target, actor: str = Depends(guard)):
        return run(center.prepare, body.kind, actor)

    @app.post("/api/v1/remediation/{job_id}/{action}")
    def decide(action: Literal["confirm", "cancel", "rollback", "verify"], body: Decision,
               job_id: str = Path(pattern="^[0-9a-f]{32}$"), actor: str = Depends(guard)):
        if action in ("confirm", "rollback") and not body.approved:
            raise HTTPException(422, "请明确确认本次执行或回滚。")
        return run(center.act, job_id, action, actor)
