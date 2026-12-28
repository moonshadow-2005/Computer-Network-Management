from __future__ import annotations

import asyncio
import csv
import hmac
import io
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.core.db import Database, decode, utc_now
from app.modules.accounting import Accounting
from app.modules import capacity, iperf_evidence, traffic_export
from app.modules.iperf_drill import ReceiverExercise, ExerciseStep
from app.modules.remediation import Center, Reject
from app.modules.remediation_routes import register_remediation
from app.modules.analytics import Analysis, monitoring
from app.modules.alarm_status import AlarmSnapshot
from app.modules.reliability import report as reliability_report
from app.modules.assistant_routes import register_assistant
from app.modules.fault_config import acknowledge_event, diff_snapshots
from app.modules.iperf_tasks import IperfTaskManager, TaskConflict, TaskUnavailable
from app.modules.monthly_profile import UnknownInterface, monthly_profile
from app.modules.perf_accounting import OverlappingIntervals, pair_traffic_report, traffic_report
from app.modules.discovery import topology as discovered_topology
from app.core.network_inventory import registered_nodes
from app.modules.diagnostics import diagnose
from app.modules.security import SERVICE_PROTOCOLS, check_tcp, record_service_check
from app.modules.scan_detection import scan_status
from app.modules.team_auth import team_admin
from app.modules.risk_audit import ACTORS, risk_events as risk_event_rows, record_risk_event
from app.modules.write_limits import RateLimited, WriteLimiter, actor_id
from app.service import CollectorService


WEB = Path(__file__).parent / "web"
APP_VERSION = "0.13.5"

# The application pages load only same-origin CSS/JS and no inline scripts.
# Swagger UI and ReDoc are served from a CDN by FastAPI, so those two paths
# get a relaxed policy instead of breaking the API documentation.
APP_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
           "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
DOCS_CSP = ("default-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "frame-ancestors 'none'; base-uri 'none'")


def _source(data: object) -> str:
    items = data.get("items", []) if isinstance(data, dict) else []
    sources = {item.get("data_source") for item in items if isinstance(item, dict) and item.get("data_source")}
    return next(iter(sources)) if len(sources) == 1 else "mixed" if sources else "none"


def _event_view(item: dict, evidence_limit: int | None, alarms: AlarmSnapshot) -> dict:
    alarms.annotate(item)
    if item.get("interface_id"):
        interface = alarms.interfaces.get(item["interface_id"])
        item["interface_context"] = ({k: interface[k] for k in ("description", "sampled_at", "data_source")}
                                     if interface else None)
        item["impact_note"] = "接口记录反映管理和运行状态，业务影响需结合接口用途与对端观测核实。"
    evidence = decode(item["evidence_sample_ids"], [])
    item["evidence_count"] = len(evidence)
    item["evidence_sample_ids"] = evidence if evidence_limit is None else evidence[:evidence_limit]
    item["evidence_truncated"] = len(item["evidence_sample_ids"]) < len(evidence)
    return item


def reply(data: object, *, data_source: str | None = None, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"request_id": str(uuid4()), "status": "ok",
                         "data_source": data_source or _source(data),
                         "generated_at": utc_now(), "data": data, "error": None},
                        status_code=status_code)


def _list(database: Database, table: str, filters: dict[str, object],
          limit: int, offset: int, order_by: str, *,
          time_column: str | None = None, start: str | None = None,
          end: str | None = None, columns: str = "*") -> dict:
    # All table and column names come from fixed endpoint definitions, never user input.
    conditions = [f"{name}=?" for name, value in filters.items() if value is not None]
    params = [value for value in filters.values() if value is not None]
    if time_column and start is not None and end is not None:
        conditions.extend((f"{time_column}>=?", f"{time_column}<?"))
        params.extend((start, end))
    condition = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    total = database.row(f"SELECT COUNT(*) AS count FROM {table}{condition}", tuple(params))["count"]
    items = database.rows(
        f"SELECT {columns} FROM {table}{condition} ORDER BY {order_by} LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset),
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def _latest_discovery_page(database: Database, device_id: str | None, limit: int,
                           offset: int, *, addresses: bool = False) -> dict:
    # SQLite preserves CROSS JOIN order: look up one indexed discovery per
    # registered device, never one per historical discovery or address.
    table = "interface_addresses" if addresses else "network_discoveries"
    order = "dev.device_id, rec.if_index, rec.address" if addresses else "dev.device_id"
    source = f"""FROM devices dev CROSS JOIN {table} rec
                 WHERE rec.discovery_id=(
                     SELECT n.discovery_id FROM network_discoveries n
                     WHERE n.device_id=dev.device_id
                     ORDER BY n.sampled_at DESC,n.discovery_id DESC LIMIT 1)
                   AND rec.device_id=dev.device_id"""
    params = ()
    if device_id is not None:
        source += " AND dev.device_id=?"
        params = (device_id,)
    with database.connect(read_only=True) as db:
        db.execute("BEGIN")
        total = db.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
        items = [dict(row) for row in db.execute(
            f"SELECT rec.* {source} ORDER BY {order} LIMIT ? OFFSET ?", params + (limit, offset))]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def _utc(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError as exc:
        raise HTTPException(422, "time must be ISO 8601 with timezone") from exc


def _window(from_time: str | None, to_time: str | None) -> tuple[str | None, str | None]:
    if (from_time is None) != (to_time is None):
        raise HTTPException(422, "from and to must be supplied together")
    if from_time is None:
        return None, None
    start, end = _utc(from_time), _utc(to_time)
    if start >= end:
        raise HTTPException(422, "from must precede to")
    return start, end


class CollectRequest(BaseModel):
    device_id: str | None = None


class BaselineRequest(BaseModel):
    device_id: str
    port: int = Field(ge=1, le=65535)
    protocol: str = "tcp"
    allowed: bool
    note: str = Field(default="", max_length=200)


class ProbeRequest(BaseModel):
    device_id: str
    port: int = Field(ge=1, le=65535)
    protocol: str = "tcp"


class ReferenceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    interface_id: str = Field(min_length=1, max_length=128)
    mbps: int | float | None  # Required. Only an explicit null removes a setting.


class IperfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_device_id: str
    server_device_id: str
    duration_s: int = Field(default=2, ge=1, le=3)
    target_bps: int = Field(default=10_000_000, ge=1, le=10_000_000)


class LimitScopeRequest(BaseModel):
    enabled: bool = True
    limit: int = Field(ge=1, le=1000)
    window_s: int = Field(ge=1, le=3600)


class WriteLimitsRequest(BaseModel):
    # Omitted scopes keep their current values, so a partial body can be used
    # to tune one scope without restating the whole configuration.
    global_enabled: bool | None = None
    scopes: dict[str, LimitScopeRequest] = Field(default_factory=dict)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = Database(settings.db_path)
    service = CollectorService(database, settings)
    tasks = IperfTaskManager(database, settings)
    limiter = WriteLimiter(database)
    analysis = Analysis(database)
    accounting = Accounting(database, settings.flow_csv, archive=settings.flow_archive, replay=settings.flow_replay)
    center = Center(service)
    exercise = ReceiverExercise(tasks)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        service.start()
        try:
            center.start()
            yield
        finally:
            center.close()
            service.stop()

    app = FastAPI(title="第 2 组网络管理系统", version=APP_VERSION, lifespan=lifespan)
    app.state.database = database
    app.state.collector = service
    app.state.center = center
    app.state.tasks = tasks
    app.state.exercise = exercise

    # Compress large static assets and JSON payloads when the client supports
    # gzip. The security headers are added in one place so every response,
    # including error responses produced by the exception handlers, carries
    # them. Static assets are versioned by the pages and can be cached for a
    # year; HTML and API responses must always be revalidated.
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        documentation = path in ("/docs", "/redoc")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", DOCS_CSP if documentation else APP_CSP)
        response.headers.setdefault("Cache-Control",
                                    "public, max-age=31536000, immutable"
                                    if path.startswith("/static/") else "no-store")
        return response

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        code = {401: "UNAUTHORIZED", 404: "NOT_FOUND", 409: "CONFLICT", 422: "INVALID_REQUEST",
                429: "RATE_LIMITED", 503: "NOT_READY"}.get(exc.status_code, "REQUEST_ERROR")
        return JSONResponse({"request_id": str(uuid4()), "status": "error", "data_source": "none",
                             "generated_at": utc_now(), "data": None,
                             "error": {"code": code, "message": str(exc.detail), "details": {}}},
                            status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError):
        return JSONResponse({"request_id": str(uuid4()), "status": "error", "data_source": "none",
                             "generated_at": utc_now(), "data": None,
                             "error": {"code": "INVALID_REQUEST", "message": "请求参数无效",
                                       "details": {"fields": [".".join(map(str, x["loc"])) for x in exc.errors()]}}},
                            status_code=422)

    async def require_admin(x_admin_token: str | None = Header(default=None)) -> str:
        token = os.environ.get("NMS_API_TOKEN")
        if not token:
            raise HTTPException(503, "write operations require NMS_API_TOKEN")
        if not x_admin_token or not x_admin_token.isascii():
            raise HTTPException(401, "invalid admin token")
        if not hmac.compare_digest(token.encode(), x_admin_token.encode()) and not (
                settings.enable_live and team_admin(x_admin_token)):
            raise HTTPException(401, "invalid admin token")
        return actor_id(x_admin_token)

    def write_guard(scope: str):
        """Authenticate the management token, then apply the per-scope limit.

        The dependency returns the actor label so routes that record who
        changed something (the limiter configuration itself) can reuse it.
        """

        async def guard(x_admin_token: str | None = Header(default=None)) -> str:
            actor = await require_admin(x_admin_token)
            try:
                limiter.check(actor, scope)
            except RateLimited as exc:
                raise HTTPException(429, str(exc),
                                    headers={"Retry-After": str(exc.retry_after)}) from exc
            return actor

        return guard

    register_assistant(app, require_admin, reply)
    register_remediation(app, center, write_guard("remediation"), reply)

    @app.get("/api/v1/auth/status", dependencies=[Depends(require_admin)])
    async def auth_status():
        return reply({"authenticated": True}, data_source="none")

    @app.get("/api/v1/settings/write-limits", dependencies=[Depends(require_admin)])
    async def get_write_limits():
        return reply(limiter.snapshot(), data_source="configured")

    @app.put("/api/v1/settings/write-limits")
    async def put_write_limits(body: WriteLimitsRequest, actor: str = Depends(write_guard("settings"))):
        try:
            result = limiter.update(body.model_dump(), actor)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return reply(result, data_source="configured")

    @app.get("/static/auth.js", include_in_schema=False)
    async def auth_javascript():
        return Response((WEB / "auth.js").read_text(encoding="utf-8"),
                        media_type="application/javascript; charset=utf-8")

    @app.get("/")
    async def index():
        return HTMLResponse((WEB / "index.html").read_text(encoding="utf-8"))

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # The pages declare an inline SVG icon; this route keeps direct
        # /favicon.ico requests from turning into 404 noise in the logs.
        return Response(status_code=204, headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/static/assistant.js", include_in_schema=False)
    async def assistant_js():
        return Response((WEB / "assistant.js").read_bytes(), media_type="application/javascript; charset=utf-8")

    @app.get("/static/assistant.css", include_in_schema=False)
    async def assistant_style():
        return Response((WEB / "assistant.css").read_bytes(), media_type="text/css; charset=utf-8")

    @app.get("/static/style.css", include_in_schema=False)
    async def style():
        return Response((WEB / "style.css").read_text(encoding="utf-8"),
                        media_type="text/css; charset=utf-8")

    @app.get("/static/topology.js", include_in_schema=False)
    async def topology_javascript():
        return Response((WEB / "topology.js").read_text(encoding="utf-8"),
                        media_type="application/javascript; charset=utf-8")

    @app.get("/static/views.js", include_in_schema=False)
    async def views_javascript():
        return Response((WEB / "views.js").read_text(encoding="utf-8"),
                        media_type="application/javascript; charset=utf-8")

    @app.get("/static/app.js", include_in_schema=False)
    async def javascript():
        return Response((WEB / "app.js").read_text(encoding="utf-8"),
                        media_type="application/javascript; charset=utf-8")

    @app.get("/events/{event_id}", include_in_schema=False)
    async def event_page(event_id: int):
        exists = database.row("SELECT event_id FROM events WHERE event_id=?", (event_id,))
        return HTMLResponse((WEB / "alert-detail.html").read_text(encoding="utf-8"),
                            status_code=200 if exists else 404)

    @app.get("/risks/{risk_id}", include_in_schema=False)
    async def risk_page(risk_id: int):
        exists = database.row("SELECT risk_id FROM risks WHERE risk_id=?", (risk_id,))
        return HTMLResponse((WEB / "alert-detail.html").read_text(encoding="utf-8"),
                            status_code=200 if exists else 404)

    @app.get("/static/alert-detail.js", include_in_schema=False)
    async def alert_javascript():
        return Response((WEB / "alert-detail.js").read_text(encoding="utf-8"),
                        media_type="application/javascript; charset=utf-8")

    @app.get("/static/analytics.js", include_in_schema=False)
    async def analytics_js():
        return Response((WEB / "analytics.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/analytics.css", include_in_schema=False)
    async def analytics_css():
        return Response((WEB / "analytics.css").read_bytes(), media_type="text/css")

    @app.get("/static/accounting.js", include_in_schema=False)
    async def accounting_js():
        return Response((WEB / "accounting.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/accounting.css", include_in_schema=False)
    async def accounting_css():
        return Response((WEB / "accounting.css").read_bytes(), media_type="text/css")

    @app.get("/static/performance-map.js", include_in_schema=False)
    async def performance_map_js():
        return Response((WEB / "performance-map.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/performance-map.css", include_in_schema=False)
    async def performance_map_css():
        return Response((WEB / "performance-map.css").read_bytes(), media_type="text/css")

    @app.get("/static/pricing.css", include_in_schema=False)
    async def pricing_css():
        return Response((WEB / "pricing.css").read_bytes(), media_type="text/css")

    @app.get("/static/pricing-model.js", include_in_schema=False)
    async def pricing_model_js():
        return Response((WEB / "pricing-model.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/pricing-data.js", include_in_schema=False)
    async def pricing_data_js():
        return Response((WEB / "pricing-data.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/pricing.js", include_in_schema=False)
    async def pricing_js():
        return Response((WEB / "pricing.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/iperf-evidence.css", include_in_schema=False)
    async def evidence_css():
        return Response((WEB / "iperf-evidence.css").read_bytes(), media_type="text/css")

    @app.get("/static/iperf-evidence.js", include_in_schema=False)
    async def evidence_js():
        return Response((WEB / "iperf-evidence.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/iperf-drill.js", include_in_schema=False)
    async def drill_js():
        return Response((WEB / "iperf-drill.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/remediation.js", include_in_schema=False)
    async def remediation_js():
        return Response((WEB / "remediation.js").read_bytes(), media_type="application/javascript")

    @app.get("/static/remediation.css", include_in_schema=False)
    async def remediation_css():
        return Response((WEB / "remediation.css").read_bytes(), media_type="text/css")

    @app.get("/api/v1/traffic/matrix")
    def traffic_matrix(from_time: str = Query(alias="from"), to_time: str = Query(alias="to"),
                       source: str = "live", kind: str = "links"):
        start, end = _window(from_time, to_time)
        try:
            return reply(accounting.read(start, end, source, kind), data_source=source)
        except TimeoutError as exc:
            raise HTTPException(503, str(exc)) from exc
        except (ValueError, OverflowError, OSError) as exc:
            raise HTTPException(422, "请核对数据来源、统计口径和时段，最长 31 天。") from exc

    @app.get("/api/v1/analysis")
    def history(from_time: str = Query(alias="from"), to_time: str = Query(alias="to"),
                source: str = "live", slots: int = Query(60, ge=1, le=120), replay: bool = False):
        start, end = _window(from_time, to_time)
        try:
            return reply(analysis.read(start, end, source, slots, replay=replay), data_source=source)
        except TimeoutError as exc:
            raise HTTPException(503, str(exc)) from exc
        except (ValueError, OverflowError, OSError) as exc:
            raise HTTPException(422, "请选择有效数据来源和不超过 31 天的时间段。") from exc

    @app.get("/static/reliability.js", include_in_schema=False)
    async def reliability_js():
        return Response((WEB / "reliability.js").read_bytes(), media_type="application/javascript")

    @app.get("/api/v1/monitor/heartbeat")
    async def heartbeat():
        # Keep independent from SQLite reads so a stalled writer remains observable.
        return reply(service.pulse.heartbeat(), data_source="live" if service.pulse.enabled else "none")

    @app.get("/api/v1/monitor/reliability")
    def reliability():
        return reply(reliability_report(service.pulse), data_source="live" if service.pulse.enabled else "none")

    @app.get("/api/v1/monitoring")
    def monitoring_status():
        return reply(monitoring(database, settings.poll_interval_s), data_source="live")

    @app.get("/api/v1/health")
    async def health():
        return reply({"version": APP_VERSION, "database": "ok", "live_enabled": settings.enable_live,
                      "poll_interval_s": settings.poll_interval_s,
                      "snmp_configured": bool(settings.snmp_community),
                      "service_probe_enabled": settings.enable_service_probe,
                      "iperf3_enabled": settings.enable_iperf3,
                      "iperf3_allowed_devices": list(settings.iperf_allowed_devices)},
                     data_source="none")

    @app.get("/api/v1/overview")
    async def overview():
        counts = {}
        for table in ("devices", "interfaces", "routes", "ping_samples", "metric_samples", "events", "risks"):
            counts[table] = database.row(f"SELECT COUNT(*) AS n FROM {table}")["n"]
        alarms = AlarmSnapshot(database)
        counts["machines"] = len(alarms.nodes)
        counts["active_events"] = len(alarms.events)
        counts["confirmed_alarms"] = len(alarms.confirmed)
        counts["observation_events"] = len(alarms.events) - len(alarms.confirmed)
        # Read global counts and the five most recent unresolved rows from one
        # snapshot, independent of filters and pagination in the security panel.
        with database.connect(read_only=True) as db:
            db.execute("BEGIN")
            totals = db.execute("""SELECT COUNT(*) AS unresolved, COUNT(CASE WHEN state='open' THEN 1 END) AS pending
                                   FROM risks WHERE state IN ('open','acknowledged')""").fetchone()
            counts.update(open_risks=totals["pending"], unresolved_risks=totals["unresolved"])
            # Group open items by what the evidence establishes. The states
            # belong to security review and do not drive availability alarms.
            groups = db.execute(
                """SELECT count(CASE WHEN data_source='sample' THEN 1 END) AS samples,
                          count(CASE WHEN rule_id='snmp_common_default_read_access'
                                   AND data_source='live' THEN 1 END) AS defaults,
                          count(CASE WHEN rule_id GLOB 'tcp_port_scan_*'
                                   AND data_source='live' THEN 1 END) AS scans
                   FROM risks WHERE state IN ('open','acknowledged')""").fetchone()
            counts.update(default_snmp_risks=groups["defaults"], scan_observations=groups["scans"],
                          sample_unresolved_risks=groups["samples"])
            recent_risks = [dict(row) for row in db.execute(
                """SELECT risk_id,device_id,rule_id,level,state,last_seen,data_source FROM risks
                   WHERE state IN ('open','acknowledged') ORDER BY last_seen DESC,risk_id DESC LIMIT 5""")]
        run = database.row("SELECT * FROM collector_runs ORDER BY run_id DESC LIMIT 1")
        if run:
            run["details"] = decode(run["details"], [])
        return reply({"counts": counts, "recent_alarms": alarms.confirmed[:5], "latest_collector_run": run, "recent_unresolved_risks": recent_risks,
                      "notice": "设备初始清单来自课程文档；实际采样需查看 data_source 与时间。"},
                     data_source="mixed")

    @app.get("/api/v1/devices")
    async def devices(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                offset: int = Query(0, ge=0)):
        result = _list(database, "devices", {"device_id": device_id}, limit, offset, "device_id")
        mapping = {member: n for n in registered_nodes(database.rows("SELECT * FROM devices")) for member in n["member_ids"]}
        for item in result["items"]:
            node = mapping[item["device_id"]]
            item.update(node_id=node["node_id"], node_label=node["label"], test_roles=node["test_roles"])
        return reply(result)

    @app.get("/api/v1/interfaces")
    async def interfaces(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                   offset: int = Query(0, ge=0)):
        with database.transaction(read_only=True) as db:
            data = _list(database, "interfaces", {"device_id": device_id}, limit, offset, "device_id,if_index")
            capacity.annotate_interfaces(db, data["items"])
        return reply(data)

    @app.get("/api/v1/interfaces/reference-history", dependencies=[Depends(require_admin)])
    def reference_history(interface_id: str = Query(min_length=1, max_length=128),
                          before: int | None = Query(None, ge=1, le=2**63-1),
                          limit: int = Query(20, ge=1, le=100)):
        return reply(capacity.changes(database, interface_id, before, limit), data_source="configured")

    @app.put("/api/v1/interfaces/reference-speed")
    def set_reference_speed(body: ReferenceChange, actor: str = Depends(write_guard("settings"))):
        try:
            item = capacity.configure(database, body.interface_id, body.mbps, actor=actor)
        except LookupError as exc:
            raise HTTPException(404, "接口不存在。") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return reply(item, data_source=item["data_source"])

    @app.get("/api/v1/routes")
    async def routes(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
               offset: int = Query(0, ge=0)):
        return reply(_list(database, "routes", {"device_id": device_id}, limit, offset, "device_id,destination"))

    @app.get("/api/v1/topology")
    async def topology():
        result = discovered_topology(database)
        sources = {e["data_source"] for e in result["edges"]}
        return reply(result, data_source=next(iter(sources)) if len(sources) == 1 else "mixed")

    @app.get("/api/v1/network-discoveries")
    async def network_discoveries(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                                  offset: int = Query(0, ge=0), latest: bool = False):
        if latest:
            data = _latest_discovery_page(database, device_id, limit, offset)
        else:
            data = _list(database, "network_discoveries", {"device_id": device_id}, limit, offset, "discovery_id DESC")
        for item in data["items"]:
            item["issues"] = decode(item["issues"], [])
        return reply(data)

    @app.get("/api/v1/interface-addresses")
    async def interface_addresses(device_id: str | None = None, discovery_id: int | None = None,
                                  limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), latest: bool = False):
        if latest:
            if discovery_id is not None:
                raise HTTPException(422, "latest and discovery_id cannot be combined")
            return reply(_latest_discovery_page(database, device_id, limit, offset, addresses=True))
        return reply(_list(database, "interface_addresses", {"device_id": device_id, "discovery_id": discovery_id},
                           limit, offset, "address_id DESC"))

    @app.get("/api/v1/config-snapshots")
    async def config_snapshots(device_id: str | None = None,
                         from_time: str | None = Query(default=None, alias="from"),
                         to_time: str | None = Query(default=None, alias="to"),
                         limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                         summary: bool = False):
        start, end = _window(from_time, to_time)
        data = _list(database, "config_snapshots", {"device_id": device_id}, limit, offset,
                     "snapshot_id DESC", time_column="sampled_at", start=start, end=end,
                     columns="snapshot_id,device_id,sampled_at,data_source" if summary else "*")
        if not summary:
            for item in data["items"]:
                item["content"] = decode(item["content"])
        return reply(data)

    @app.get("/api/v1/config-diff")
    async def config_diff(before_id: int, after_id: int):
        try:
            result = diff_snapshots(database, before_id, after_id)
            return reply(result, data_source=result["data_source"])
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/events")
    async def events(device_id: str | None = None, state: str | None = None,
               from_time: str | None = Query(default=None, alias="from"),
               to_time: str | None = Query(default=None, alias="to"),
               limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
               evidence_limit: int | None = Query(None, ge=0, le=50)):
        if state not in (None, "active", "recovered"):
            raise HTTPException(422, "invalid event state")
        start, end = _window(from_time, to_time)
        data = _list(database, "events", {"device_id": device_id, "state": state}, limit, offset,
                     "event_id DESC", time_column="last_seen", start=start, end=end)
        if data["items"]:
            alarms = AlarmSnapshot(database)
            for item in data["items"]:
                _event_view(item, evidence_limit, alarms)
        return reply(data)

    @app.get("/api/v1/events/{event_id}")
    async def event_detail(event_id: int, evidence_limit: int = Query(3, ge=0, le=50)):
        item = database.row("SELECT * FROM events WHERE event_id=?", (event_id,))
        if item is None:
            raise HTTPException(404, "event not found")
        return reply(_event_view(item, evidence_limit, AlarmSnapshot(database)), data_source=item["data_source"])

    @app.get("/api/v1/events/{event_id}/evidence")
    async def event_evidence(event_id: int, limit: int = Query(20, ge=1, le=100),
                             offset: int = Query(0, ge=0)):
        event = database.row("SELECT * FROM events WHERE event_id=?", (event_id,))
        if event is None:
            raise HTTPException(404, "event not found")
        evidence = decode(event["evidence_sample_ids"], [])
        # Return newest references first without constructing an unbounded SQL IN clause.
        ids = list(reversed(evidence))[offset:offset + limit]
        samples = []
        if ids and event["type"] in {"ping_unreachable", "interface_oper_down"}:
            placeholders = ",".join("?" for _ in ids)
            if event["type"] == "ping_unreachable":
                samples = database.rows(
                    f"SELECT * FROM ping_samples WHERE sample_id IN ({placeholders}) "
                    "AND device_id=? AND data_source=?", tuple(ids) + (event["device_id"], event["data_source"]))
            else:
                samples = database.rows(
                    f"SELECT * FROM interface_status_samples WHERE sample_id IN ({placeholders}) "
                    "AND interface_id=? AND data_source=?", tuple(ids) + (event["interface_id"], event["data_source"]))
        by_id = {sample["sample_id"]: sample for sample in samples}
        items = [dict(by_id[sample_id], sample_available=True) if sample_id in by_id else
                 {"sample_id": sample_id, "sample_available": False,
                  "note": "原始样本缺失或不属于此告警；保留证据编号，不推断测量结果。"}
                 for sample_id in ids]
        first = None
        if evidence and event["type"] in ("ping_unreachable", "interface_oper_down"):
            is_ping = event["type"] == "ping_unreachable"
            table, column = (("ping_samples", "device_id") if is_ping
                             else ("interface_status_samples", "interface_id"))
            first = database.row(
                f"SELECT sampled_at FROM {table} WHERE sample_id=? AND {column}=? AND data_source=?",
                (evidence[0], event[column], event["data_source"]))
        return reply({"items": items, "total": len(evidence), "limit": limit, "offset": offset,
                      "first_evidence_at": first["sampled_at"] if first else None,
                      "event_id": event_id, "kind": event["type"], "order": "newest_first"},
                     data_source=event["data_source"])

    @app.get("/api/v1/diagnostics")
    async def diagnostics(device_id: str | None = None):
        if device_id and not database.row("SELECT device_id FROM devices WHERE device_id=?", (device_id,)):
            raise HTTPException(404, "device not found")
        return reply(diagnose(database, device_id))

    @app.post("/api/v1/events/{event_id}/acknowledge", dependencies=[Depends(write_guard("events_ack"))])
    async def acknowledge_fault_event(event_id: int):
        result = acknowledge_event(database, event_id)
        if result is None:
            raise HTTPException(404, "event not found")
        _event_view(result, None, AlarmSnapshot(database))
        return reply(result, data_source=result["data_source"])

    @app.get("/api/v1/ping-samples")
    async def ping_samples(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                           offset: int = Query(0, ge=0),
                           sample_id: int | None = Query(None, ge=1, le=9223372036854775807),
                           from_time: str | None = Query(default=None, alias="from"),
                           to_time: str | None = Query(default=None, alias="to")):
        start, end = _window(from_time, to_time)
        return reply(_list(database, "ping_samples", {"device_id": device_id, "sample_id": sample_id}, limit, offset,
                           "sample_id DESC", time_column="sampled_at", start=start, end=end))

    @app.get("/api/v1/counter-samples")
    async def counter_samples(interface_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                              offset: int = Query(0, ge=0),
                              sample_id: int | None = Query(None, ge=1, le=9223372036854775807),
                              from_time: str | None = Query(default=None, alias="from"),
                              to_time: str | None = Query(default=None, alias="to")):
        start, end = _window(from_time, to_time)
        return reply(_list(database, "counter_samples", {"interface_id": interface_id, "sample_id": sample_id}, limit, offset,
                           "sample_id DESC", time_column="sampled_at", start=start, end=end))

    @app.get("/api/v1/interface-status-samples")
    async def interface_status_samples(interface_id: str | None = None,
                                       limit: int = Query(100, ge=1, le=500),
                                       offset: int = Query(0, ge=0),
                                       sample_id: int | None = Query(None, ge=1, le=9223372036854775807),
                                       from_time: str | None = Query(default=None, alias="from"),
                                       to_time: str | None = Query(default=None, alias="to")):
        start, end = _window(from_time, to_time)
        return reply(_list(database, "interface_status_samples", {"interface_id": interface_id, "sample_id": sample_id},
                           limit, offset, "sample_id DESC", time_column="sampled_at",
                           start=start, end=end))

    @app.get("/api/v1/metrics")
    async def metrics(interface_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                      offset: int = Query(0, ge=0),
                      metric_id: int | None = Query(None, ge=1, le=9223372036854775807),
                      from_time: str | None = Query(default=None, alias="from"),
                      to_time: str | None = Query(default=None, alias="to"),
                      kind: str | None = None):
        if kind not in (None, "interface_rate"):
            raise HTTPException(422, "metric kind must be interface_rate")
        start, end = _window(from_time, to_time)
        with database.transaction(read_only=True) as db:
            data = _list(database, "metric_samples", {"interface_id": interface_id, "metric_id": metric_id},
                         limit, offset, "metric_id DESC", time_column="sampled_at", start=start, end=end)
            capacity.annotate_metrics(db, data["items"])
        for item in data["items"]:
            item["valid"] = bool(item["valid"])
            item["source_sample_ids"] = decode(item["source_sample_ids"], [])
        return reply(data)

    def interface_report(interface_id, from_time, to_time, direction, *, snapshot=None):
        start, end = _window(from_time, to_time)
        if direction not in ("in", "out", "both"):
            raise HTTPException(422, "direction must be in, out or both")
        if not database.row("SELECT interface_id FROM interfaces WHERE interface_id=?", (interface_id,)):
            raise HTTPException(404, "interface not found")
        try:
            report = traffic_report(database, interface_id, start, end, snapshot=snapshot)
        except ValueError as exc:
            raise HTTPException(503, "计数区间重叠或数据异常，请核对接口原始样本。") from exc
        report["direction"] = direction
        if direction == "in":
            report["out_bytes"] = report["out_avg_bps"] = None
        if direction == "out":
            report["in_bytes"] = report["in_avg_bps"] = None
        return report

    # Keep historical SQLite scans off the event loop serving live requests.
    @app.get("/api/v1/traffic")
    def traffic(interface_id: str, from_time: str = Query(alias="from"),
                to_time: str = Query(alias="to"), direction: str = "both"):
        report = interface_report(interface_id, from_time, to_time, direction)
        return reply(report, data_source=report["data_source"])

    @app.get("/api/v1/traffic/monthly-profile")
    def traffic_monthly_profile(interface_id: str, from_time: str = Query(alias="from"),
                                to_time: str = Query(alias="to"), direction: str = "both"):
        try:
            start, end = _window(from_time, to_time)
            profile = monthly_profile(database, interface_id, start, end, direction)
        except UnknownInterface as exc:
            raise HTTPException(404, "interface not found") from exc
        except OverlappingIntervals as exc:
            raise HTTPException(503, str(exc)) from exc
        except OverflowError as exc:
            raise HTTPException(422, "月份超出支持范围。") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return reply(profile, data_source=profile["data_source"])

    @app.get("/api/v1/traffic/export.csv")
    def traffic_csv(interface_id: str, from_time: str = Query(alias="from"),
                    to_time: str = Query(alias="to"), direction: str = "both"):
        report = interface_report(interface_id, from_time, to_time, direction)
        return Response(traffic_export.csv_bytes(report), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=traffic-report.csv"})

    @app.get("/api/v1/traffic/evidence.zip")
    def traffic_evidence(interface_id: str, from_time: str = Query(alias="from"),
                         to_time: str = Query(alias="to"), direction: str = "both"):
        start, end = _window(from_time, to_time)
        try:
            with database.transaction(read_only=True) as db:
                pages = traffic_export.sample_pages(db, interface_id, start, end)
                report = interface_report(interface_id, start, end, direction, snapshot=db)
            payload = traffic_export.bundle(report, pages, reply)
        except traffic_export.ExportLimit as exc:
            raise HTTPException(422, "核对包最多含 4096 个区间、解压后不超过 16 MiB，请缩短查询窗口。") from exc
        except ValueError as exc:
            raise HTTPException(422, "无法生成核对包，请核对数据来源和样本格式。") from exc
        return Response(payload, media_type="application/zip",
                        headers={"Content-Disposition": "attachment; filename=traffic-evidence.zip"})

    @app.get("/api/v1/traffic/pairs")
    def traffic_pairs(from_time: str = Query(alias="from"), to_time: str = Query(alias="to")):
        start, end = _window(from_time, to_time)
        return reply(pair_traffic_report(database, start, end))

    @app.get("/api/v1/traffic/pairs/export.csv")
    def traffic_pairs_csv(from_time: str = Query(alias="from"), to_time: str = Query(alias="to")):
        start, end = _window(from_time, to_time)
        report = pair_traffic_report(database, start, end)
        file = io.StringIO()
        writer = csv.writer(file)
        writer.writerow(["client_device_id", "server_device_id", "from", "to", "received_bytes",
                         "task_count", "data_source", "task_ids", "scope"])
        for item in report["items"]:
            writer.writerow([item["client_device_id"], item["server_device_id"], start, end, item["received_bytes"],
                             item["task_count"], item["data_source"], ";".join(item["task_ids"]), report["scope"]])
        return Response("\ufeff" + file.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=pair-traffic-report.csv"})

    @app.get("/api/v1/service-baselines")
    async def service_baselines(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                          offset: int = Query(0, ge=0)):
        data = _list(database, "service_baselines", {"device_id": device_id}, limit, offset, "device_id,port")
        for item in data["items"]:
            item["allowed"] = bool(item["allowed"])
        return reply(data)

    @app.get("/api/v1/tasks")
    async def list_tasks(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        data = _list(database, "tasks", {}, limit, offset, "created_at DESC")
        for item in data["items"]:
            for key in ("params", "result", "error"):
                item[key] = decode(item[key])
        return reply(data)

    @app.get("/api/v1/iperf/coverage")
    def iperf_coverage(source: str = Query("live", pattern="^(live|sample)$")):
        return reply(iperf_evidence.coverage(database, settings, source), data_source=source)

    @app.get("/api/v1/tasks/{task_id}/evidence")
    def task_evidence(task_id: str):
        data = iperf_evidence.evidence(database, task_id)
        if not data:
            raise HTTPException(404, "iperf3 task not found")
        return reply(data, data_source=data["task"]["data_source"])

    @app.get("/api/v1/iperf-drill")
    def iperf_drill():
        data = exercise.status()
        return reply(data, data_source="live" if data["jobs"] else "none")

    @app.post("/api/v1/tasks/iperf3")
    def start_iperf3(body: IperfRequest | ExerciseStep, actor: str = Depends(write_guard("iperf"))):
        try:
            if isinstance(body, ExerciseStep):
                return reply(exercise.act(body, actor), data_source="live")
            task = tasks.create(body.client_device_id, body.server_device_id,
                                body.duration_s, body.target_bps)
        except Reject as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except TaskUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        except TaskConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return reply(task, data_source="live", status_code=202)

    @app.get("/api/v1/tasks/{task_id}")
    async def get_task(task_id: str):
        task = tasks.get(task_id)
        if not task:
            raise HTTPException(404, "task not found")
        return reply(task, data_source=task["data_source"])

    @app.post("/api/v1/tasks/{task_id}/cancel", dependencies=[Depends(write_guard("iperf"))])
    async def cancel_task(task_id: str):
        task = tasks.cancel(task_id)
        if not task:
            raise HTTPException(404, "task not found")
        return reply(task, data_source=task["data_source"])

    @app.post("/api/v1/service-baselines", dependencies=[Depends(write_guard("baselines"))])
    async def put_baseline(body: BaselineRequest):
        if body.protocol not in SERVICE_PROTOCOLS:
            raise HTTPException(422, "only tcp service baselines are supported")
        if not database.row("SELECT device_id FROM devices WHERE device_id=?", (body.device_id,)):
            raise HTTPException(404, "device not found")
        with database.connect() as db:
            db.execute(
                """INSERT INTO service_baselines(device_id,port,protocol,allowed,note,data_source)
                   VALUES (?,?,?,?,?,'configured')
                   ON CONFLICT(device_id,port) DO UPDATE SET protocol=excluded.protocol,
                   allowed=excluded.allowed,note=excluded.note,data_source=excluded.data_source""",
                (body.device_id, body.port, body.protocol, int(body.allowed), body.note),
            )
        return reply(body.model_dump(), data_source="configured")

    @app.delete("/api/v1/service-baselines/{device_id}/{port}", dependencies=[Depends(write_guard("baselines"))])
    async def delete_baseline(device_id: str, port: int):
        if not 1 <= port <= 65535:
            raise HTTPException(422, "port must be between 1 and 65535")
        with database.connect() as db:
            found = db.execute(
                "SELECT * FROM service_baselines WHERE device_id=? AND port=?", (device_id, port)
            ).fetchone()
            if found is None:
                raise HTTPException(404, "service baseline not found")
            db.execute("DELETE FROM service_baselines WHERE device_id=? AND port=?", (device_id, port))
        return reply({"device_id": device_id, "port": port, "protocol": found["protocol"],
                      "deleted": True,
                      "note": "只删除期望配置；历史检查、服务变化记录和风险记录保留，"
                              "未确认的风险不会因删除基线而自动解除"},
                     data_source="configured")

    @app.get("/api/v1/service-checks")
    async def service_checks(device_id: str | None = None, limit: int = Query(100, ge=1, le=500),
                       offset: int = Query(0, ge=0)):
        return reply(_list(database, "service_checks", {"device_id": device_id}, limit, offset, "check_id DESC"))

    CHANGE_TYPES = ("first_observed", "opened", "closed", "unavailable")

    @app.get("/api/v1/security/service-changes")
    async def service_changes(device_id: str | None = None,
                              port: int | None = Query(default=None, ge=1, le=65535),
                              change_type: str | None = None,
                              from_time: str | None = Query(default=None, alias="from"),
                              to_time: str | None = Query(default=None, alias="to"),
                              limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        if change_type not in (None, *CHANGE_TYPES):
            raise HTTPException(422, "invalid service change type")
        start, end = _window(from_time, to_time)
        data = _list(database, "service_changes",
                     {"device_id": device_id, "port": port, "change_type": change_type},
                     limit, offset, "change_id DESC",
                     time_column="observed_at", start=start, end=end)
        data["note"] = ("记录已登记基线端口的首次观测及后续状态变化。"
                        "不表示发现了未登记的新服务，也不证明端口对应的实际应用。")
        return reply(data)

    @app.get("/api/v1/security/policy")
    async def security_policy():
        from app.modules.security import scan_policy_snapshot

        sensors = scan_status(database, time.time())["items"]
        return reply({
            "risk_level": "warning",
            "risk_level_note": "本项目只输出 warning 级别线索，不写“高危/中危”，以免把启发式线索说成已确认漏洞。",
            "scan": scan_policy_snapshot(sensors),
            "service_probe": {
                "protocols": list(SERVICE_PROTOCOLS), "timeout_s": 1.0,
                "requires_baseline": True, "writes_history": ["service_checks", "service_changes"],
            },
            "utilization": {"threshold_pct": 80.0, "consecutive_samples": 3,
                            "basis": "接口利用率，不归属攻击来源"},
            "actors": list(ACTORS),
            "actor_note": "actor 只是技术写入方：token=管理令牌接口，local-gateway=本机回环网关，"
                          "system=采集器或被动传感器；它不是经过验证的操作人身份。",
        }, data_source="configured")

    @app.get("/api/v1/security/scan-status")
    async def scan_sensor_status():
        return reply(scan_status(database, time.time()))

    @app.get("/api/v1/security/scan-windows")
    async def scan_windows(sensor_id: str | None = None, source_scope: str | None = None,
                           matched: bool | None = None, limit: int = Query(30, ge=1, le=500),
                           offset: int = Query(0, ge=0)):
        if source_scope not in (None, "internal", "external", "unknown"):
            raise HTTPException(422, "invalid source scope")
        result = _list(database, "scan_windows", {"sensor_id": sensor_id, "source_scope": source_scope,
                       "matched": int(matched) if matched is not None else None}, limit, offset,
                       "last_seen DESC,window_id DESC")
        for item in result["items"]:
            item["ports"] = decode(item["ports"], [])
        result["note"] = "最近 24 小时、最多 5000 个聚合窗口；SYN 数含重传，端口列表最多显示 32 个。历史风险证据独立保留。"
        return reply(result)

    @app.get("/api/v1/risks")
    async def risks(device_id: str | None = None, state: str | None = None,
              from_time: str | None = Query(default=None, alias="from"),
              to_time: str | None = Query(default=None, alias="to"),
              limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        if state not in (None, "open", "acknowledged", "resolved"):
            raise HTTPException(422, "invalid risk state")
        start, end = _window(from_time, to_time)
        data = _list(database, "risks", {"device_id": device_id, "state": state}, limit, offset,
                     "risk_id DESC", time_column="last_seen", start=start, end=end)
        for item in data["items"]:
            item["evidence"] = decode(item["evidence"], {})
        return reply(data)

    @app.get("/api/v1/risks/{risk_id}")
    async def risk_detail(risk_id: int):
        item = database.row("SELECT * FROM risks WHERE risk_id=?", (risk_id,))
        if item is None:
            raise HTTPException(404, "risk not found")
        item["evidence"] = decode(item["evidence"], {})
        item["events"] = risk_event_rows(database, risk_id)
        item["event_note"] = ("events 中的 actor 只是技术写入方（token/local-gateway/system），"
                              "不是经过验证的操作人身份；事件按写入顺序排列。")
        return reply(item, data_source=item["data_source"])

    async def risk_actor(x_nms_actor: str | None = Header(default=None)) -> str:
        # A transport hint only. The management token is still required and
        # a caller cannot nominate a system action or an arbitrary identity.
        return "local-gateway" if x_nms_actor == "local-gateway" else "token"

    @app.post("/api/v1/risks/{risk_id}/acknowledge", dependencies=[Depends(write_guard("risks_ack"))])
    async def acknowledge_risk(risk_id: int, actor: str = Depends(risk_actor)):
        with database.connect() as db:
            # A concurrent sensor may have already resolved the risk.
            changed = db.execute(
                "UPDATE risks SET state='acknowledged' WHERE risk_id=? AND state='open'", (risk_id,)
            ).rowcount
            if changed:
                record_risk_event(db, risk_id, "acknowledged", "open", "acknowledged", actor,
                                  note="已确认知悉，风险仍需复核")
            elif not db.execute("SELECT 1 FROM risks WHERE risk_id=?", (risk_id,)).fetchone():
                raise HTTPException(404, "risk not found")
        result = database.row("SELECT * FROM risks WHERE risk_id=?", (risk_id,))
        result["evidence"] = decode(result["evidence"], {})
        return reply(result, data_source=result["data_source"])

    @app.post("/api/v1/security/probe", dependencies=[Depends(write_guard("probe"))])
    async def security_probe(body: ProbeRequest, actor: str = Depends(risk_actor)):
        from app.modules.security import BaselineChanged

        if not settings.enable_live or not settings.enable_service_probe:
            raise HTTPException(503, "service probe is disabled")
        if body.protocol not in SERVICE_PROTOCOLS:
            raise HTTPException(422, "only tcp service probes are supported")
        device = database.row("SELECT * FROM devices WHERE device_id=?", (body.device_id,))
        if not device or device["role"] not in ("router-candidate", "test-host"):
            raise HTTPException(404, "managed target not found")
        baseline = database.row(
            "SELECT * FROM service_baselines WHERE device_id=? AND port=? AND protocol=?",
            (body.device_id, body.port, body.protocol),
        )
        if baseline is None:
            raise HTTPException(422, "configure a service baseline before probing")
        state, error = await asyncio.to_thread(check_tcp, device["address"], body.port)
        try:
            result = record_service_check(database, body.device_id, body.port, state, error,
                                          protocol=body.protocol, actor=actor, expected_baseline=baseline)
        except BaselineChanged as exc:
            raise HTTPException(409, "检查期间服务基线已删除或变更，请刷新后重新核对。") from exc
        return reply(result, data_source="live")

    @app.get("/api/v1/collector-runs")
    async def collector_runs(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                             run_id: int | None = Query(None, ge=1, le=9223372036854775807)):
        data = _list(database, "collector_runs", {"run_id": run_id}, limit, offset, "run_id DESC")
        for item in data["items"]:
            item["details"] = decode(item["details"], [])
            item["data_source"] = "live"
        return reply(data, data_source="live")

    @app.post("/api/v1/collect", dependencies=[Depends(write_guard("collect"))])
    async def collect(body: CollectRequest):
        try:
            result = await asyncio.to_thread(service.run_once, body.device_id)
        except RuntimeError as exc:
            raise HTTPException(503 if "disabled" in str(exc) else 409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return reply(result, data_source="live")

    return app


app = create_app()
