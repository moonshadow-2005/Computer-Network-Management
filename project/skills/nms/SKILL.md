# NMS 只读技能

> 给编码型 agent 的技能文档：通过 `project/tools/nmsctl.py` 只读访问本仓库的网络管理系统（NMS），做巡检、故障排查、性能/计费核对与安全线索整理。本 CLI **只发 GET**，不确认告警/风险、不保存基线、不采集、不探测、不测速、不改限流；写操作由人在 GUI 完成。规范见 `project/docs/Agent只读CLI计划.md`，字段语义见 `project/接口与数据合同.md`。

## 何时使用

- 读取 NMS 状态、告警、风险、配置、性能、计费、安全线索，并落盘做分析。
- 把 GUI 上的数字对应到具体 API/字段，核对来源与时间。
- 给后续 agent 一份“值班上下文”（`brief`），或整理可复核的证据链。
- 分页/批量读取列表，用 Python、jq 等工具做统计比对（agent 的强项是文件处理）。

## 何时不用

- 要确认告警/风险、保存或删除基线、端口检查、iperf3、执行采集、修改限流：**去 GUI**，CLI 没有这些命令。
- 要鉴权或令牌校验（`auth/status`、`settings/write-limits` 不在命令表里）。
- 要构造、修改、删除任何数据；或需求要求确定“漏洞”“入侵”“攻击者身份”这类现有数据不支持的结论。
- 拿 `sample`（演示样例）当实验数据或对外报告依据。

## 一分钟上手

在**仓库根目录**运行（`project/tools/nmsctl.py` 路径稳定）；也可 `cd project` 后用 `tools/nmsctl.py`，但本文示例统一写仓库根路径。
- Windows 本机：`py -3.14 project/tools/nmsctl.py health`
- Linux / 虚拟环境：`python3 project/tools/nmsctl.py health`

| 变量 | 默认 | 说明 |
|---|---|---|
| `NMS_URL` | `http://127.0.0.1:8011` | 仅填写 HTTP 或 HTTPS 服务根地址和可选端口。含用户名、密码、路径或查询的地址会在请求前被拒绝。数据来源以 `data_source` 为准 |
| `NMS_TIMEOUT` | `10` | 秒，1–120；单次可用 `--timeout N` 覆盖 |

三条硬规则：(1) CLI 不读取、不打印、不保存管理令牌，不接受 `--token`（传了按用法错误退出 2）；(2) 先 `health` / `overview`，再下钻，不要一上来拉全表；(3) 默认输出 JSON 信封，大结果先 `--out` 落盘再分析。

常用全局参数：`--json`（默认）、`--table`（人读）、`--format csv`、`--out PATH`、`--limit N`（普通分页默认 50，最大 500，`evidence` 最大 100）、`--offset N`、`--timeout N`、`--verbose`（URL/耗时/HTTP 状态写 stderr）、`--help`（每个命令显示 GUI 位置）。时间窗用 `--since 30m|24h|7d` 或成对的 `--from`/`--to`（ISO 8601 带时区，缺一个退出 2）；服务端按 `[from,to)` 过滤。

命令总览（按功能域分组；命令名与 `--help` / `schema` 一致，参数细节以 `--help` 为准；分页和时间窗支持情况见各命令的帮助）：
- **基础**：`health`、`overview`、`openapi --out`、`schema`、`skill`
- **配置管理**：`devices`、`interfaces`、`addresses`（`--latest` / `--discovery`）、`discoveries`、`routes`、`topology`、`snapshots`、`config-diff --before/--after`
- **故障管理**：`events`（`--state active|recovered`、`--evidence-limit`）、`event ID`、`evidence EVENT_ID`、`diagnostics`、`ping-samples`、`interface-status-samples`
- **性能与计费**：`metrics`（`--kind interface_rate`）、`counter-samples`、`traffic`（`--direction in|out|both`）、`export traffic`、`traffic-pairs`、`traffic-matrix`、`export traffic-pairs`、`tasks`、`task ID`
- **安全管理**：`risks`（`--state open|acknowledged|resolved`）、`risk ID`、`service-changes`、`policy`、`scan-status`、`scan-windows`（`--source-scope`、`--matched`/`--unmatched`）、`baselines`、`service-checks`
- **运行**：`collector-runs`
- **复合**：`brief --since 24h [--limit N]`（一次给全 health/overview/active_events/open_risks/scan_status/latest_run）

明确不提供：`auth/status`、`settings/write-limits`、任何 POST/DELETE，以及任何“执行采集/确认/探测/测速/保存基线”的入口。
## 术语与 GUI 对照

描述操作时使用下表**逐字**的 GUI 位置，不要写“安全页那个表”。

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
| 计费管理 → 流量矩阵或模拟账单的用量 | 方向统计 | `traffic-matrix` |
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

> 补充：`project/接口与数据合同.md` 的来源表还含 `document`（课程文档候选清单，不是采样）；CLI 原样输出，不能当实测。

## 工作流

每个工作流按 **目的 → 命令 → 关键字段 → 输出 → 不能下什么结论** 写；结论统一用“观察 / 证据 / 不确定性 / 建议”四段。

### 1. 健康与新鲜度巡检

**目的**：判断服务可读、数据是否新鲜、有哪些待处理项；不判断设备或业务是否一切正常。
**命令**：
```bash
nmsctl health
nmsctl overview
nmsctl collector-runs --limit 1
nmsctl brief --since 24h
```
**关键字段**：`live_enabled`、`database`、`version`；`latest_collector_run.finished_at`、`data_source`、`generated_at`、`retrieved_at`；`counts.active_events`、`counts.unresolved_risks`、`counts.open_risks`；`brief.sections` 与 `brief.warnings`。
**输出**：JSON 信封（`ok/command/url/request_id/data_source/generated_at/retrieved_at/data/error`）；`brief` 另有 `window`、`sections`、`warnings`。
**不能下什么结论**
- `active_events=0` 只说明当前没有活跃告警记录，不能证明设备或网络一切顺畅；告警规则只覆盖已配置检测项。
- 最近采集时间较旧只说明采样较早，不能据此判断设备离线。
- 采集轮次 `succeeded` 只说明该轮过程完成，不表示所有设备都已可用；逐设备结果看 `collector-runs`。
- `brief.warnings` 非空说明有部分查询失败。失败段显示为 `null`。六项请求全部失败时，错误写到标准输出，退出码为 7，已有的 `--out` 文件保持原样。
- `sample` 是构造样例，`configured` 是配置值，`document` 是文档候选清单。
- `unresolved_risks` 是 open + acknowledged 的合计，不等于两段都“未看过”。

### 2. 故障定位

**目的**：核对某条告警的证据链、查询状态与诊断建议；区分“没有记录/没有样本”与“测到了某个值”。
**命令**：
```bash
nmsctl brief --since 24h
nmsctl events --state active --since 24h --limit 20
nmsctl event 12 --evidence-limit 3
nmsctl evidence 12 --limit 50
nmsctl diagnostics --device host-1
nmsctl ping-samples --device host-1 --since 7d
nmsctl interface-status-samples --interface host-1:2 --since 7d
```
**关键字段**：`state`（`active`/`recovered`）、`acknowledged_at`、`evidence_count`、`evidence_truncated`、`sample_available`、`query_status`、`invalid_reason`、`sampled_at`、`data_source`；`impact_note`、`interface_context`（当前接口名与采样时间，不证明事件发生时的名称）；`diagnostics` 的证据、关联接口、陈旧标志与排查建议。
**输出**：告警列表/详情信封；`event` 默认预览 3 个证据编号，`event` 和 `events` 的 `--evidence-limit` 取值为 0 到 50。`evidence` 每页最多取 100 条样本。`diagnostics` 只列本轮取得样本的设备。
**不能下什么结论**
- `sample_available=false` 表示原始样本缺失，不是“测量结果为 0”。
- `query_status` 不是 `ok` 时结果未知，不能写成设备宕机、接口关闭或丢包 100%。
- ping 丢包只是端到端样本的观测值，不能直接等同于链路中断。
- 确认（`acknowledged_at` 非空）不改变 `active/recovered`，也不表示问题已经解决。
- 诊断建议是依据现有样本的分类建议，不是已确认的根因。
- “其余设备未取得诊断样本”不代表设备可用；时间窗外的结论不能由窗口内数据外推。

### 3. 安全线索研判

**目的**：整理风险线索、扫描窗口与服务变化；只写“疑似线索”，不写攻击、漏洞或入侵结论。
**命令**：
```bash
nmsctl risks --state open --limit 20
nmsctl risk 5
nmsctl policy
nmsctl scan-status
nmsctl scan-windows --matched --limit 20
nmsctl service-changes --since 7d
nmsctl baselines
nmsctl service-checks --device host-1
```
**关键字段**：`state`、`risk_level`（只有 `warning`）、`evidence`、`acknowledged_at`、`events[].actor`（技术写入方，不是已验证的操作人身份）；`source_scope`（仅相对配置内部网段）、`ports`、`coverage`、`limitations`；`scan-status` 的 `effective_state=stale`、心跳、缺口；`service-changes` 的 `change_type`（`first_observed/opened/closed/unavailable`）、`from_state`、`observed_at`。
**输出**：风险列表/详情信封；`risk` 复合详情含 `evidence`、`events`、`related_evidence`；策略、监听状态、窗口、基线、检查记录各自独立。
**不能下什么结论**
- 风险记录只是观测线索，不表示已验证存在漏洞，也不表示发生入侵；证据只记录命中标志与观测范围。
- `source_scope=external` 只表示配置内部网段之外，不等于攻击者身份；来源 IP 可能被伪造。
- 端口启发式不确认实际协议或 CVE；`first_observed` 不等于发现未登记的新服务。
- `acknowledged`（已确认）只表示已看过线索，不表示问题已处理完；`resolved`（已解除）只表示规则不再命中或状态恢复。
- 监听不在线、心跳陈旧或 `stale` 时，不能判断没有扫描。
- 只覆盖已配置监听地址的入站 TCP SYN；不覆盖 UDP、无 SYN 的扫描、分布式扫描和整个实验网；固定窗口边界可能漏检。

### 4. 配置漂移核查

**目的**：核对配置快照与两个快照之间的差异，整理“配置漂移”线索（对应 GUI“配置管理 → 拓扑与快照 → 配置快照比较”）；只描述快照记录的差异，不判断配置对错或设备当前状态。
**命令**：
```bash
nmsctl snapshots --device router-1 --limit 20
nmsctl config-diff --before 3 --after 5
```
**关键字段**：`changes`、`data_source`、`incomplete_sections`，以及每行采样时间。
**输出**：快照列表信封与 `config-diff` 比较信封；快照时间与当前时间分开引用。
**不能下什么结论**
- `incomplete_sections` 表示比较时一侧缺失，缺失不等于删除。
- 差异只反映所比较的两个快照，不外推到其他时间或其他设备。
- `document`/`configured` 来源不能当设备现状；快照时间较早时不能描述当前配置。

### 5. 性能与计费缺口

**目的**：核对速率/流量的有效性、覆盖缺口与归属，不把无效采样连成趋势。
**命令**：
```bash
nmsctl metrics --interface host-1:2 --kind interface_rate --since 24h
nmsctl counter-samples --interface host-1:2 --since 24h
nmsctl traffic --interface host-1:2 --from 2026-12-01T00:00:00+08:00 --to 2026-12-01T01:00:00+08:00 --direction both
nmsctl export traffic --interface host-1:2 --from 2026-12-01T00:00:00+08:00 --to 2026-12-01T01:00:00+08:00 --out traffic.csv
nmsctl traffic-matrix --kind links --since 1h
nmsctl traffic-matrix --kind interfaces --since 24h --timeout 65
nmsctl traffic-pairs --from 2026-12-01T00:00:00+08:00 --to 2026-12-01T01:00:00+08:00
nmsctl tasks --limit 20
```
**关键字段**：`valid`、`invalid_reason`；`coverage_pct`、`complete`；`attribution`（`mapping_status`、`exact_host_pair`，超过 5 分钟为 stale）；字节字段（`in_bytes`/`out_bytes`/`received_bytes`）是十进制**字符串**；`traffic-pairs` 的 `scope=successful_iperf3_tasks_only`、`network_total_available=false`。
**输出**：统计 JSON；`export ...` 输出服务端 CSV 文本（用 `--out` 保存）；`tasks` 是任务列表。
**不能下什么结论**
- `valid=false` 原因各异（首次样本、计数器复位/回绕、来源改变、间隔过长、查询失败等），不能统一写成 0 bit/s。
- `coverage_pct<100` 或 `complete=false` 时不能声称流量完整或覆盖整个窗口；边界不外推。
- `traffic-matrix` 的 `links` 按相邻 /30 链路发送端出方向计，`peer_bytes` 仅供核对。共享网段跳过。用 `flows` 查看授权记录，`configured=false` 说明尚未接入。用 `interfaces` 查看接口计数，用 `tests` 查看成功的测速。四种口径分开报告，不能相加。模拟单价、额度和本机 CSV 不会进入服务端。
- `traffic-pairs` 只是成功 iperf3 任务的测试传输量，不是全网业务流量。
- 映射 stale、`mapping_status` 非精确或窗口内归属变化时，不能把流量精确归到某个主机/子网对。
- 单位：累计/差分/汇总为 byte，速率为 bit/s，RTT 为 ms，百分比 0–100；大整数用字符串，不要转浮点做精确加减。
- GUI 按北京时间（UTC+8）显示，API/CLI 为 UTC（`Z`）；引用时间必须写明口径。

## 数据可信规则

写结论必须区分 **观察 / 证据 / 不确定性 / 建议**，例如：

> 观察：`events --state active` 返回 0 条（时间窗 …Z，`data_source=sample`）。证据：`health` 可读，`latest_collector_run.finished_at=…Z`。不确定性：告警规则只覆盖已配置检测项，窗口内没有新样本。建议：先去 GUI 的【运行与采集 → 执行一轮只读采集】确认数据新鲜度，再决定是否查看设备。

硬规则：
1. 引用任何数字都要带 `data_source` 与时间窗；没有来源的数字不写。
2. `sample` 必须写成构造样例/演示数据，不能写成实测；`live` 也可能是超时/失败结果，要再看 `query_status`。
3. `active_events=0` 不代表设备或网络一切正常；“没有告警”不等于“没有问题”。
4. 没有样本不等于正常；`null`、`query_status` 非 ok、`invalid_reason` 都表示未知或无效，不能补 0。
5. `acknowledged`（已确认）表示已看过，不表示问题已解决；`resolved` 也不表示缺陷已经消除。
6. 风险记录不表示已验证漏洞，也不表示入侵或攻击者身份；只写“疑似线索”。
7. `unresolved_risks` = open + acknowledged；不要与 `open_risks` 混用。
8. 风险等级只有 `warning`，不要编造 high/critical。
9. 计时：GUI 北京时间（UTC+8），API/CLI 为 UTC（`Z`）；过滤区间 `[from,to)`，`from`/`to` 成对且带时区。
10. 单位：流量/计数为 byte，速率为 bit/s，RTT 为 ms，百分比 0–100；大整数是十进制字符串，不要转浮点做精确加减。
11. 采集轮次 `succeeded` 不等于全部设备可用；`partial`/`failed` 要逐设备看结果。
12. 页面“刷新数据/刷新时间”不是设备采样时间；以 `sampled_at` / `generated_at` / `retrieved_at` 为准。

## 只读边界（写操作去 GUI）

本 CLI 在结构上只读：命令表只有 GET，传输层断言 `method == "GET"`，请求头不含 `Authorization`/`X-Admin-Token`/Cookie，也不跟随跨主机重定向（发生则退出 7）。需要以下写操作时，**提示用户去 GUI**，不要编造命令行写操作：

| 需要做的事 | 去 GUI 的位置 |
|---|---|
| 确认告警（不改变活跃/恢复状态） | 【故障管理 → 告警、确认与恢复】的“查看详情” |
| 确认风险（只表示已看过） | 【安全管理 → 风险记录】或风险详情 |
| 保存/删除服务基线、单端口检查 | 【安全管理 → 主动端口检查与服务基线】 |
| 发起/取消 iperf3 测试 | 【性能管理 → 受控 iperf3 测试】 |
| 执行一轮采集 | 【运行与采集 → 执行一轮只读采集】 |
| 修改限流、填写管理令牌 | 【运行与采集 → 写操作限流 / 管理令牌】 |

注意：GUI 按钮“执行一轮只读采集”名字含“只读”，但它会创建采集轮次，属于写操作，CLI 不提供；确认与恢复分别记录，确认不会使告警恢复。

## 输出与文件处理

默认 JSON 信封（`--json` 是稳定的机器接口）：

```json
{"ok":true,"command":"events","url":"http://127.0.0.1:8011/api/v1/events?limit=5","request_id":"服务端返回的 request_id","data_source":"sample","generated_at":"2026-12-08T10:00:00Z","retrieved_at":"2026-12-08T10:00:01Z","data":{"items":[],"total":0,"limit":5,"offset":0,"has_more":false},"error":null}
```

失败时 `ok=false`，`error` 含 `kind/status/message/retryable/retry_after`；`data` 原样保留服务端字段，不裁剪、不补 0、不改名。`--table` 仅供人读，不要用于解析。

写文件与导出：
```bash
nmsctl events --since 24h --out events.json
nmsctl events --since 24h --format csv --out events.csv
nmsctl risks --state open --limit 20 --out risks.json
nmsctl export traffic-pairs --from ... --to ... --out pairs.csv
```

- 查询成功时，`--out PATH` 按选定格式保存，标准输出只打印一行文件路径和字节数等信息。默认格式为完整的 JSON 信封。使用 `--table` 时，单个对象按字段和值展示，列表按记录展示。
- 对列表使用 `--format csv`，标准输出或文件中只含 CSV 行。来源等信息写到标准错误。嵌套对象会压成一行 JSON，以 `= + - @` 开头的单元格会加前导 `'`。默认无 BOM，需要在 Excel 中打开时可加 `--bom`。
- `export traffic` 和 `export traffic-pairs` 直接保存服务端 CSV，保留原有换行，无需再加 `--format csv`。
- `openapi` 取服务端结构，`schema` 取本地命令表（`read_only: true`），`skill` 打印本文件。每个命令的 `--help` 都给出网页中的对应位置。

分页统一为 `items/total/limit/offset/has_more`（`has_more = offset + len(items) < total`）；`has_more` 不自动翻页，也不提供 `--all`，全量请循环 `--offset` 到 `has_more=false` 或出错，并处理中途失败（不要跳过失败段当全量）。

给后续 agent 的最小交接：命令与时间窗、`data_source`、`request_id`、文件绝对路径；注明哪些字段缺失（`null`/`query_status`/`invalid_reason`）以及不能下什么结论。

**不能下什么结论**（落盘/导出场景）
- 用 `--out` 时请检查退出码和 `ok`。如果查询失败，目标路径上可能仍然是上一次生成的文件。
- CSV 不含信封的 `data_source`/`request_id`，不能当完整证据链。
- 没看到 `has_more=false` 不能声称已经拿全。
- 不要手抄几十行 JSON 进对话，也不要为“整齐”改写字段名或补 0；临时文件放系统临时目录，不留在仓库工作区。

## 退出码

| 码 | 含义 | 典型来源 | 建议 |
|---|---|---|---|
| 0 | 成功 | 2xx | 继续；`brief` 部分段失败也是 0，但要读 `warnings` |
| 1 | 内部/解析错误 | JSON 解析失败、5xx、未知异常 | 记录 `request_id` 与 URL，查服务日志；不要当业务结论 |
| 2 | 用法/参数错误 | 参数缺失、时间格式错、400/422、传了 `--token` | 看 `--help`；`from`/`to` 成对且带时区；不要盲试参数 |
| 3 | 未授权 | 401/403（本 CLI 正常不应出现） | 说明请求可能被网关/代理改写；不要伪造令牌 |
| 4 | 不存在 | 404 | 先列表确认 ID，不要猜编号 |
| 5 | 冲突 | 409 | 只读 CLI 正常不应出现；记录现场后停手 |
| 6 | 被限流 | 429（读 `Retry-After`） | 按 `retry_after` 等待后重试一次；只读 CLI 少见，常来自中间层 |
| 7 | 服务不可用/未启用 | 503、连接拒绝、超时、DNS 失败、跨主机重定向 | 先 `health`；检查 `NMS_URL`、服务是否启动、超时是否过小 |

重试规则：只有 `error.retryable=true` 才重试（网络类超时/连接失败为 true，404/422/401 为 false）；`retry_after` 有值按秒等待，没有就短退避（如 1s、2s），最多 2 次，仍失败把错误写进结论。不要对 2xx 之外无脑循环，4xx（429 除外）不要重试，不要为“凑齐数据”反复重拉全表；重试的是幂等 GET，无业务副作用，但要记录每次失败的命令与 `request_id`。

## 示例

```powershell
# Windows：仓库根目录；先起 demo（另开终端：cd project; .\.venv\Scripts\python.exe run.py --port 8011）
# Linux 把 py -3.14 换成 python3，$env:TEMP 换成 /tmp
py -3.14 project/tools/nmsctl.py health
py -3.14 project/tools/nmsctl.py brief --since 24h
py -3.14 project/tools/nmsctl.py risks --state open --limit 5
py -3.14 project/tools/nmsctl.py risk 1
py -3.14 project/tools/nmsctl.py events --since 7d --format csv --out $env:TEMP\events.csv
py -3.14 project/tools/nmsctl.py export traffic --interface host-1:2 --from 2026-12-01T00:00:00+08:00 --to 2026-12-01T01:00:00+08:00 --out $env:TEMP\traffic.csv
py -3.14 project/tools/nmsctl.py export traffic-pairs --from 2026-12-01T00:00:00+08:00 --to 2026-12-01T01:00:00+08:00 --out $env:TEMP\pairs.csv
py -3.14 project/tools/nmsctl.py skill
```

示例中的接口、编号与时间只是占位：先用 `devices` / `events` / `risks` 确认真实 ID 再复制。demo 下通常 `data_source=sample`，只能当构造样例。
