#!/usr/bin/env python3
"""nmsctl -- read-only command line client for the NMS web API.

设计约束（与 project/docs/Agent只读CLI计划.md 保持一致）：

- 只使用标准库，不依赖第三方包；可在 Windows 与 Linux 上直接运行。
- 只发送 GET 请求；不读取、不打印、不保存管理令牌，也不提供任何写命令。
- 默认输出机器可读的 JSON 信封；`--table` 供人工查看，`--format csv`
  只对列表命令生效，`--out` 按所选格式保存结果。
- 退出码：0 成功；1 内部/解析/5xx；2 用法与 400/422；3 401/403；
  4 404；5 409；6 429；7 503/拒绝/超时/DNS 等网络类错误。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

VERSION = "1.0.0"
DEFAULT_URL = "http://127.0.0.1:8011"
DEFAULT_TIMEOUT = 10
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_TIMEOUT = 120
MIN_TIMEOUT = 1

SKILL_FILE = Path(__file__).resolve().parents[1] / "skills" / "nms" / "SKILL.md"

REQUEST_HEADERS = {
    "Accept": "application/json",
    "Accept-Encoding": "identity",
    "User-Agent": f"nmsctl/{VERSION}",
}

EXIT_CODES = {
    "ok": 0,
    "internal": 1,
    "invalid_argument": 2,
    "unauthorized": 3,
    "not_found": 4,
    "conflict": 5,
    "rate_limited": 6,
    "unavailable": 7,
    "network": 7,
    "usage": 2,
}

KIND_EXIT = {
    "usage": 2,
    "invalid_argument": 2,
    "unauthorized": 3,
    "not_found": 4,
    "conflict": 5,
    "rate_limited": 6,
    "unavailable": 7,
    "network": 7,
    "internal": 1,
}

_DURATION_RE = re.compile(r"^(\d+)([smhd])$")


# ---------------------------------------------------------------------------
# 错误与基础数据结构
# ---------------------------------------------------------------------------


class UsageError(Exception):
    """命令行用法错误。"""


@dataclass
class Failure:
    kind: str
    status: int | None
    message: str
    retryable: bool = False
    retry_after: int | None = None

    @property
    def exit_code(self) -> int:
        return KIND_EXIT.get(self.kind, 1)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "message": self.message,
            "retryable": self.retryable,
            "retry_after": self.retry_after,
        }


class NmsFailure(Exception):
    def __init__(self, failure: Failure):
        super().__init__(failure.message)
        self.failure = failure


class TransportError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: str


@dataclass
class Options:
    output_format: str = "json"
    out_path: str | None = None
    limit: int = DEFAULT_LIMIT
    limit_given: bool = False
    offset: int = 0
    timeout: int | None = None
    verbose: bool = False
    bom: bool = False
    help: bool = False


@dataclass(frozen=True)
class Flag:
    flag: str
    key: str
    kind: str = "str"  # str / int / choice / true / false / time
    choices: tuple[str, ...] = ()
    required: bool = False
    default: Any = None
    help: str = ""


@dataclass(frozen=True)
class Command:
    name: str
    gui: str
    summary: str
    path: str = ""
    flags: tuple[Flag, ...] = ()
    positionals: tuple[tuple[str, str], ...] = ()
    paginated: bool = False
    time_window: bool = False
    time_required: bool = False
    list_data: bool = False
    raw_csv: bool = False
    local: str = ""
    limit_default: int = DEFAULT_LIMIT
    limit_max: int = MAX_LIMIT


# 常用参数；只在需要的命令里出现。
DEVICE = Flag("--device", "device_id", help="设备 ID")
INTERFACE = Flag("--interface", "interface_id", help="接口 ID（<device_id>:<ifIndex>）")


def _c(name: str, gui: str, summary: str, **kwargs: Any) -> Command:
    return Command(name, gui, summary, **kwargs)


# Standalone copies keep the same stdlib-only wire contract.
try:
    from app.core.read_queries import ANALYSIS, MONITORING, window_query
except ModuleNotFoundError:
    ANALYSIS, MONITORING = "/analysis", "/monitoring"

    def window_query(start, end):
        return {"from": _format_z(start), "to": _format_z(end)}


COMMANDS: tuple[Command, ...] = (
    _c("analysis", "性能 → 历史分析", "查历史分段、环比、偏离及事件（默认最近 24 小时）",
       path="/api/v1"+ANALYSIS, time_window=True,
       flags=(Flag("--source", "source", "choice", choices=("live", "sample"), help="数据来源"),)),
    _c("monitoring", "运行 → 系统健康", "查采集覆盖与运行质量", path="/api/v1"+MONITORING),
    # ---- 基础 -------------------------------------------------------------
    _c(
        "health",
        "页头“检查运行状态”",
        "检查进程、数据库、版本与功能开关",
        path="/api/v1/health",
        time_window=False,
    ),
    _c(
        "overview",
        "概览 → 网络概览 / 运行状态",
        "总量、活跃故障与未解除风险、最近采集轮次",
        path="/api/v1/overview",
    ),
    _c(
        "openapi",
        "运行与采集底部“API 结构见 /openapi.json”",
        "获取服务端 OpenAPI 文档",
        path="/openapi.json",
    ),
    _c("schema", "—", "打印本地命令表与退出码（只读，不联网）", local="schema"),
    _c("skill", "—", "打印 agent 技能文档 project/skills/nms/SKILL.md（只读，不联网）", local="skill"),
    # ---- 配置 -------------------------------------------------------------
    _c(
        "devices",
        "配置管理 → 设备",
        "查询设备候选清单与身份状态",
        path="/api/v1/devices",
        flags=(DEVICE,),
        paginated=True,
        list_data=True,
    ),
    _c(
        "interfaces",
        "配置管理 → 接口",
        "查询接口状态与最近采样时间",
        path="/api/v1/interfaces",
        flags=(DEVICE,),
        paginated=True,
        list_data=True,
    ),
    _c(
        "routes",
        "配置管理 → 路由",
        "查询最后一次成功完整遍历所得路由",
        path="/api/v1/routes",
        flags=(DEVICE,),
        paginated=True,
        list_data=True,
    ),
    _c(
        "addresses",
        "配置管理 → 地址（接口 IP 与掩码）",
        "查询接口 IP/掩码采样历史；--latest 只取每设备最近一次发现",
        path="/api/v1/interface-addresses",
        flags=(
            DEVICE,
            Flag("--latest", "latest", "true", help="只取每设备最近一次发现"),
            Flag("--discovery", "discovery_id", "int", help="按地址发现轮次 ID 过滤"),
        ),
        paginated=True,
        list_data=True,
    ),
    _c(
        "discoveries",
        "配置管理 → 地址发现",
        "查询地址表发现状态、sysName/sysObjectID 与不完整原因",
        path="/api/v1/network-discoveries",
        flags=(
            DEVICE,
            Flag("--latest", "latest", "true", help="每设备只取最近一次尝试（含失败）"),
        ),
        paginated=True,
        list_data=True,
    ),
    _c(
        "topology",
        "配置管理 → 拓扑与快照",
        "查询文档关系与最新地址采样形成的逻辑拓扑",
        path="/api/v1/topology",
    ),
    _c(
        "snapshots",
        "配置管理 → 拓扑与快照 → 快照记录",
        "按设备与时间窗查询配置快照",
        path="/api/v1/config-snapshots",
        flags=(DEVICE,),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "config-diff",
        "配置管理 → 拓扑与快照 → 配置快照比较",
        "比较同设备两份快照（before_id / after_id）",
        path="/api/v1/config-diff",
        flags=(
            Flag("--before", "before_id", "int", required=True, help="较早快照 ID"),
            Flag("--after", "after_id", "int", required=True, help="较新快照 ID"),
        ),
    ),
    # ---- 故障 -------------------------------------------------------------
    _c(
        "events",
        "故障管理 → 告警、确认与恢复",
        "查询故障事件、证据摘要与确认状态",
        path="/api/v1/events",
        flags=(
            Flag("--state", "state", "choice", choices=("active", "recovered"), help="active 或 recovered"),
            DEVICE,
            Flag("--evidence-limit", "evidence_limit", "int", help="每条事件返回的证据编号条数（0–50）"),
        ),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "event",
        "故障管理 → “查看详情”",
        "单条故障详情与证据预览",
        path="/api/v1/events/{event_id}",
        flags=(Flag("--evidence-limit", "evidence_limit", "int", default=3, help="证据编号条数（0–50，默认 3）"),),
        positionals=(("event_id", "int"),),
    ),
    _c(
        "evidence",
        "故障管理 → “查看详情” → 证据分页",
        "该故障关联的原始样本，最近编号在前",
        path="/api/v1/events/{event_id}/evidence",
        positionals=(("event_id", "int"),),
        paginated=True,
        limit_max=100,
        list_data=True,
    ),
    _c(
        "diagnostics",
        "故障管理 → 诊断依据与排查建议",
        "基于已有样本分类诊断；没有样本不代表设备正常",
        path="/api/v1/diagnostics",
        flags=(DEVICE,),
    ),
    _c(
        "ping-samples",
        "性能管理 → 端到端时延与丢包趋势 → 端到端样本明细",
        "查询 RTT、收发包、丢包与查询状态",
        path="/api/v1/ping-samples",
        flags=(DEVICE,),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "interface-status-samples",
        "故障管理 → 最近的连通性样本（接口状态部分）",
        "查询接口状态历史",
        path="/api/v1/interface-status-samples",
        flags=(INTERFACE,),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    # ---- 性能与计费 --------------------------------------------------------
    _c(
        "metrics",
        "性能管理 → 接口方向速率趋势 → 接口速率样本明细",
        "查询接口速率/利用率及有效性",
        path="/api/v1/metrics",
        flags=(
            INTERFACE,
            Flag(
                "--kind",
                "kind",
                "choice",
                choices=("interface_rate",),
                default="interface_rate",
                help="指标类型（当前只有 interface_rate）",
            ),
        ),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "counter-samples",
        "性能管理（速率/流量的原始计数）",
        "查询原始 64 位入/出字节计数与复位元数据",
        path="/api/v1/counter-samples",
        flags=(INTERFACE,),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "traffic",
        "计费管理 → 统计流量",
        "指定接口、方向与时间窗的流量报表",
        path="/api/v1/traffic",
        flags=(
            Flag("--interface", "interface_id", "str", required=True, help="接口 ID"),
            Flag(
                "--direction",
                "direction",
                "choice",
                choices=("in", "out", "both"),
                default="both",
                help="方向，默认 both",
            ),
        ),
        time_window=True,
        time_required=True,
    ),
    _c(
        "export traffic",
        "计费管理 → “下载相同窗口的 CSV”",
        "导出流量报表 CSV（与统计流量相同窗口和方向）",
        path="/api/v1/traffic/export.csv",
        flags=(
            Flag("--interface", "interface_id", "str", required=True, help="接口 ID"),
            Flag(
                "--direction",
                "direction",
                "choice",
                choices=("in", "out", "both"),
                default="both",
                help="方向，默认 both",
            ),
        ),
        time_window=True,
        time_required=True,
        raw_csv=True,
    ),
    _c(
        "traffic-matrix",
        "计费管理 → 流量矩阵与模拟账单用量",
        "按口径查询发送方向、已授权流记录、测速传输或接口用量。费用只在网页模拟",
        path="/api/v1/traffic/matrix",
        flags=(
            Flag("--kind", "kind", "choice", choices=("links", "flows", "replay", "tests", "interfaces"),
                 default="links", help="统计口径，默认相邻链路。协议回放使用 --kind replay --source sample"),
            Flag("--source", "source", "choice", choices=("live", "sample"),
                 default="live", help="数据来源，默认实网"),
        ),
        time_window=True,
        time_required=True,
    ),
    _c(
        "traffic-pairs",
        "计费管理 → 受控测试的网元对传输量",
        "汇总窗口内成功 iperf3 任务的接收字节",
        path="/api/v1/traffic/pairs",
        time_window=True,
        time_required=True,
    ),
    _c(
        "export traffic-pairs",
        "计费管理 → “下载网元对测试传输 CSV”",
        "导出网元对测试传输统计 CSV",
        path="/api/v1/traffic/pairs/export.csv",
        time_window=True,
        time_required=True,
        raw_csv=True,
    ),
    _c(
        "tasks",
        "性能管理 → 受控 iperf3 测试（只读列表）",
        "查询最近任务及其状态",
        path="/api/v1/tasks",
        paginated=True,
        list_data=True,
    ),
    _c(
        "task",
        "性能管理 → 受控 iperf3 测试",
        "查询单个任务",
        path="/api/v1/tasks/{task_id}",
        positionals=(("task_id", "str"),),
    ),
    # ---- 安全 -------------------------------------------------------------
    _c(
        "risks",
        "安全管理 → 风险记录",
        "查询安全风险及状态；确认不等于修复",
        path="/api/v1/risks",
        flags=(
            Flag(
                "--state",
                "state",
                "choice",
                choices=("open", "acknowledged", "resolved"),
                help="open / acknowledged / resolved",
            ),
            DEVICE,
        ),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "risk",
        "安全管理 → 风险记录 / 风险详情",
        "单条风险详情，并尽量附上关联的原始故障样本",
        path="/api/v1/risks/{risk_id}",
        positionals=(("risk_id", "int"),),
    ),
    _c(
        "service-changes",
        "安全管理 → 服务变化记录",
        "已登记基线端口在连续两次检查间的状态变化",
        path="/api/v1/security/service-changes",
        flags=(
            DEVICE,
            Flag("--port", "port", "int", help="TCP 端口"),
            Flag(
                "--change-type",
                "change_type",
                "choice",
                choices=("first_observed", "opened", "closed", "unavailable"),
                help="变化类型",
            ),
        ),
        paginated=True,
        time_window=True,
        list_data=True,
    ),
    _c(
        "policy",
        "安全管理 → 规则与判定口径",
        "只读返回规则阈值、探测协议与口径说明",
        path="/api/v1/security/policy",
    ),
    _c(
        "scan-status",
        "安全管理 → 持续扫描监测（被动监听）",
        "监听范围、心跳、状态和采集缺口",
        path="/api/v1/security/scan-status",
    ),
    _c(
        "scan-windows",
        "安全管理 → 最近命中的扫描窗口",
        "聚合的扫描窗口、来源/目标证据与命中状态",
        path="/api/v1/security/scan-windows",
        flags=(
            Flag("--sensor", "sensor_id", help="监听点 ID"),
            Flag(
                "--source-scope",
                "source_scope",
                "choice",
                choices=("internal", "external", "unknown"),
                help="来源范围",
            ),
            Flag("--matched", "matched", "true", help="只看命中窗口"),
            Flag("--unmatched", "matched", "false", help="只看未命中窗口"),
        ),
        paginated=True,
        list_data=True,
    ),
    _c(
        "baselines",
        "安全管理 → 服务基线",
        "查询已配置的端口基线",
        path="/api/v1/service-baselines",
        flags=(DEVICE,),
        paginated=True,
        list_data=True,
    ),
    _c(
        "service-checks",
        "安全管理 → 最近端口检查",
        "查询 TCP 端口检查结果与状态变化",
        path="/api/v1/service-checks",
        flags=(DEVICE,),
        paginated=True,
        list_data=True,
    ),
    # ---- 运行 -------------------------------------------------------------
    _c(
        "collector-runs",
        "运行与采集 → 最近采集",
        "查询采集轮次及逐设备结果",
        path="/api/v1/collector-runs",
        paginated=True,
        list_data=True,
    ),
    # ---- 复合只读视图 ------------------------------------------------------
    _c(
        "brief",
        "概览 → 网络概览 / 运行状态；故障管理 → 告警、确认与恢复；安全管理 → 风险记录；安全管理 → 持续扫描监测（被动监听）；运行与采集 → 最近采集",
        "一次性能看懂的巡检快照；单段失败不掩盖其他段",
        time_window=True,
        limit_default=5,
    ),
)

COMMANDS_BY_NAME: dict[str, Command] = {command.name: command for command in COMMANDS}


# ---------------------------------------------------------------------------
# 命令行解析
# ---------------------------------------------------------------------------

VALUE_GLOBALS = ("--format", "--out", "--limit", "--offset", "--timeout")
BOOL_GLOBALS = ("--json", "--table", "--verbose", "--bom")


def _is_help(token: str) -> bool:
    return token in ("--help", "-h")


def _find_command(argv: Sequence[str]) -> tuple[str | None, int, int, bool]:
    """返回 (命令名, 命令起始下标, 命令结束下标, 是否提前出现 --help)。"""
    index = 0
    early_help = False
    while index < len(argv):
        token = argv[index]
        if _is_help(token):
            early_help = True
            index += 1
            continue
        if token in BOOL_GLOBALS:
            index += 1
            continue
        if token in VALUE_GLOBALS:
            if index + 1 >= len(argv):
                raise UsageError(f"{token} 缺少参数")
            index += 2
            continue
        if any(token.startswith(name + "=") for name in VALUE_GLOBALS):
            index += 1
            continue
        if token.startswith("-"):
            raise UsageError(f"未知选项 {token.split('=', 1)[0]}")
        if token == "export":
            if index + 1 >= len(argv):
                raise UsageError("export 需要 traffic 或 traffic-pairs 子命令")
            subcommand = argv[index + 1]
            if subcommand.startswith("-"):
                raise UsageError("export 需要 traffic 或 traffic-pairs 子命令")
            name = f"export {subcommand}"
            return name, index, index + 2, early_help
        return token, index, index + 1, early_help
    return None, 0, 0, early_help


def _take_value(tokens: Sequence[str], index: int, name: str) -> tuple[str, int]:
    if index + 1 >= len(tokens):
        raise UsageError(f"{name} 缺少参数")
    value = tokens[index + 1]
    if value.startswith("--"):
        raise UsageError(f"{name} 缺少参数")
    return value, index + 2


def _parse_int(text: str, name: str, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise UsageError(f"{name} 需要整数，收到 {text!r}") from exc
    if minimum is not None and value < minimum:
        raise UsageError(f"{name} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise UsageError(f"{name} 不能大于 {maximum}")
    return value


def _parse_iso_utc(text: str, name: str) -> datetime:
    raw = text.strip()
    if not raw:
        raise UsageError(f"{name} 不能为空")
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise UsageError(f"{name} 需要 ISO 8601 时间，收到 {text!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise UsageError(f"{name} 必须带时区，例如 2026-11-01T00:00:00+08:00")
    return parsed.astimezone(timezone.utc)


def _parse_duration(text: str) -> timedelta:
    match = _DURATION_RE.match(text.strip())
    if not match:
        raise UsageError("--since 需要形如 30m、24h、7d 的时长")
    amount = int(match.group(1), 10)
    unit = match.group(2)
    if amount <= 0:
        raise UsageError("--since 时长必须大于 0")
    seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return timedelta(seconds=seconds)


def _command_flag(command: Command, name: str) -> Flag | None:
    for flag in command.flags:
        if flag.flag == name:
            return flag
    return None


def _parse_tokens(
    tokens: Sequence[str], command: Command
) -> tuple[Options, dict[str, Any], list[str]]:
    options = Options()
    values: dict[str, Any] = {}
    positionals: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _is_help(token):
            options.help = True
            index += 1
            continue
        if not token.startswith("--"):
            positionals.append(token)
            index += 1
            continue
        name, has_inline, inline = token.partition("=")
        if name == "--token" or name.startswith("--token"):
            raise UsageError("nmsctl 不读取管理令牌，--token 不受支持；写操作请在网页中完成")
        if name in BOOL_GLOBALS:
            if has_inline:
                raise UsageError(f"{name} 不接受值")
            if name == "--json":
                options.output_format = "json"
            elif name == "--table":
                options.output_format = "table"
            elif name == "--verbose":
                options.verbose = True
            elif name == "--bom":
                options.bom = True
            index += 1
            continue
        if name in VALUE_GLOBALS:
            if has_inline:
                text = inline
                index += 1
            else:
                text, index = _take_value(tokens, index, name)
            if name == "--format":
                if text not in ("json", "table", "csv"):
                    raise UsageError("--format 只能是 json、table 或 csv")
                options.output_format = text
            elif name == "--out":
                if not text:
                    raise UsageError("--out 路径不能为空")
                options.out_path = text
            elif name == "--limit":
                options.limit = _parse_int(text, "--limit", 1, command.limit_max)
                options.limit_given = True
            elif name == "--offset":
                options.offset = _parse_int(text, "--offset", 0)
            elif name == "--timeout":
                options.timeout = _parse_int(text, "--timeout", MIN_TIMEOUT, MAX_TIMEOUT)
            continue
        if command.time_window and name in ("--from", "--to", "--since"):
            if has_inline:
                text = inline
                index += 1
            else:
                text, index = _take_value(tokens, index, name)
            if name == "--from":
                values["from"] = _parse_iso_utc(text, "--from")
            elif name == "--to":
                values["to"] = _parse_iso_utc(text, "--to")
            else:
                values["__since"] = _parse_duration(text)
            continue
        flag = _command_flag(command, name)
        if flag is None:
            supported = ", ".join(flag.flag for flag in command.flags) or "（无）"
            hint = "；该命令支持 --from/--to/--since" if command.time_window else ""
            raise UsageError(f"未知选项 {name}（命令 {command.name} 支持：{supported}{hint}）")
        if flag.kind in ("true", "false"):
            if has_inline:
                raise UsageError(f"{flag.flag} 不接受值")
            values[flag.key] = flag.kind == "true"
            index += 1
            continue
        if has_inline:
            text = inline
            index += 1
        else:
            text, index = _take_value(tokens, index, flag.flag)
        if flag.key == "evidence_limit":
            values[flag.key] = _parse_int(text, flag.flag, 0, 50)
        elif flag.kind == "int":
            values[flag.key] = _parse_int(text, flag.flag)
        elif flag.kind == "choice":
            if text not in flag.choices:
                raise UsageError(
                    f"{flag.flag} 只能是 {'、'.join(flag.choices)}，收到 {text!r}"
                )
            values[flag.key] = text
        elif flag.kind == "time":
            values[flag.key] = _parse_iso_utc(text, flag.flag)
        else:
            if not text:
                raise UsageError(f"{flag.flag} 不能为空")
            values[flag.key] = text
    for flag in command.flags:
        if flag.default is not None and flag.key not in values:
            values[flag.key] = flag.default
    return options, values, positionals


def _validate(
    command: Command, options: Options, values: dict[str, Any], positionals: list[str]
) -> list[Any]:
    if len(positionals) != len(command.positionals):
        if not command.positionals:
            raise UsageError(f"命令 {command.name} 不接受位置参数")
        labels = "、".join(label for label, _kind in command.positionals)
        raise UsageError(f"命令 {command.name} 需要位置参数：{labels}")
    converted: list[Any] = []
    for text, (label, kind) in zip(positionals, command.positionals):
        if kind == "int":
            if not re.fullmatch(r"\d+", text):
                raise UsageError(f"{label} 需要非负整数，收到 {text!r}")
            converted.append(int(text, 10))
        else:
            if not text:
                raise UsageError(f"{label} 不能为空")
            converted.append(text)
    if options.output_format == "csv" and not (command.list_data or command.raw_csv):
        raise UsageError(f"命令 {command.name} 不是列表命令，不能使用 --format csv")
    for flag in command.flags:
        if flag.required and flag.key not in values:
            raise UsageError(f"命令 {command.name} 需要 {flag.flag}")
    if command.time_required and not any(key in values for key in ("from", "to", "__since")):
        raise UsageError(f"命令 {command.name} 需要 --from/--to 或 --since")
    return converted


# ---------------------------------------------------------------------------
# 时间窗口与查询参数
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_window(
    command: Command, values: dict[str, Any], now: Callable[[], datetime]
) -> tuple[datetime, datetime] | None:
    since = values.get("__since")
    has_from = "from" in values
    has_to = "to" in values
    if since is not None:
        if has_from or has_to:
            raise UsageError("--since 不能与 --from/--to 同时使用")
        end = now()
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        end = end.astimezone(timezone.utc).replace(microsecond=0)
        return end - since, end
    if has_from != has_to:
        raise UsageError("--from 与 --to 必须成对提供")
    if has_from and has_to:
        start = values["from"]
        end = values["to"]
        if start >= end:
            raise UsageError("--from 必须早于 --to")
        return start, end
    if command.name in ("brief", "analysis"):
        # brief 的默认窗口：最近 24 小时。
        end = now()
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        end = end.astimezone(timezone.utc).replace(microsecond=0)
        return end - timedelta(hours=24), end
    return None


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _build_query(
    command: Command,
    options: Options,
    values: dict[str, Any],
    window: tuple[datetime, datetime] | None,
) -> dict[str, Any]:
    query: dict[str, Any] = {}
    for flag in command.flags:
        if flag.key in values:
            query[flag.key] = _query_value(values[flag.key])
    if command.time_window and window is not None:
        query.update(window_query(*window))
    if command.paginated:
        query["limit"] = options.limit
        query["offset"] = options.offset
    return query


def _format_path(command: Command, positionals: Sequence[Any]) -> str:
    if not positionals:
        return command.path
    path = command.path
    for (label, _kind), value in zip(command.positionals, positionals):
        path = path.replace("{" + label + "}", urllib.parse.quote(str(value), safe=""))
    return path


# ---------------------------------------------------------------------------
# HTTP 传输层
# ---------------------------------------------------------------------------


class Transport:
    """测试注入点：request(method, url, headers, timeout) -> HttpResponse。"""

    def request(
        self, method: str, url: str, headers: dict[str, str], timeout: float
    ) -> HttpResponse:
        raise NotImplementedError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.URLError(f"服务返回重定向（HTTP {code}），nmsctl 不跟随")


class UrllibTransport(Transport):
    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    def request(
        self, method: str, url: str, headers: dict[str, str], timeout: float
    ) -> HttpResponse:
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                return HttpResponse(
                    int(response.status), _header_map(response.headers), body
                )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return HttpResponse(int(exc.code), _header_map(exc.headers), body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TransportError(f"请求失败：{reason}") from exc


def _header_map(headers: Any) -> dict[str, str]:
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {str(key).lower(): str(value) for key, value in items}


@dataclass
class Runtime:
    transport: Transport
    out: Any
    err: Any
    now: Callable[[], datetime]
    verbose: bool = False
    timeout: int = DEFAULT_TIMEOUT
    base_url: str = DEFAULT_URL

    def build_url(self, path: str, query: dict[str, Any]) -> str:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def get(self, url: str) -> HttpResponse:
        method = "GET"
        # 结构性只读保证：命令表只映射 GET；这里再断言一次。
        assert method == "GET"
        started = time.monotonic()
        try:
            response = self.transport.request(method, url, dict(REQUEST_HEADERS), self.timeout)
        except TransportError:
            raise
        if self.verbose:
            elapsed = (time.monotonic() - started) * 1000
            self.err.write(f"GET {url} -> {response.status} ({elapsed:.0f} ms)\n")
        return response


# ---------------------------------------------------------------------------
# 响应分类与信封
# ---------------------------------------------------------------------------


def _json_body(response: HttpResponse) -> Any:
    text = response.body.lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _fields_text(fields: Any) -> str:
    if not isinstance(fields, list):
        return ""
    names: list[str] = []
    for item in fields:
        if isinstance(item, dict):
            names.append(str(item.get("loc") or item))
        else:
            names.append(str(item))
    return "（字段：" + "、".join(names) + "）" if names else ""


def _message_from_body(body: Any, status: int) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "").strip()
            details = error.get("details")
            fields = details.get("fields") if isinstance(details, dict) else None
            if message:
                return message + _fields_text(fields)
        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, list):
            parts: list[str] = []
            for item in detail:
                if isinstance(item, dict):
                    text = str(item.get("msg") or "").strip()
                    location = item.get("loc")
                    if location:
                        text = f"{text}（{'.'.join(str(part) for part in location)}）"
                    if text:
                        parts.append(text)
                elif str(item).strip():
                    parts.append(str(item).strip())
            if parts:
                return "；".join(parts)
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    text = " ".join(str(body or "").split())
    if text:
        return text[:200]
    return f"服务返回 HTTP {status}"


def _retry_after(response: HttpResponse) -> int | None:
    raw = _header_map(response.headers).get("retry-after")
    if raw is None:
        return None
    try:
        return int(str(raw).strip(), 10)
    except ValueError:
        return None


def _failure_from_response(response: HttpResponse) -> Failure:
    status = response.status
    body = _json_body(response)
    message = _message_from_body(body, status)
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if status == 429 or code == "RATE_LIMITED":
        return Failure("rate_limited", status, message, True, _retry_after(response))
    if status == 503 or code == "NOT_READY":
        return Failure("unavailable", status, message, True, _retry_after(response))
    if status in (400, 422):
        return Failure("invalid_argument", status, message, False)
    if status in (401, 403):
        return Failure("unauthorized", status, message, False)
    if status == 404:
        return Failure("not_found", status, message, False)
    if status == 409:
        return Failure("conflict", status, message, False)
    if 300 <= status < 400:
        return Failure("unavailable", status, f"服务返回重定向（HTTP {status}），nmsctl 不跟随", True)
    if status >= 500:
        return Failure("internal", status, message, True, _retry_after(response))
    return Failure("internal", status, message, False)


def _success_from_response(response: HttpResponse) -> dict[str, Any]:
    body = _json_body(response)
    if body is None:
        raise NmsFailure(
            Failure("internal", response.status, "响应不是合法 JSON", False)
        )
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        raise NmsFailure(_failure_from_response(response))
    if isinstance(body, dict) and "data" in body and "status" in body:
        return {
            "request_id": body.get("request_id"),
            "data_source": body.get("data_source"),
            "generated_at": body.get("generated_at"),
            "data": body.get("data"),
        }
    # /openapi.json 等非信封响应按原始 JSON 处理。
    return {
        "request_id": None,
        "data_source": "none",
        "generated_at": None,
        "data": body,
    }


def _normalize_list(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    items = data.get("items")
    if not isinstance(items, list):
        return data
    total = data.get("total")
    limit = data.get("limit")
    offset = data.get("offset")
    if not isinstance(total, int):
        return data
    current_offset = offset if isinstance(offset, int) else 0
    normalized = dict(data)
    normalized["has_more"] = current_offset + len(items) < total
    return normalized


def _success_envelope(
    command: str,
    url: str,
    parsed: dict[str, Any],
    data: Any,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    return {
        "ok": True,
        "command": command,
        "url": url,
        "request_id": parsed.get("request_id"),
        "data_source": parsed.get("data_source"),
        "generated_at": parsed.get("generated_at"),
        "retrieved_at": _format_z(now()),
        "data": data,
        "error": None,
    }


def _failure_envelope(command: str, url: str, failure: Failure) -> dict[str, Any]:
    return {
        "ok": False,
        "command": command,
        "url": url,
        "error": failure.as_dict(),
    }


# ---------------------------------------------------------------------------
# 输出格式：JSON / 表格 / CSV
# ---------------------------------------------------------------------------


def _dumps(value: Any, indent: int = 2) -> str:
    return json.dumps(value, ensure_ascii=False, indent=indent)


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _guard_formula(text: str) -> str:
    if text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _items_from_data(data: Any) -> list[Any]:
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return list(data["items"])
    if isinstance(data, list):
        return list(data)
    return []


def _to_csv(items: Sequence[Any], bom: bool) -> str:
    if not items:
        return "\ufeff" if bom else ""
    rows: list[dict[str, str]] = []
    columns: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            row = {"value": _cell_text(item)}
        else:
            row = {key: _cell_text(value) for key, value in item.items()}
        for key in row:
            if key not in columns:
                columns.append(key)
        rows.append(row)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_guard_formula(row.get(column, "")) for column in columns])
    text = buffer.getvalue()
    if bom:
        text = "\ufeff" + text
    return text


def _write_text_file(path_text: str, text: str) -> tuple[Path, int]:
    path = Path(os.path.expanduser(path_text))
    path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve server CSV line endings even on Windows. Report the actual bytes written.
    return path, path.write_bytes(text.encode("utf-8"))


def _render_table(data: Any) -> str:
    if isinstance(data, dict) and not isinstance(data.get("items"), list):
        rows = [{"field": key, "value": value} for key, value in data.items()]
    else:
        rows = _items_from_data(data)
    if not rows:
        return "（无记录）"
    columns: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            for key in row:
                if key not in columns:
                    columns.append(key)
        elif "value" not in columns:
            columns.append("value")
    rendered: list[dict[str, str]] = []
    for row in rows:
        if isinstance(row, dict):
            values = {column: _cell_text(row.get(column)) for column in columns}
        else:
            values = {"value": _cell_text(row)}
        for column, text in values.items():
            if len(text) > 60:
                values[column] = text[:57] + "…"
        rendered.append(values)
    widths = [len(column) for column in columns]
    for row in rendered:
        for index, column in enumerate(columns):
            widths[index] = max(widths[index], len(row.get(column, "")))
    header = "  ".join(column.ljust(widths[index]) for index, column in enumerate(columns))
    lines = [header, "-" * len(header)]
    for row in rendered:
        lines.append(
            "  ".join(row.get(column, "").ljust(widths[index]) for index, column in enumerate(columns))
        )
    return "\n".join(lines)


def _emit_meta(stream: Any, value: dict[str, Any]) -> None:
    stream.write(_compact(value) + "\n")


def _emit_envelope(
    command: Command, options: Options, envelope: dict[str, Any], runtime: Runtime
) -> int:
    if options.output_format == "csv":
        text = _to_csv(_items_from_data(envelope["data"]), options.bom)
    elif options.output_format == "table":
        data = envelope.get("data", envelope)
        if envelope.get("warnings") and "data" in envelope:
            data = {**data, "warnings": envelope["warnings"]}
        text = _render_table(data) + "\n"
    else:
        text = _dumps(envelope) + "\n"
    if options.out_path:
        path, size = _write_text_file(options.out_path, text)
        _emit_meta(runtime.out, {"ok": True, "path": str(path), "bytes": size})
    else:
        runtime.out.write(text)
    if options.output_format == "csv":
        _emit_meta(
            runtime.err,
            {
                "ok": True,
                "command": command.name,
                "url": envelope.get("url"),
                "data_source": envelope.get("data_source"),
                "generated_at": envelope.get("generated_at"),
            },
        )
    return 0


def _emit_failure(
    command: Command | None, options: Options, failure: Failure, url: str | None, runtime: Runtime
) -> int:
    name = command.name if command else ""
    envelope = _failure_envelope(name, url, failure)
    runtime.out.write(_dumps(envelope) + "\n")
    return failure.exit_code


# ---------------------------------------------------------------------------
# 命令执行
# ---------------------------------------------------------------------------


def _resolve_base_url(environment: dict[str, str]) -> str:
    raw = (environment.get("NMS_URL") or DEFAULT_URL).strip()
    # URLs are included in output and verbose logs. Reject credentials before
    # requests and never echo the raw input, even on malformed IPv6/port errors.
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError:
        raise UsageError("NMS_URL 的主机名或端口无效") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or port == 0:
        raise UsageError("NMS_URL 必须是有效的 http/https 服务地址")
    if parts.username is not None or parts.password is not None or "@" in urllib.parse.unquote(parts.netloc):
        raise UsageError("NMS_URL 不能包含用户名或密码")
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise UsageError("NMS_URL 不能包含路径、查询或片段")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", "")).rstrip("/")


def _resolve_timeout(environment: dict[str, str], override: int | None) -> int:
    if override is not None:
        return override
    raw = environment.get("NMS_TIMEOUT")
    if raw is None or not str(raw).strip():
        return DEFAULT_TIMEOUT
    try:
        value = int(str(raw).strip(), 10)
    except ValueError as exc:
        raise UsageError(f"NMS_TIMEOUT 需要整数，收到 {raw!r}") from exc
    if value < MIN_TIMEOUT or value > MAX_TIMEOUT:
        raise UsageError(f"NMS_TIMEOUT 需要在 {MIN_TIMEOUT}–{MAX_TIMEOUT} 秒之间")
    return value


def _get(runtime: Runtime, url: str) -> HttpResponse:
    try:
        return runtime.get(url)
    except TransportError as exc:
        raise NmsFailure(Failure("network", None, exc.message, True)) from exc


def _run_remote(command: Command, options: Options, values: dict[str, Any], positionals: list[Any], runtime: Runtime) -> int:
    window = _build_window(command, values, runtime.now)
    path = _format_path(command, positionals)
    query = _build_query(command, options, values, window)
    url = runtime.build_url(path, query)
    response = _get(runtime, url)
    if command.raw_csv:
        return _emit_raw_csv(command, options, response, url, runtime)
    if not 200 <= response.status < 300:
        raise NmsFailure(_failure_from_response(response))
    parsed = _success_from_response(response)
    data = parsed.get("data")
    if command.list_data:
        data = _normalize_list(data)
    envelope = _success_envelope(command.name, url, parsed, data, runtime.now)
    return _emit_envelope(command, options, envelope, runtime)


def _emit_raw_csv(
    command: Command,
    options: Options,
    response: HttpResponse,
    url: str,
    runtime: Runtime,
) -> int:
    if not 200 <= response.status < 300:
        raise NmsFailure(_failure_from_response(response))
    text = response.body
    if text.startswith("\ufeff"):
        text = text[1:]
    if text and not text.endswith("\n"):
        text += "\n"
    if options.bom:
        text = "\ufeff" + text
    if options.out_path:
        path, size = _write_text_file(options.out_path, text)
        _emit_meta(runtime.out, {"ok": True, "path": str(path), "bytes": size})
        return 0
    runtime.out.write(text)
    _emit_meta(
        runtime.err,
        {"ok": True, "command": command.name, "url": url, "bytes": len(text.encode("utf-8"))},
    )
    return 0


def _brief_window(command: Command, values: dict[str, Any], runtime: Runtime) -> tuple[datetime, datetime]:
    window = _build_window(command, values, runtime.now)
    assert window is not None
    return window


def _run_brief(command: Command, options: Options, values: dict[str, Any], runtime: Runtime) -> int:
    window = _brief_window(command, values, runtime)
    limit = options.limit if options.limit_given else command.limit_default
    from_text = _format_z(window[0])
    to_text = _format_z(window[1])
    sections: list[tuple[str, str, dict[str, Any]]] = [
        ("health", "/api/v1/health", {}),
        ("overview", "/api/v1/overview", {}),
        ("active_events", "/api/v1/events", {"state": "active", "limit": limit, "offset": 0, "from": from_text, "to": to_text}),
        ("open_risks", "/api/v1/risks", {"state": "open", "limit": limit, "offset": 0, "from": from_text, "to": to_text}),
        ("scan_status", "/api/v1/security/scan-status", {}),
        ("latest_run", "/api/v1/collector-runs", {"limit": 1, "offset": 0}),
    ]
    data: dict[str, Any] = {}
    warnings: list[dict[str, Any]] = []
    failures: list[tuple[str, Failure, str]] = []
    urls: dict[str, str] = {}
    for name, path, query in sections:
        url = runtime.build_url(path, query)
        urls[name] = url
        try:
            response = _get(runtime, url)
            if not 200 <= response.status < 300:
                failure = _failure_from_response(response)
                data[name] = None
                failures.append((name, failure, url))
                warnings.append({"section": name, **failure.as_dict(), "url": url})
                continue
            parsed = _success_from_response(response)
            section_data = parsed.get("data")
            if isinstance(section_data, dict):
                section_data = _normalize_list(section_data)
            data[name] = section_data
        except NmsFailure as exc:
            data[name] = None
            failures.append((name, exc.failure, url))
            warnings.append({"section": name, **exc.failure.as_dict(), "url": url})
    if len(failures) == len(sections):
        failure = failures[0][1]
        envelope = {
            "ok": False,
            "command": command.name,
            "window": {"from": from_text, "to": to_text},
            "sections": data,
            "warnings": warnings,
            "error": {"kind": "unavailable", "status": failure.status, "message": "所有核心段均读取失败", "retryable": True, "retry_after": failure.retry_after},
        }
        # A failed refresh must not replace the last successful snapshot.
        runtime.out.write(_dumps(envelope) + "\n")
        return 7
    envelope = {
        "ok": True,
        "command": command.name,
        "window": {"from": from_text, "to": to_text},
        "sections": data,
        "warnings": warnings,
        "retrieved_at": _format_z(runtime.now()),
    }
    return _emit_envelope(command, options, envelope, runtime)


def _run_risk(command: Command, options: Options, positionals: list[Any], runtime: Runtime) -> int:
    path = _format_path(command, positionals)
    url = runtime.build_url(path, {})
    response = _get(runtime, url)
    if not 200 <= response.status < 300:
        raise NmsFailure(_failure_from_response(response))
    parsed = _success_from_response(response)
    data = parsed.get("data")
    warnings: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        raise NmsFailure(Failure("internal", response.status, "风险详情不是 JSON 对象", False))
    event_id = data.get("event_id")
    if isinstance(event_id, int):
        related_url = runtime.build_url(
            f"/api/v1/events/{event_id}/evidence", {"limit": 20, "offset": 0}
        )
        try:
            related_response = _get(runtime, related_url)
            if 200 <= related_response.status < 300:
                related = _success_from_response(related_response)
                related_data = _normalize_list(related.get("data"))
                data["related_evidence"] = related_data
            else:
                failure = _failure_from_response(related_response)
                data["related_evidence"] = None
                data["related_evidence_note"] = "关联原始样本读取失败，不能据此判断有无样本。"
                warnings.append({"section": "related_evidence", **failure.as_dict(), "url": related_url})
        except NmsFailure as exc:
            data["related_evidence"] = None
            data["related_evidence_note"] = "关联原始样本读取失败，不能据此判断有无样本。"
            warnings.append({"section": "related_evidence", **exc.failure.as_dict(), "url": related_url})
    else:
        data["related_evidence"] = None
        data["related_evidence_note"] = "风险记录未关联故障事件（event_id 为空），不能由此判断设备状态。"
    envelope = _success_envelope(command.name, url, parsed, data, runtime.now)
    envelope["warnings"] = warnings
    return _emit_envelope(command, options, envelope, runtime)


# ---------------------------------------------------------------------------
# 本地命令与帮助
# ---------------------------------------------------------------------------


def _schema() -> dict[str, Any]:
    commands: list[dict[str, Any]] = []
    for command in COMMANDS:
        commands.append(
            {
                "name": command.name,
                "method": "GET" if command.path else "LOCAL",
                "path": command.path or None,
                "local": command.local or None,
                "gui": command.gui,
                "summary": command.summary,
                "arguments": [
                    {
                        "flag": flag.flag,
                        "query": flag.key,
                        "type": flag.kind,
                        "required": flag.required,
                        "choices": list(flag.choices),
                        "default": flag.default,
                    }
                    for flag in command.flags
                ],
                "positionals": [
                    {"name": label, "type": kind} for label, kind in command.positionals
                ],
                "paginated": command.paginated,
                "limit_max": command.limit_max if command.paginated else None,
                "time_window": command.time_window,
                "time_required": command.time_required,
                "raw_csv": command.raw_csv,
            }
        )
    return {
        "ok": True,
        "read_only": True,
        "command": "schema",
        "version": VERSION,
        "default_url": DEFAULT_URL,
        "env": {
            "NMS_URL": "服务地址，默认 http://127.0.0.1:8011，不接受用户名或密码",
            "NMS_TIMEOUT": f"请求超时秒数，默认 {DEFAULT_TIMEOUT}，范围 {MIN_TIMEOUT}–{MAX_TIMEOUT}",
        },
        "exit_codes": {str(code): kind for kind, code in EXIT_CODES.items()},
        "commands": commands,
    }


def _run_local(command: Command, options: Options, runtime: Runtime) -> int:
    if command.local == "schema":
        text = _dumps(_schema()) + "\n"
        if options.out_path:
            path, size = _write_text_file(options.out_path, text)
            _emit_meta(runtime.out, {"ok": True, "path": str(path), "bytes": size})
            return 0
        runtime.out.write(text)
        return 0
    if command.local == "skill":
        try:
            text = SKILL_FILE.read_text(encoding="utf-8")
        except OSError as exc:
            raise NmsFailure(
                Failure("internal", None, f"读取技能文档失败：{exc}", False)
            ) from exc
        if options.out_path:
            path, size = _write_text_file(options.out_path, text)
            _emit_meta(runtime.out, {"ok": True, "path": str(path), "bytes": size})
            return 0
        runtime.out.write(text)
        return 0
    raise UsageError(f"未知本地命令 {command.name}")


def _global_help() -> str:
    lines = [
        f"nmsctl {VERSION} — NMS 只读命令行客户端",
        "",
        "用法: nmsctl <命令> [选项]",
        "",
        "只读: 只发送 GET 请求；不读取、不打印管理令牌；没有确认/保存/采集/测试等写命令。",
        "写操作请在网页中完成（例如【故障管理 → 告警、确认与恢复】）。",
        "",
        f"环境: NMS_URL（默认 {DEFAULT_URL}）、NMS_TIMEOUT（默认 {DEFAULT_TIMEOUT} 秒）",
        "",
        "全局选项:",
        "  --json | --table          输出格式（默认 json）",
        "  --format csv              列表命令只输出 CSV 行",
        "  --out PATH                按选定格式保存，成功时 stdout 只打印文件元信息",
        "  --limit N                 普通分页默认 50，最大 500（evidence 最大 100）",
        "  --offset N                默认 0",
        "  --timeout N               覆盖 NMS_TIMEOUT，范围 1–120",
        "  --verbose                 把请求 URL/状态/耗时写到 stderr",
        "  --bom                     CSV 带 UTF-8 BOM（默认不带）",
        "  --help                    本帮助；命令后使用则显示该命令详情",
        "",
        "命令（GUI 位置见 `nmsctl <命令> --help` 或 `nmsctl schema`）:",
    ]
    for command in COMMANDS:
        lines.append(f"  {command.name:<24} {command.summary}")
    lines.extend(
        [
            "",
            "退出码: 0 成功 · 1 内部/解析/5xx · 2 用法/400/422 · 3 401/403 · 4 404",
            "        5 409 · 6 429 · 7 503/连接失败/超时/DNS",
            "",
            "提示: `nmsctl schema` 输出机器可读命令表；`nmsctl skill` 输出 agent 技能文档。",
        ]
    )
    return "\n".join(lines) + "\n"


def _command_help(command: Command) -> str:
    lines = [
        f"nmsctl {command.name} — {command.summary}",
        "",
        f"GUI 位置: {command.gui}",
    ]
    if command.path:
        lines.extend(["", f"请求: GET {command.path}"])
    elif command.local:
        lines.extend(["", "请求: 本地读取，不联网"])
    if command.time_window:
        lines.append("时间: --since 30m|24h|7d，或成对的 --from/--to（ISO 8601，必须带时区）")
    if command.time_required:
        lines.append("必填: 时间窗口（--since 或 --from/--to）")
    if command.paginated:
        lines.append(f"分页使用 --limit（默认 {command.limit_default}，最大 {command.limit_max}）和 --offset，结果含 has_more")
    if command.flags:
        lines.append("")
        lines.append("选项:")
        for flag in command.flags:
            kind = flag.kind
            if kind == "choice":
                kind = "|".join(flag.choices)
            elif kind in ("true", "false"):
                kind = "开关"
            required = "（必填）" if flag.required else ""
            lines.append(f"  {flag.flag:<16} {flag.help or kind}{required}")
    if command.positionals:
        lines.append("")
        lines.append("位置参数:")
        for label, kind in command.positionals:
            lines.append(f"  {label:<16} {kind}")
    if command.name == "brief":
        lines.extend(
            [
                "",
                "说明: 依次读取 health、overview、活跃故障、待处理风险、扫描状态、最近采集；",
                "      单段失败只产生 warning，全部失败时退出 7，保留已有的输出文件。",
            ]
        )
    if command.name == "risk":
        lines.extend(
            [
                "",
                "说明: 风险详情读取成功后，若记录含 event_id，会再读关联原始样本；",
                "      样本读取失败只写 warning，不改变风险状态口径。",
            ]
        )
    lines.extend(["", f"返回: 完整信封见 `nmsctl --help`；`--out` 只打印 path/bytes。"])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="")
        except (AttributeError, ValueError):
            pass


def _prepare(
    argv: Sequence[str],
) -> tuple[Command | None, Options, dict[str, Any], list[Any], bool]:
    for token in argv:
        name = token.split("=", 1)[0]
        if name == "--token":
            raise UsageError("nmsctl 不读取管理令牌，--token 不受支持；写操作请在网页中完成")
    command_name, start, end, early_help = _find_command(argv)
    if command_name is None:
        return None, Options(help=True), {}, [], True
    command = COMMANDS_BY_NAME.get(command_name)
    if command is None:
        raise UsageError(f"未知命令 {command_name}；用 `nmsctl --help` 查看命令表")
    rest = list(argv[:start]) + list(argv[end:])
    options, values, raw_positionals = _parse_tokens(rest, command)
    if options.help or early_help:
        options.help = True
        return command, options, values, [], False
    positionals = _validate(command, options, values, raw_positionals)
    return command, options, values, positionals, False


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    stdout: Any = None,
    stderr: Any = None,
    env: dict[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
) -> int:
    """运行一次 CLI；返回进程退出码。测试可注入 transport/stdout/stderr/env/now。"""
    if argv is None:
        argv = sys.argv[1:]
    using_real_stdio = stdout is None and stderr is None
    if using_real_stdio:
        _configure_stdio()
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    environment = dict(os.environ if env is None else env)
    clock = now or _utc_now
    runtime = Runtime(transport or UrllibTransport(), out, err, clock)
    command: Command | None = None
    options = Options()
    url: str | None = None
    try:
        command, options, values, positionals, only_help = _prepare(list(argv))
        if only_help or command is None:
            out.write(_global_help())
            return 0
        if options.help:
            out.write(_command_help(command))
            return 0
        if command.local:
            return _run_local(command, options, runtime)
        runtime.base_url = _resolve_base_url(environment)
        runtime.timeout = _resolve_timeout(environment, options.timeout)
        runtime.verbose = options.verbose
        if command.name == "brief":
            return _run_brief(command, options, values, runtime)
        if command.name == "risk":
            return _run_risk(command, options, positionals, runtime)
        return _run_remote(command, options, values, positionals, runtime)
    except UsageError as exc:
        err.write(f"nmsctl: {exc}\n")
        err.write("用 `nmsctl --help` 查看用法。\n")
        return EXIT_CODES["usage"]
    except NmsFailure as exc:
        return _emit_failure(command, options, exc.failure, url, runtime)
    except OSError as exc:
        failure = Failure("internal", None, f"本地文件操作失败：{exc}", False)
        return _emit_failure(command, options, failure, url, runtime)
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底，避免把栈打给用户
        if runtime.verbose:
            import traceback

            traceback.print_exc(file=err)
        failure = Failure("internal", None, f"内部错误：{exc}", False)
        return _emit_failure(command, options, failure, url, runtime)


if __name__ == "__main__":
    sys.exit(main())
