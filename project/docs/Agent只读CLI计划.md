# Agent 只读接口实施计划：`nmsctl` + 技能文档

- 状态：已实施（2026-12-08）
- 版本：v1（2026-12-08）
- 读者：执行实现的编码 agent
- 一句话：给本系统加一个**只读 CLI** 和一份**技能文档**，让任意编码型 agent 能安全、精确地读取 NMS 数据并做检测分析；不新增任何写能力。

---

## 0. 开工前先读

按顺序读：

1. 仓库根 `AGENTS.md`（工作方法、测试基线、提交规则）
2. `交接文档.md`（项目边界与已知坑）
3. `project/README.md`（三种运行模式）
4. `project/接口与数据合同.md`（API 语义）
5. 本文件

当前代码事实（实现时以代码为准，不要写死）：

- `project/app/main.py:35`：`APP_VERSION = "0.6.0"`。
- `project/app/core/db.py:202`：`CURRENT_SCHEMA_VERSION = 5`。
- `project/app/main.py` 共 53 个路由；GET 不校验令牌，所有 POST/DELETE 需 `X-Admin-Token`。
- 成功响应统一外壳：`request_id / status / data_source / generated_at / data / error`。
- 错误响应是 FastAPI 原生格式：`{"detail": "..."}`；422 时 `detail` 是数组。
- 测试基线：132 项 Python 用例；五组前端 Node 检查。本任务只加 Python 测试。

工作规则：在 `djh` 分支上做；不要推 `main`；本轮用户口径是**不推到 GitHub**。提交信息用英文祈使句。

---

## 1. 目标与非目标

### 1.1 目标

1. 新增 `project/tools/nmsctl.py`：只读 CLI，仅用 Python 标准库，Windows/Linux 都能跑。
2. 新增 `project/skills/nms/SKILL.md`：给编码型 agent 的技能文档，包含工作流、术语、边界、示例。
3. 所有描述使用 **GUI 上的名称**，精确到“模块 → 区块 → 字段/按钮”，见第 9 节对照表。
4. agent 能通过 `--json`、`--format csv`、`--out` 把数据落到文件里做检测分析（agent 的强项是文件处理，不是替人点按钮）。
5. 补齐单测与文档，`python -m pytest -q` 保持全绿。

### 1.2 非目标（硬边界）

- **不实现任何写操作**：确认告警、确认风险、保存/删除基线、端口检查、iperf3、采集、修改限流，全部留在 GUI 由人操作。
- 不新增服务端接口、字段、鉴权、数据库迁移。
- 不做 MCP server、A2A、SSE、`agent_audit` 表；这些是后续阶段。
- 不改前端 HTML/CSS/JS；本任务不跑 DOM 冒烟。
- 不引入 `requests`、`typer`、`click`、`pandas` 等第三方依赖。
- CLI 不读取、不打印、不保存 `NMS_API_TOKEN`；不提供 `--token` 参数。
- 不提供 `curl` 式万能透传（如 `nmsctl api POST /anything`）。只暴露固定子命令。

> 只读不是靠提示词保证，而是靠代码保证：命令表里没有写方法；传输层断言 `method == "GET"`；请求头里永远没有 `X-Admin-Token`。

---

## 2. 设计原则

| 原则 | 落地方式 |
|---|---|
| 只读由结构保证 | 命令注册表只含 GET；`fetch()` 里断言方法；拒绝调用需要管理令牌的 GET（`auth/status`、`settings/write-limits`） |
| 保留原始语义 | `null`、`unknown`、`valid=false`、`query_status`、`invalid_reason` 原样输出；禁止补 0、禁止把“无记录”写成“正常” |
| 术语与 GUI 对齐 | 每个命令带 `gui` 字段，写明精确位置；帮助与技能文档用 GUI 名称 |
| 一次给全上下文 | 复合命令 `brief`、`risk` 减少多轮调用 |
| 失败可解释 | 错误分类、退出码、`retryable`、`retry_after` |
| 文件处理友好 | `--out`、`--format csv`、`--json`、`openapi`、`schema` |
| 不替 agent 下结论 | CLI 只搬运事实；检测判断写在 SKILL 工作流里 |

---

## 3. 交付物

新增：

```text
project/tools/nmsctl.py             # CLI（stdlib only）
project/tools/__init__.py           # 可为空，便于测试导入；若不方便可省
project/skills/nms/SKILL.md         # 技能文档
project/tests/test_nmsctl.py        # 单测
project/docs/Agent只读CLI计划.md     # 本文件
```

修改：

```text
project/README.md                   # 新增“Agent 只读接口（nmsctl）”一节
project/docs/架构与模块说明.md       # 模块清单加两条
AGENTS.md                           # 加一行指针（不要重写全文）
```

可选：`project/docs/使用说明.md` 增加一小节“让 agent 读取数据”，非必须。

---

## 4. 总体结构

```text
argv
 → 解析全局参数
 → 查命令表（name, args, GET path, query 映射, gui 位置）
 → 构造 query（时间/分页/筛选）
 → urllib.request（GET，禁代理，超时，identity 编码）
 → 解析响应：成功外壳 / FastAPI 错误
 → 输出层：json | table | csv
 → 退出码
```

要求：

- 无状态、无缓存、无配置文件；只认环境变量与命令行。
- 命令表是单一事实来源：`--help`、`schema`、SKILL.md 示例都从它生成或校验。
- 时间统一用 UTC 处理、UTC 输出（`Z` 结尾）；SKILL 里说明 GUI 按北京时间（UTC+8）显示。
- 排序、字段顺序尽量保持服务端返回，不重排、不丢字段。

---

## 5. CLI 规范

### 5.1 启动方式

Windows 本机：

```powershell
py -3.14 project\tools\nmsctl.py health
```

Linux / 虚拟环境：

```bash
python project/tools/nmsctl.py health
```

SKILL.md 里两种都写，并提醒：在 `project/` 目录下运行更好（相对路径稳定）。

### 5.2 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `NMS_URL` | `http://127.0.0.1:8011` | 服务地址只允许 `http://` / `https://`，禁止内嵌用户名和密码 |
| `NMS_TIMEOUT` | `10` | 秒，1–120 |

不读取 `NMS_API_TOKEN`。不接受 `--token`；出现该参数直接报错退出。

### 5.3 全局参数

| 参数 | 说明 |
|---|---|
| `--json` | 默认输出，机器可读 |
| `--table` | 人读表格（简单对齐，不引第三方库） |
| `--format csv` | 仅列表类命令；扁平化后写 CSV |
| `--out PATH` | 按选定格式写入文件，CSV 可加 `--bom`。全部请求失败时保留旧文件 |
| `--limit N` | 默认 50，一般上限 500，`evidence` 上限 100 |
| `--offset N` | 默认 0 |
| `--timeout N` | 覆盖 `NMS_TIMEOUT` |
| `--verbose` | 把 URL、耗时、HTTP 状态打到 stderr |
| `--help` | 命令级帮助；每个命令显示对应 GUI 位置 |

### 5.4 输出信封

成功：

```json
{
  "ok": true,
  "command": "events",
  "url": "http://127.0.0.1:8011/api/v1/events?limit=5",
  "request_id": "服务端返回的 request_id",
  "data_source": "sample",
  "generated_at": "2026-12-08T10:00:00Z",
  "retrieved_at": "2026-12-08T10:00:01Z",
  "data": { "items": [], "total": 0, "limit": 5, "offset": 0 },
  "error": null
}
```

失败：

```json
{
  "ok": false,
  "command": "event",
  "url": ".../api/v1/events/999",
  "error": {
    "kind": "not_found",
    "status": 404,
    "message": "event not found",
    "retryable": false,
    "retry_after": null
  }
}
```

规则：

- `data` 原样保留服务端返回，不裁剪字段（分页本身由服务端完成）。
- `url` 不包含令牌（本来也没有）。
- `retrieved_at` 用 UTC。
- `--out` 时，文件内容为完整信封；stdout 只打印 `{"ok":true,"path":"...","bytes":123}`。
- `--format csv` 时，stdout/文件只含 CSV 行；元信息（`data_source` 等）写 stderr，避免污染表格。

### 5.5 退出码

| 码 | 含义 | 典型来源 |
|---|---|---|
| 0 | 成功 | 2xx |
| 1 | 内部/解析错误 | JSON 解析失败、5xx、未知异常 |
| 2 | 用法/参数错误 | 参数缺失、时间格式错、服务端 400/422 |
| 3 | 未授权 | 401/403（CLI 正常不应出现） |
| 4 | 不存在 | 404 |
| 5 | 冲突 | 409 |
| 6 | 被限流 | 429（读取 `Retry-After`） |
| 7 | 服务不可用/未启用 | 503、连接拒绝、超时、DNS 失败 |

网络类错误 `retryable=true`；404/422/401 为 `false`。

### 5.6 时间参数

- `--since 30m|24h|7d`：从“现在”往前推；同时生成 `from`/`to`（UTC，秒级，`Z`）。
- `--from` / `--to`：ISO 8601，必须带时区；允许 `2026-12-08T10:00:00+08:00`。
- 服务端要求 `from` 与 `to` 成对；CLI 在本地先校验，缺一个直接退出 2。
- 输出不做时区转换；SKILL 里提醒“页面显示北京时间，CLI 输出 UTC”。

### 5.7 分页与截断

- 列表响应统一转成：`items / total / limit / offset / has_more`（`has_more = offset + len(items) < total`）。
- 默认不自动翻页；agent 自己用 `--offset`。
- 不提供 `--all`（避免一次拉爆）；需要全量时循环分页，SKILL 给示例。

### 5.8 只读与网络安全

- 只允许 GET；`fetch()` 内部断言，测试覆盖。
- 不发送 `Authorization`、`X-Admin-Token`、Cookie。
- 默认禁用环境代理：`urllib.request.ProxyHandler({})`；避免本机代理干扰 loopback。
- 请求头带 `Accept: application/json`、`Accept-Encoding: identity`（避免 gzip 解码差异）。
- 不跟随跨主机重定向；若发生，报错退出 7。
- URL 只允许 `http`/`https`；默认只建议 loopback，但允许内网地址（由用户显式设置 `NMS_URL`）。

---

## 6. 命令表（v1 必须实现）

> “GUI 位置”必须与第 9 节一致；`--help` 和 SKILL.md 都要显示这一列。

### 6.1 基础

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `health` | — | `GET /api/v1/health` | 页头“检查运行状态” |
| `overview` | — | `GET /api/v1/overview` | 概览 → 网络概览 / 运行状态 |
| `openapi` | `--out` | `GET /openapi.json` | 运行与采集底部“API 结构见 /openapi.json” |
| `schema` | — | 无（本地命令表） | — |
| `skill` | — | 无（打印 SKILL.md） | — |

### 6.2 配置管理

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `devices` | `--device`, `--limit`, `--offset` | `GET /api/v1/devices` | 配置管理 → 设备 |
| `interfaces` | `--device`, 分页 | `GET /api/v1/interfaces` | 配置管理 → 接口 |
| `addresses` | `--device`, `--latest`, `--discovery`, 分页 | `GET /api/v1/interface-addresses` | 配置管理 → 地址（接口 IP 与掩码） |
| `discoveries` | `--device`, `--latest`, 分页 | `GET /api/v1/network-discoveries` | 配置管理 → 地址发现 |
| `routes` | `--device`, 分页 | `GET /api/v1/routes` | 配置管理 → 路由 |
| `topology` | — | `GET /api/v1/topology` | 配置管理 → 拓扑与快照 |
| `snapshots` | `--device`, `--from`, `--to`, 分页 | `GET /api/v1/config-snapshots` | 配置管理 → 拓扑与快照 → 快照记录 |
| `config-diff` | `--before`, `--after` | `GET /api/v1/config-diff` | 配置管理 → 拓扑与快照 → 配置快照比较 |

### 6.3 故障管理

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `events` | `--state active\|recovered`, `--device`, `--from`, `--to`, `--evidence-limit`, 分页 | `GET /api/v1/events` | 故障管理 → 告警、确认与恢复 |
| `event` | `ID`, `--evidence-limit`（默认 3） | `GET /api/v1/events/{id}` | 故障管理 → “查看详情” |
| `evidence` | `EVENT_ID`, `--limit`, `--offset` | `GET /api/v1/events/{id}/evidence` | 告警详情页 “原始样本” |
| `diagnostics` | `--device` | `GET /api/v1/diagnostics` | 故障管理 → 诊断依据与排查建议 |
| `ping-samples` | `--device`, `--from`, `--to`, 分页 | `GET /api/v1/ping-samples` | 性能管理 → 端到端时延与丢包趋势 → 端到端样本明细 |
| `interface-status-samples` | `--interface`, `--from`, `--to`, 分页 | `GET /api/v1/interface-status-samples` | 故障管理 → 最近的连通性样本（接口状态部分） |

### 6.4 性能与计费

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `metrics` | `--interface`, `--kind interface_rate`, `--from`, `--to`, 分页 | `GET /api/v1/metrics` | 性能管理 → 接口方向速率趋势 → 接口速率样本明细 |
| `counter-samples` | `--interface`, `--from`, `--to`, 分页 | `GET /api/v1/counter-samples` | 性能管理（速率样本的原始计数） |
| `traffic` | `--interface`, `--from`, `--to`, `--direction in\|out\|both` | `GET /api/v1/traffic` | 计费管理 → 统计流量 |
| `export traffic` | 同上 + `--out` | `GET /api/v1/traffic/export.csv` | 计费管理 → “下载相同窗口的 CSV” |
| `traffic-pairs` | `--from`, `--to` | `GET /api/v1/traffic/pairs` | 计费管理 → 受控测试的网元对传输量 |
| `export traffic-pairs` | 同上 + `--out` | `GET /api/v1/traffic/pairs/export.csv` | 计费管理 → “下载网元对测试传输 CSV” |
| `tasks` | 分页 | `GET /api/v1/tasks` | 性能管理 → 受控 iperf3 测试（只读列表） |
| `task` | `ID` | `GET /api/v1/tasks/{id}` | 性能管理 → 受控 iperf3 测试 |

### 6.5 安全管理（全部只读）

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `risks` | `--state open\|acknowledged\|resolved`, `--device`, `--from`, `--to`, 分页 | `GET /api/v1/risks` | 安全管理 → 风险记录 |
| `risk` | `ID` | `GET /api/v1/risks/{id}` | 安全管理 → 风险详情 |
| `service-changes` | `--device`, `--port`, `--change-type`, `--from`, `--to`, 分页 | `GET /api/v1/security/service-changes` | 安全管理 → 服务变化记录 |
| `policy` | — | `GET /api/v1/security/policy` | 安全管理 → 规则与判定口径 |
| `scan-status` | — | `GET /api/v1/security/scan-status` | 安全管理 → 持续扫描监测（被动监听） |
| `scan-windows` | `--sensor`, `--source-scope internal\|external\|unknown`, `--matched` / `--unmatched`, 分页 | `GET /api/v1/security/scan-windows` | 安全管理 → 最近命中的扫描窗口 |
| `baselines` | `--device`, 分页 | `GET /api/v1/service-baselines` | 安全管理 → 服务基线 |
| `service-checks` | `--device`, 分页 | `GET /api/v1/service-checks` | 安全管理 → 最近端口检查 |

### 6.6 运行

| 命令 | 参数 | HTTP | GUI 位置 |
|---|---|---|---|
| `collector-runs` | 分页 | `GET /api/v1/collector-runs` | 运行与采集 → 最近采集 |

明确**不提供**：`auth/status`、`settings/write-limits`、任何 POST/DELETE、任何“执行采集/确认/探测/测速/保存基线”。

---

## 7. 复合命令（重点）

### 7.1 `nmsctl brief --since 24h [--limit 5]`

一次给 agent 一个“值班上下文”。内部依次调用（单个失败不拖垮整体）：

1. `health`
2. `overview`
3. `events?state=active&limit=N&from=...&to=...`
4. `risks?state=open&limit=N&from=...&to=...`
5. `scan-status`
6. `collector-runs?limit=1`

输出：

```json
{
  "ok": true,
  "command": "brief",
  "window": {"from": "...Z", "to": "...Z"},
  "sections": {
    "health": {...},
    "overview": {...},
    "active_events": {...},
    "open_risks": {...},
    "scan_status": {...},
    "latest_run": {...}
  },
  "warnings": [
    {"section": "scan_status", "message": "503 ...", "retryable": true}
  ]
}
```

退出码：所有核心段都失败 → 7；部分失败 → 0，但必须带 `warnings`。禁止把失败段填成空数组假装“没有”。

### 7.2 `nmsctl risk ID`

`GET /api/v1/risks/{id}` 已返回 `evidence` 与 `events`（`risk_events` 审计）。若该风险带 `event_id`，再调用 `GET /api/v1/events/{event_id}/evidence?limit=20` 附在 `related_evidence`。输出保留：

- `state`：`open/acknowledged/resolved`
- `evidence`：原样
- `events`：原样（actor 只是技术写入方，不是操作人身份）
- `related_evidence`：原始样本或“样本缺失”占位

---

## 8. Agent 检测工作流（SKILL.md 必须覆盖）

每条工作流都要写：**目的 → 命令 → 看哪些字段 → 输出结构 → 不能下什么结论**。检测结论统一用“观察 / 证据 / 不确定性 / 建议”四段，不写“网络正常”“已修复”。

### 8.1 数据新鲜度

```bash
nmsctl health
nmsctl overview
nmsctl collector-runs --limit 1
```

看 `live_enabled`、`latest_collector_run.finished_at`、`data_source`。判断“数据是否新鲜”，而不是“网络是否正常”。示例结论：“最近采集轮次为 …Z，当前无新样本；不能据此判断设备离线。”

### 8.2 故障定位

```bash
nmsctl brief --since 24h
nmsctl event 12 --evidence-limit 3
nmsctl evidence 12 --limit 50
nmsctl diagnostics --device host-1
```

看 `state=active`、`evidence_count`、`evidence_truncated`、`sample_available`、`query_status`。`sample_available=false` 表示“原始样本缺失”，不是“测量为 0”。

### 8.3 安全线索

```bash
nmsctl risks --state open --limit 20
nmsctl risk 5
nmsctl policy
nmsctl scan-status
nmsctl scan-windows --matched --limit 20
nmsctl service-changes --from ... --to ...
```

看 `risk_level`（只有 `warning`）、`evidence`、`source_scope`、`ports`、`coverage`、`limitations`。禁止写“遭到攻击”“存在漏洞”；写“疑似扫描线索，来源可能伪造，仅覆盖已配置监听地址”。

### 8.4 配置漂移

```bash
nmsctl snapshots --device router-1 --limit 20
nmsctl config-diff --before 3 --after 5
```

看 `changes`、`data_source`；区分“快照时间”和“当前时间”。

### 8.5 性能与计费缺口

```bash
nmsctl metrics --interface ... --from ... --to ...
nmsctl traffic --interface ... --from ... --to ...
nmsctl export traffic --interface ... --from ... --to ... --out traffic.csv
```

看 `valid`、`invalid_reason`、`coverage_pct`、`complete`、`attribution`。`valid=false` 的行保留在明细里，但不能连成趋势；`coverage_pct<100` 不能写“流量完整”。

### 8.6 文件处理（agent 的强项）

- JSON 落盘：`nmsctl events --since 24h --out events.json`
- 表格落盘：`nmsctl events --since 24h --format csv --out events.csv`
- 复杂分析：先 `--out`，再用 Python/jq 处理；不要让 agent 在对话里手抄大表。
- CSV 规则：只对 `items` 列表生效；嵌套对象压成一行 JSON 字符串；默认无 BOM（Excel 需要时加 `--bom`）；表头取首行键，后续新键追加。

---

## 9. GUI 术语对照（必须逐字使用）

> 这些是当前 `index.html` / `views.js` 的界面文字。SKILL.md 里描述一个操作时，必须写成“**安全管理 → 服务基线**”这种精确路径，不要写“安全页里那个表”。

| GUI 位置（逐字） | 说明 | 对应命令 |
|---|---|---|
| 页头“检查运行状态” | 运行状态 chip | `health` |
| 页头“刷新数据” | 手动刷新 | CLI 不需要；agent 重新调用命令 |
| 概览 → 网络概览 | 概览页标题 | `overview` |
| 概览 → 运行状态 | 采集模式、采集开关等 | `overview` / `health` |
| 概览 → 最近告警 | 最近 5 条 | `events --state active --limit 5` |
| 概览 → 待处理风险 | 最近 5 条 | `risks --state open --limit 5` |
| 故障管理 → 告警、确认与恢复 | 告警表 | `events` |
| 故障管理 → 查看详情 | 单条告警详情 | `event` |
| 告警详情 → 原始样本 | 证据样本 | `evidence` |
| 故障管理 → 诊断依据与排查建议 | 诊断表 | `diagnostics` |
| 故障管理 → 其余设备未取得诊断样本 | 无样本折叠项 | `diagnostics` |
| 配置管理 → 设备 | 设备表 | `devices` |
| 配置管理 → 接口 | 接口表 | `interfaces` |
| 配置管理 → 地址（接口 IP 与掩码） | 地址表 | `addresses` |
| 配置管理 → 地址 → 查询历史地址记录 | 历史分页 | `addresses`（不带 `--latest`） |
| 配置管理 → 地址发现 | 发现状态 | `discoveries` |
| 配置管理 → 路由 | 路由表 | `routes` |
| 配置管理 → 拓扑与快照 | 拓扑与快照 | `topology` / `snapshots` |
| 配置管理 → 拓扑与快照 → 配置快照比较 | 快照 diff | `config-diff` |
| 性能管理 → 端到端时延与丢包趋势 | ping 趋势 | `ping-samples` |
| 性能管理 → 接口方向速率趋势 | 速率趋势 | `metrics` |
| 性能管理 → 受控 iperf3 测试 | 任务列表 | `tasks` / `task` |
| 计费管理 → 统计流量 | 流量统计 | `traffic` |
| 计费管理 → 下载相同窗口的 CSV | CSV 导出 | `export traffic` |
| 计费管理 → 受控测试的网元对传输量 | 网元对 | `traffic-pairs` |
| 计费管理 → 下载网元对测试传输 CSV | 网元对 CSV | `export traffic-pairs` |
| 安全管理 → 风险记录 | 风险表 | `risks` |
| 安全管理 → 服务变化记录 | 服务变化 | `service-changes` |
| 安全管理 → 规则与判定口径 | 规则卡片 | `policy` |
| 安全管理 → 持续扫描监测（被动监听） | 监听状态 | `scan-status` |
| 安全管理 → 最近命中的扫描窗口 | 扫描窗口表 | `scan-windows` |
| 安全管理 → 主动端口检查与服务基线 | 基线/检查表单 | `baselines` / `service-checks`（只读） |
| 安全管理 → 服务基线 | 基线表 | `baselines` |
| 安全管理 → 最近端口检查 | 检查记录 | `service-checks` |
| 运行与采集 → 最近采集 | 采集轮次 | `collector-runs` |
| 运行与采集 → 管理令牌 / 执行一轮只读采集 / 写操作限流 | **写操作，仅人工在 GUI 完成** | CLI 不提供 |

状态词也必须逐字：

- 风险：`待处理`（open）、`已确认`（acknowledged）、`已解除`（resolved）
- 告警：`活跃`（active）、`已恢复`（recovered）
- 风险等级：只有 `warning`
- 数据来源：`sample`（演示样例）、`live`（真实采集）、`configured`（配置值）、`mixed`（混合）、`none`（无）
- 计费：时间统一为北京时间（UTC+8）；API/CLI 用 UTC

---

## 10. SKILL.md 结构（必须按此写）

```markdown
# NMS 只读技能

## 何时使用
## 何时不用
## 一分钟上手
## 术语与 GUI 对照
## 工作流
### 1. 健康与新鲜度巡检
### 2. 故障定位
### 3. 安全线索研判
### 4. 配置漂移核查
### 5. 性能与计费缺口
## 数据可信规则
## 只读边界（写操作去 GUI）
## 输出与文件处理
## 退出码
## 示例
```

必须包含的硬规则：

1. 先 `health`/`overview`，再下钻；不要一上来拉全表。
2. 引用任何数字都要带来源（`data_source`）与时间窗。
3. `sample` 是演示数据，不能写成“实测”。
4. “没有告警”≠“没有问题”；“已确认”≠“已修复”；“没有记录”≠“没有 IP/服务”。
5. 安全线索只写“疑似”，不写“攻击/漏洞/入侵”。
6. 写操作（确认、基线、探测、iperf、采集、限流）只能提示人去 GUI 的精确位置，agent 不执行。
7. 大结果先落盘再分析；不要把几十行 JSON 抄进对话。
8. 描述操作时使用第 9 节逐字 GUI 名称。

---

## 11. 测试计划

### 11.1 单测 `project/tests/test_nmsctl.py`

用注入的假传输层（不启服务、不联网），至少覆盖：

1. `health` 成功：信封字段齐全，退出 0。
2. 404：`detail` 字符串 → `kind=not_found`，退出 4。
3. 422：`detail` 数组 → `kind=invalid_argument`，退出 2，消息可读。
4. 连接拒绝/超时 → 退出 7，`retryable=true`。
5. 429：带 `Retry-After` → 退出 6，`retry_after` 有值。
6. `--since 24h` 生成成对的 `from`/`to`，`Z` 结尾，`from < to`。
7. 分页字段：`has_more` 正确。
8. `--format csv`：嵌套对象压成 JSON 字符串，行数正确，无 BOM；`--bom` 时有 BOM。
9. `--out`：文件写入完整信封，stdout 只有一行元信息。
10. `brief` 部分失败：`warnings` 非空、退出 0；全部失败退出 7。
11. 只读断言：假传输层记录到的所有请求方法都是 GET，且没有 `X-Admin-Token`/`Authorization`。
12. `--token` 参数被拒绝（退出 2）。
13. `skill` 能读到 `project/skills/nms/SKILL.md`（路径相对脚本解析，不依赖 cwd）。
14. `schema` 输出合法 JSON，`read_only: true`。

### 11.2 手工验收（demo）

```powershell
cd project
.\.venv\Scripts\python.exe run.py --port 8011
# 另开终端
py -3.14 tools\nmsctl.py health
py -3.14 tools\nmsctl.py brief --since 24h
py -3.14 tools\nmsctl.py risks --state open --limit 5
py -3.14 tools\nmsctl.py risk 1
py -3.14 tools\nmsctl.py events --since 7d --format csv --out $env:TEMP\events.csv
py -3.14 tools\nmsctl.py skill
```

验收点：

- 所有命令在 demo（只读）下可用；写接口一个都没碰。
- 输出里能看到 `data_source=sample`、`generated_at`、`retrieved_at`。
- `--out` 文件能被 `py -X utf8` 正常读取（无乱码）。
- `nmsctl --help` 每个命令带 GUI 位置。

### 11.3 回归

```bash
cd project
python -m pytest -q
```

必须全绿（132 项基线 + 新增用例）。不需要跑 DOM 检查，因为不改前端。

---

## 12. 文档更新清单

1. `project/README.md`：在“页面与 API”之后加“Agent 只读接口（nmsctl）”，写清：
   - 启动 demo 后即可用，无需令牌；
   - 三个示例（`health`、`brief`、`export traffic`）；
   - 明确“写操作仍在 GUI”；
   - 指向 `skills/nms/SKILL.md`。
2. `project/docs/架构与模块说明.md`：模块清单加：
   - `tools/nmsctl.py`：只读 CLI，GET 薄封装 + 复合命令；不写库。
   - `skills/nms/SKILL.md`：agent 技能文档，不参与运行时。
3. `AGENTS.md`：在开工前阅读列表加一条“`project/skills/nms/SKILL.md`（agent 只读接口）”；不要重写其他内容。
4. `project/接口与数据合同.md`：加一句“`nmsctl` 只调用现有 GET，不新增合同”。
5. 本文件：实施完成后把“状态”改为“已实施”，并在末尾追加“实际偏差”小节（如有）。

---

## 13. 实施步骤（建议顺序，每步可单独验证）

| 步骤 | 内容 | 完成标准 |
|---|---|---|
| 1 | 骨架：参数解析、命令表、传输层、信封、退出码、`health`/`overview` | 单测 1–5 通过；demo 上可跑 |
| 2 | 列表命令 + 分页 + 时间窗 + `--table` | `devices/interfaces/events/risks` 可用；分页正确 |
| 3 | 详情 + 证据 + 诊断 + `brief`/`risk` 复合 | `brief` 部分失败处理正确 |
| 4 | `--format csv`、`--out`、`openapi`、`schema`、`skill` | CSV/落盘测试通过 |
| 5 | SKILL.md 全文（5 个工作流 + GUI 对照） | 人工通读，术语逐字一致 |
| 6 | README/架构/AGENTS 更新 + 全量回归 | `pytest -q` 全绿；手工验收清单全过 |

---

## 14. 风险与坑

1. **Windows 编码**：stdout/stderr 强制 UTF-8；JSON 用 `ensure_ascii=False`；测试读文件用 UTF-8。
2. **代理**：本机环境变量可能带代理；默认 `ProxyHandler({})`，否则 loopback 也会被劫持。
3. **gzip**：请求头 `Accept-Encoding: identity`，避免不同 Python 版本的解压差异。
4. **FastAPI 错误格式**：成功有统一外壳，失败是 `detail`；不要假设失败也有 `request_id`。
5. **422 的 `detail` 是数组**：拼成可读字符串，别直接 `str()`。
6. **`from`/`to` 是关键字**：用 `params` 字典，别写 `from=` 变量。
7. **时间**：服务端要求带时区；`--since` 自己算好，别把本地时间当 UTC。
8. **CSV 注入**：以 `= + - @` 开头的单元格，导出时前面加 `'`（本地文件也做，成本低）。
9. **中文路径**：仓库路径含中文；所有文件操作用 `pathlib.Path`，UTF-8。
10. **端口**：demo 默认 8011；被占用时用 `NMS_URL` 指向别的端口。
11. **不要 import FastAPI**：CLI 与测试都不应依赖服务端包；stdlib + pytest 即可。
12. **不要改版本号**：`APP_VERSION` 由发布流程统一改；本任务不动。

---

## 15. Definition of Done

- [ ] `project/tools/nmsctl.py` 可独立运行，仅标准库。
- [ ] 命令表覆盖第 6 节全部只读命令；没有任何写方法。
- [ ] `--json` / `--table` / `--format csv` / `--out` 可用。
- [ ] `brief`、`risk` 复合命令可用，部分失败有 `warnings`。
- [ ] 退出码与错误分类符合第 5.5 节。
- [ ] `project/skills/nms/SKILL.md` 完成，术语与第 9 节逐字一致。
- [ ] `project/tests/test_nmsctl.py` 覆盖第 11.1 节 14 类场景。
- [ ] `python -m pytest -q` 全绿（≥132 项）。
- [ ] README、架构文档、AGENTS 指针已更新。
- [ ] 手工验收：demo 上 `health/brief/risks/events --format csv/skill` 全部正常。
- [ ] 能在文档里说清“不证明什么”：只读、不替代 GUI 写操作、不保证数据新鲜、不确认漏洞。

---

## 16. 附：给编码 agent 的执行提示

- 先读第 9 节，再写 SKILL.md；术语错一个字都算返工。
- 先做单测里的“假传输层”，后面所有命令都靠它测试，不要起服务。
- 每加一个命令，就在命令表里补 `gui` 字段，并让 `--help` 显示。
- 不要在代码里出现 `NMS_API_TOKEN` 字样（除了文档说明“不读取”）。
- 不要为了让输出“好看”而改字段名；agent 依赖稳定字段。
- 提交前 `git status` 只应有预期文件；不要带 `data/`、`.venv/`、`__pycache__/`。
- 完成后在 PR/提交说明里写：只读边界、新增命令数、测试结果、未做什么。

---

## 17. 实际偏差（2026-12-08 实施完成后追加）

1. **规模**：`project/tools/nmsctl.py` 1731 行、仅标准库；命令表 37 条（35 个单命令 + `export traffic` / `export traffic-pairs` 两个子命令）。`project/tests/test_nmsctl.py` 16 个用例覆盖第 11.1 节 14 类场景（部分场景合并成一个用例）。
2. **SKILL.md 章节**：5 个工作流标题按第 10 节原文（健康与新鲜度巡检 / 故障定位 / 安全线索研判 / 配置漂移核查 / 性能与计费缺口）；原先单列的“输出到文件与后续 agent”并入 `## 输出与文件处理`。第 9 节 36 条 GUI 术语逐字未改；SKILL 的数据来源表保留第 9 节原文，另加一行脚注说明合同来源表还含 `document`。
3. **回归**：WSL Ubuntu `python3 -m pytest -q` → **148 passed**（132 项基线 + 16 项新增）。Windows 原生有 11 项失败（数据库迁移要求备份文件 `0600` 权限、Linux 部署脚本），与本次改动无关，属 AGENTS 已记录的“Windows 原生跑不全”。
4. **手工验收**：demo（`run.py --port 8011`）上 `health`、`overview`、`topology`、`devices`、`interfaces`、`brief --since 24h`、`events`（含 `--format csv` / `--table`）、`risk 1`、`export traffic`、`export traffic-pairs`、`--out`、`schema`、`skill` 均正常，全部只发 GET；`risk 999` 退出 4，`--token` 退出 2。`--out` 写 `%TEMP%` 在本机 DSH 沙箱下会被 Python 拒绝（PermissionError），改写到 `project/data/` 验证通过；普通终端不受此限。
5. **指针文件**：仓库根 `AGENTS.md` 的第 6 条指针已写入本机文件，但该文件被 `.gitignore` 第 17 行 `/AGENTS.md` 忽略，因此不进入提交；未绕过 `.gitignore`。
6. **未做**：未新增 API、未改 `APP_VERSION`、未写数据库、未导入 FastAPI、未改前端；未执行 `git push`。
