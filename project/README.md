# 实验网络管理系统

**0.13.4 · 月费比较与数据核对**　在“计费 → 接口流量”选取样本时段，点击“统计流量”。分别核对实测、计数恢复和样本补估三项用量。可在同一账月比较[五种月费方案](docs/流量矩阵与模拟账单.md#月度套餐比较与预算预测)。

性能页可查[接口参考带宽](docs/接口参考带宽.md)、[自适应速率偏离](docs/自适应速率偏离.md)和[六方向测速证据](docs/测速间隔与证据.md)。计费页可查[长间隔与设备覆盖率](docs/计数恢复与覆盖率.md)。

**0.13.1**　[测速与接口核对](docs/测速与接口核对.md)　打开「性能 → 网络测速」，在「测速方向覆盖」中找到对应方向，点击「核对数据」查看最近成功任务的收发字节、采样窗口和原始计数。查看记录或导出数据不会启动测速。

2026-12-28，DEV 上的 R1、R6、R9 完成了三对主机的双向测试，六个方向均通过。每次限速 2 Mbit/s，持续 1 秒。结果说明当次受控传输成功，无法据此推算链路最大容量或全部业务流量。实网原始记录、部署备份与授权凭据在仓库外保管。

**0.13.0**　[关联诊断、拓扑回放与助手复盘](docs/关联诊断与拓扑回放_0.13.0.md)　从「故障 → 监控可靠性」查看共同路径候选，从「故障 → 故障回放」选择历史时段。

**0.12.0**　[流量矩阵与模拟账单](docs/流量矩阵与模拟账单.md)　进入「计费 → 流量矩阵」，选择「网管通信 · SNMP」查看 DEV 与登记设备的双向字节和盘点轮次。

**0.11.0**　[监控可靠性与离线复验](docs/监控可靠性与离线复验.md)　进入「故障 → 监控可靠性」查看独立 Ping、设备盘点、共同路径线索和恢复用时。

**0.10.0 新功能**　[智能处置与六类告警](docs/智能处置与独立告警_0.10.0.md) · [NetFlow 与 IPFIX 流量回放](docs/流量归档与复验_0.10.0.md)

0.9.0 新增[网元流量矩阵与模拟账单](docs/流量矩阵与模拟账单.md)。历史分析、故障回放、计费排行、系统健康和模型费用见[历史分析与回放](docs/历史分析与回放.md)。

FastAPI + SQLite + 原生网页实现故障、配置、性能、计费和安全五项管理功能。前端无需 Node.js 构建。

- [组员开发与访问指南](docs/组员访问.md)
- [作业要求](docs/课程设计要求.md)
- [课程要求与当前交付逐项对照](docs/课程要求逐项对照.md)
- [接口断链、服务风险和被动监测的离线复验](docs/智能处置与独立告警_0.10.0.md#四复验命令)
- [故障恢复、配置快照与逻辑拓扑验收](docs/故障恢复与配置拓扑验收.md) · DEV 0.8.3 现场记录、受控断连与离线回放
- [图文使用教程（含实际页面截图）](docs/图文使用教程.md) · [独立 HTML](docs/图文使用教程.html) · [PDF](docs/图文使用教程.pdf)
- [五项功能使用说明](docs/使用说明.md)
- [被动扫描监测：检测规则、覆盖范围与部署](docs/被动扫描监测.md)
- [新增探测、诊断与流量归属的操作和验收](docs/差距补齐与验收说明.md)
- [架构、代码模块和当前限制](docs/架构与模块说明.md)
- [实验环境与配置](docs/实验环境配置.md)
- [API 和数据合同](接口与数据合同.md)
- [Agent 只读 CLI 与技能文档](skills/nms/SKILL.md)
- [Linux 离线部署](deploy/README.md)

## 版本与功能

**当前版本 0.13.4，数据库结构为 v5。** 连接真实网页后可从 `/api/v1/health` 核对版本号与实时采集开关。见[历史升级验收](docs/课程要求逐项对照.md#dev-历史实测)。需要练习写操作时可按下文启动本机 local。11 月 17 日的 [DEV 验收记录](docs/机器状态拓扑.md) 对应 0.5.0 / v4。

### 本版功能

- [网管助手](docs/网管助手.md)支持 OpenAI 官方 Responses API、DeepSeek Flash 1017 和 1214。提问后实时显示查询阶段和已用时间，支持逐段阅读、停止等待和回看处理记录。确认告警或风险需要管理员核对后点击确认。
- 0.7.4 支持[让助手打开页面](docs/网管助手.md#让助手打开页面)。例如发送“打开 DEV 时延与丢包”可在当前页面选中 DEV，发送“流量在哪里看”可查看不同统计方式的入口。
- 0.7.3 支持通过助手[准备限速测速或重新采集](docs/网管助手.md#测速与重新采集)。服务端核对功能开关和允许的主机，生成操作卡片时不调用模型或提交任务。管理员确认后，网页使用原有管理接口，保留授权、限流和任务互斥。可查看测速状态、请求取消，或[按编号解读实际结果](接口与数据合同.md#站内操作与结果解读)。
- 在十类只读摘要之外，0.7.2 可按编号、时间或“上一条”[核对 Ping、接口速率、计数器与接口状态样本](docs/网管助手.md#核对单条样本)。例如在本地样例中问“查 sample-router:1 最新一条有效速率，追溯原始计数器”。对比多个对象时，模型可从本轮的性能或诊断证据中选择最多两条记录补查。开发者可查看[样本查询约定](接口与数据合同.md#按编号查询样本)。
- 概览按[核对清单](docs/主机发现与身份核对_2026-11-17.md)把 12 条管理登记显示为 R1～R10 与 DEV 共 11 台逻辑机器。十个路由节点可参与采集，原测试角色和历史标识保留。可在[状态图或列表](docs/机器状态拓扑.md)搜索机器、查看连线依据、缩放和突出异常。手机默认显示列表。绿、黄、红、灰节点分别表示近期在线、实验接口持续异常、从 DEV 持续不可达和证据不足。
- 概览展示已证实的故障，待核实的接口事件进入观察记录。安全跟进汇总同类默认 SNMP 配置和探测记录，不影响节点颜色。`overview.recent_unresolved_risks` 取全局记录，独立于安全页的筛选和分页。安全页可按设备、状态和时间筛选风险，查看时间线、服务变化与规则阈值。扫描阈值注明来源，区分运行中传感器、历史上报和默认值。
- 服务基线只支持 TCP。可删除基线，历史检查、服务变化和风险仍保留。服务变化表记录已登记端口的首次观测及后续状态变化。`risk_events` 记录创建、确认和解除，来源 `token`、`local-gateway`、`system` 只供区分技术写入方。
- 概览保留完整的网络状态图。六个功能页拆为 [34 个二级入口](docs/使用说明.md#新版导航与刷新)，可直接打开 `#config/topology` 看逻辑拓扑、`#config/snapshots` 比较快照或 `#performance/iperf` 查看测速。故障页单列缺少诊断样本的设备。手机上二级菜单自动换行，宽表支持横向滑动。
- [性能趋势](docs/使用说明.md#查看性能趋势)默认过滤无效值并显示最新一段。可切换有效时段，或手动指定北京时间查询历史。时延、丢包率和接口速率均保留原始明细。
- “运行与采集”可调整八类写操作的限流。默认每个管理令牌每 60 秒可分别确认 30 次告警、30 次风险，处置确认与演练共 30 次，保存和删除基线共 20 次，探测、测速、手动采集各 6 次，修改限流配置 10 次。超限返回 `429`、`RATE_LIMITED` 和 `Retry-After`。配置存入 SQLite，计数在内存中。限流只统计通过令牌校验的写请求，无法防止无效令牌重试。
- 新增[只读命令行客户端](tools/nmsctl.py)和[调用说明](skills/nms/SKILL.md)，共 40 条只读命令，复用现有 GET，支持单项查询、`brief` 汇总、`risk` 详情和 JSON、CSV 导出。
- 后端设置 CSP、`X-Content-Type-Options`、`Referrer-Policy`、`Permissions-Policy` 与 `X-Frame-Options` 等响应头，客户端支持时可用 gzip。直连后端时带 `?v=0.13.4` 的静态资源可缓存一年，HTML 和 API 使用 `no-store`。本机授权网关转发的响应统一使用 `no-store`。

### 历史更新与截图

2026-11-15 更新（0.4.0 / schema v4）：安全页新增入站 TCP 端口扫描与持续探测监测、来源/目标证据、监听心跳和采集缺口提示。被动监听是独立 Linux 服务，覆盖指定本机地址；不表示全网覆盖，也不确认攻击者身份。操作与验证见上面的被动扫描监测说明；原图文教程截图保留此前版本。

2026-10-20 界面更新：主页改为概览与功能切换，长表分页，地址最新结果与历史分开，支持 30 秒自动刷新、北京时间窗口、本机加密自动授权和独立告警详情。[使用说明](docs/使用说明.md)与[图文教程](docs/图文使用教程.md)（含 HTML/PDF）记录当时的页面，截图不包含此后的全部功能。

2026-10-17 更新：新增接口 IP/掩码采样、带来源的逻辑拓扑、故障诊断依据、接口/子网流量归属、网元对测试传输统计，以及默认 SNMP 访问等风险规则。使用步骤与实测边界见上面的新增功能说明。

## 先选择使用方式

| 目的 | 入口 | 本机是否需要启动项目 |
|---|---|---|
| 练习页面、确认和保存操作 | 下文“测试确认、保存等按钮”，使用 local 模式 | 需要，示例端口 8001 |
| 查看或操作组内已部署的真实 DEV | 下文“方式 A：访问已有 DEV” | 无需再启动，建立 SSH 转发即可 |
| 在能访问实验内网的 Linux 上运行自己的采集后台 | 下文“方式 B：自己启动 live 后台” | 需要，示例端口 8002 |

端口只是访问地址：8000、8001、8002 都不固定代表真实或样例。模式、数据库和网络配置决定数据来源。图文教程第 12 节完整演示真实环境的访问与启动。

## 当前维护电脑：一键打开真实网页

在 Windows 文件资源管理器中双击 `计网管\一键打开网络管理网页.cmd`，或本目录的 [一键打开真实网页.cmd](一键打开真实网页.cmd)。启动器先尝试 IPv6 直连 DEV，直连不可用时再尝试已配置的 WARP 代理。SSH 主机密钥、网页健康和本机授权检查通过后打开 **http://127.0.0.1:8000/**。已有正常连接时直接复用，不重复启动；成功后可以关闭启动窗口。

该入口连接组内已有 DEV，无需在 WSL 另外执行 `python run.py`。重启后再次双击即可。新电脑需要 Windows Python、SSH 客户端、固定主机密钥、课程登录资料，以及可用的 IPv6 直连或 WARP 代理（SOCKS5 端口 40000）。本机专用连接脚本和凭据不随公开仓库发布，也可按下文“方式 A”手动转发。

出错时窗口会保留原因。端口被其他程序占用时先处理占用；本机凭据失效时更新加密凭据。走代理时沿用现有配置，不切换全局网络模式。更多说明见 [一键打开真实网页](docs/使用说明.md#一键打开真实网页)。

## 快速开始

需要 Python 3.10+。以下命令都在本 README 所在的 `project` 目录执行。

已经有 Python 环境时：

```bash
python -m pip install -r requirements.txt
python run.py --port 8001
```

浏览器打开 **http://127.0.0.1:8001/**，终端按 `Ctrl+C` 停止。启动器自动生成 `data/demo-v5.sqlite3` 并装载样例，重复启动不会重复添加数据。默认样例库按数据库结构版本命名；升级后重新生成样例，并保留旧版样例库。省略 `--port` 时程序默认使用 8000；教程统一将本地样例放在 8001，便于同时访问远端系统。

### 建议：使用虚拟环境

Ubuntu / WSL / macOS：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python run.py --port 8001
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py --port 8001
```

Windows 示例直接调用虚拟环境解释器，无需更改 PowerShell 脚本执行策略。Linux 若缺少 venv 支持，可安装发行版对应的 `python3-venv` 包。运行依赖版本保存在 [requirements-runtime.lock](deploy/requirements-runtime.lock)，pip 根据本机平台下载对应 wheel，无需复制其他电脑的 `.vendor`。

## 启动选项

```bash
python run.py --help
python run.py --port 8001
python run.py --mode live --port 8002
```

| 模式 | 数据库 | 行为 |
|---|---|---|
| `demo`（默认） | `data/demo-v5.sqlite3` | 自动装载 `sample` 数据，关闭实时采集、主动测试和管理写操作 |
| `local` | `data/local-test-v5.sqlite3` | 独立样例库；配置令牌后可确认告警、确认风险和保存基线，关闭真实采集与主动测试 |
| `live` | `data/nms.sqlite3` 或 `NMS_DB` | 不装载样例，按本机环境配置启动；默认仍关闭网络采集和主动测试 |

需要指定其他数据库可用 `--db /path/to/file.sqlite3`。两个默认样例库及旧的 `data/demo.sqlite3` 不能用于 live 模式。服务仅监听本机 `127.0.0.1`，固定为单 worker。

默认样例模式即使读到本机 `.env` 中的实时开关，也会关闭实时功能并使用样例库。样例故障、风险和 iperf3 任务均为构造记录，页面会显示来源标记。

### 测试确认、保存等按钮

先按 `Ctrl+C` 停止旧进程。在 WSL / Bash 中运行：

```bash
NMS_API_TOKEN=local-test-only python3 run.py --mode local --port 8001
```

Windows PowerShell：

```powershell
$env:NMS_API_TOKEN = 'local-test-only'
.\.venv\Scripts\python.exe run.py --mode local --port 8001
```

打开 `http://127.0.0.1:8001/`，在“运行 → 采集管理 → 管理令牌”填 `local-test-only`。这是本机测试示例令牌，不用于真实部署。告警确认、风险确认和保存基线可以修改独立测试库；刷新或重启后结果保留。具体检查步骤见[使用说明](docs/使用说明.md#本地交互测试)。

local 模式不会自动执行 ping、SNMP、端口检查或 iperf3，即使本机环境中原先开启了相关开关。上述网络操作仍返回功能关闭提示。

## 页面与 API

- 页面：<http://127.0.0.1:8001/>
- 健康状态：<http://127.0.0.1:8001/api/v1/health>
- 交互 API 文档：<http://127.0.0.1:8001/docs>
- OpenAPI：<http://127.0.0.1:8001/openapi.json>

本地演示先选择 `sample-host-1` 和 `sample-router:1`；快照比较选择 `sample-router`。完整操作和预期结果见[使用说明](docs/使用说明.md)。

## Agent 只读接口（nmsctl）

[`tools/nmsctl.py`](tools/nmsctl.py) 是给 agent 或自动化脚本读取现有 GET 数据的只读命令行客户端，只复用页面已在用的查询接口，不新增服务端接口。demo 模式启动服务后即可使用，无需管理令牌；默认连接 `http://127.0.0.1:8011`（可用 `NMS_URL` 指向其他地址），`NMS_TIMEOUT` 默认 10 秒。以下命令都在 `project` 目录内运行：

```powershell
py -3 tools\nmsctl.py --help
```

```bash
python3 tools/nmsctl.py --help
```

```bash
export NMS_URL=http://127.0.0.1:8001
python3 tools/nmsctl.py health
python3 tools/nmsctl.py brief --since 24h
python3 tools/nmsctl.py export traffic --interface sample-router:1 --from 2026-10-13T17:00:00+08:00 --to 2026-10-13T17:00:11+08:00 --out traffic.csv
```

只读边界由 CLI 结构保证：命令表中没有确认、保存、采集、端口检查、iperf3 测试等写命令，也没有通用 `api` 透传；不提供 MCP、SSE 或审计留痕；不读取、不打印 `NMS_API_TOKEN`。这些写操作仍在网页完成，例如【故障管理 → 告警、确认与恢复】【安全管理 → 服务基线】【运行与采集 → 执行一轮只读采集】。

`NMS_URL` 只填写服务地址和端口，不能包含用户名、密码、路径、查询或片段。`--out` 按所选格式保存，列表命令可加 `--format csv`，需要 UTF-8 BOM 时再加 `--bom`。`brief` 全部查询失败时退出码为 7，已有输出文件保持原样。

输出信封、分页的 `has_more` 与退出码 0–7 等细节见 [Agent 技能说明](skills/nms/SKILL.md)，agent 侧的数据可信口径也在该文。

## 真实环境 live：访问与启动

### 方式 A：访问已有 DEV

本组已有 DEV 后台，由 systemd 运行；组员电脑只需 SSH 和浏览器。

组员请按[组员开发与访问指南](docs/组员访问.md)建立指向 DEV 回环端口 8000 的 SSH 转发。需要自己的课程网络接入和授权 SSH 登录。保持终端运行，打开 **http://127.0.0.1:18000/** 查看拓扑、趋势、告警与风险记录，无需手动启动采集或填写管理令牌。

SSH 不会签发网页令牌。四位组员均使用独立授权管理网页。普通转发在“运行 → 写操作限流”填写本人的 DEV 令牌并点击“刷新”，现有本机授权网关继续自动授权。只开发网页或测试写操作时，使用下面的本机开发入口。

```bash
python tools/start_local_dev.py
```

打开 **http://127.0.0.1:8001/**，在“运行 → 采集管理 → 管理令牌”粘贴终端显示的本次开发令牌。停止服务再启动会换新令牌。该入口只修改本机样例库。

关闭 SSH 转发只会中断本机访问，DEV 后台和数据仍保留。打开网页只是在读取已有记录；`poll_interval_s=0` 时需手动采集。速率需要有效的相邻计数样本，久未采集后的第一轮可能无效，后续连续样本才可计算。

### 方式 B：自己启动 live 后台

此方式要求**运行 Python 的那台 Linux / WSL / DEV 本身能访问课程内网**，具备 `ping`，并能通过 SNMP 读取登记设备。普通电脑仅有一个网页 SSH 转发时，不会自动获得到课程 `192.168.x.x` 的采集通路；这种情况使用方式 A。

在 `project` 目录、已安装依赖的环境中准备配置，保留已有 `.env`：

```bash
test -e .env || cp .env.example .env
```

用编辑器打开 `.env`，写入或合并以下配置。本组目前已实测 `public` 可读取基础信息和接口、路由表；它是否为课程正式指定凭据仍待确认：

```dotenv
NMS_ENABLE_LIVE=1
NMS_SNMP_COMMUNITY=public
NMS_POLL_INTERVAL=0
NMS_ENABLE_SERVICE_PROBE=0
NMS_ENABLE_IPERF3=0
```

在终端执行下面命令：保留 `.env` 已有的管理令牌；尚未设置时生成并保存随机值。将终端显示的值填入自己新启动的网页，这不会改变已有 DEV 的令牌：

```bash
python3 - <<'PY'
from dotenv import dotenv_values, set_key
from secrets import token_urlsafe

token = dotenv_values('.env').get('NMS_API_TOKEN') or token_urlsafe(32)
set_key('.env', 'NMS_API_TOKEN', token)
print('本后台管理令牌：', token)
PY
```

启动独立实验库；WSL 下将数据库放在 Linux 用户目录，便于后续迁移时创建私有备份：

```bash
NMS_DB="$HOME/.local/share/nms-team2/live.sqlite3" \
  python3 run.py --mode live --port 8002
```

打开 **http://127.0.0.1:8002/**，检查状态：

```bash
curl --noproxy '*' --fail http://127.0.0.1:8002/api/v1/health
```

预期 `database=ok`、`live_enabled=true`、`snmp_configured=true`。然后填管理令牌并手动采集。全新实验库以课程文档与核对清单初始化登记，实际接口和历史要等采集成功后才出现。

启动器读取 `project/.env`，已有终端环境变量优先，`--db` 优先于 `NMS_DB`；切换到 live 不会自动开启所有功能，也不会把样例库转换成真实测量。

### DEV 后台的启动与配置位置

已有 systemd 部署在 DEV 上执行以下命令；这些命令不在本机样例终端执行：

```bash
sudo systemctl status --no-pager nms-team2
sudo systemctl start nms-team2
```

DEV 维护者修改 `/etc/nms-team2/nms.env` 后，执行 `sudo systemctl restart nms-team2`。该服务读取这个受控配置文件，数据库为 `/var/lib/nms-team2/nms.sqlite3`；本机 `project/.env` 的修改不会影响它。全新 DEV 安装与更新见[部署说明](deploy/README.md)。

**取得已有 DEV 的管理令牌：**维护者登录 DEV 后，可只读查看配置：

```bash
sudo less /etc/nms-team2/nms.env
```

查找 `NMS_API_TOKEN=`，只复制等号后面的值（不包含包裹值的引号），填入网页“管理令牌”，按 `q` 退出查看。查看现有值无需重启服务；浏览数据和本地开发无需获取该令牌。仓库模板不含实际值，`local-test-only` 仅适用于前文的本地练习。

**本机加密自动授权**使用 Windows DPAPI 将凭据保存在 `%LOCALAPPDATA%\NMS-Team2\admin-token.dpapi`，由当前 Windows 账户保护。配套脚本可在缺少可用密文时，借助已有课程资料验证并初始化授权。顶部显示“本机管理员已连接”时，主页和详情页均无需填写令牌。

`deploy/local_gateway.py` 只对允许的管理路径附加令牌，浏览器不会收到真实令牌。新版网关支持受保护的 GET 授权校验和限流配置读取、POST 管理操作、PUT 限流配置和 DELETE 服务基线。访问这些路径需由页面发送 `X-NMS-Local-Auth: 1`，写请求还须带同源 `Origin`。后端仍会校验管理令牌。使用新版功能需要网关和 DEV 后端都支持对应接口。

重启电脑后重新双击一键入口。其他电脑需各自初始化本机凭据，也可沿用上面的手动授权。若 DEV 令牌变更，更新本机密文后重新启动连接。实现与边界见[部署说明](deploy/README.md#本机加密自动授权)。

### 真实环境中的功能边界

| 功能 | 条件 |
|---|---|
| SNMP 接口/路由、计数、速率、流量报表 | live 开启、正确 community、内网可达、足够的有效采样 |
| DEV 到主机的 ping 延迟与丢包 | live 开启、DEV 能执行 ping 并到达登记主机 |
| 确认告警、确认风险、保存或删除基线、读取或修改限流配置 | 正确管理令牌和支持该操作的后端版本 |
| 指定端口检查 | live 与 `NMS_ENABLE_SERVICE_PROBE=1`、已配置目标端口基线 |
| 网页 iperf3 | live 与 `NMS_ENABLE_IPERF3=1`，以及服务账户到两端的专用 SSH 认证、固定主机密钥和工具 |

DEV 的 NMS 服务账户负责连接测速端点。2026-12-28 已核对 host-1（R1）、host-2（R6）、host-3（R9）的专用授权。组员连接 DEV 后即可查看历史记录，发起实测另需网页管理员权限。服务账户的授权不授予个人终端登录权限。

历史记录保留当时的配置。2026-10-17 已完成两端受限认证及网页真实测试：host-1→host-2 接收约 9.94 Mbit/s；当时的 DEV 仅为前两台启用 iperf3，host-3 未配置专用授权。实际任务、拓扑与统计截图见[新增功能说明](docs/差距补齐与验收说明.md)。配置项和排障细节见[实验环境配置](docs/实验环境配置.md)。

## 开发验证

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Python 测试包含 Linux 部署脚本的验证，完整套件在 Linux/WSL 中运行。安装 Node.js 的开发环境还可运行前端交互检查：

```bash
node --check app/web/app.js
node --check app/web/views.js
node tests/web_dom_smoke.js
node tests/views_nav_smoke.js
node --check app/web/topology.js
node tests/topology_dom_smoke.js
node --check app/web/alert-detail.js
node tests/alert_detail_dom_smoke.js
node tests/auth_dom_smoke.js
node tests/request_timeout_smoke.js
node tests/assistant_dom_smoke.js
node tests/accounting_smoke.js
node tests/iperf_evidence_smoke.js
```

`views_nav_smoke.js` 用最小 DOM 桩加载 `views.js`，覆盖七个一级页面、34 个二级入口、未知地址回退和表单保留。
`web_dom_smoke.js` 覆盖各分区渲染、写操作与限流配置保存。两者都不依赖浏览器。

## 目录

```text
project/
├── run.py                  # 默认装载样例的启动器
├── requirements.txt        # 安装锁定的运行依赖
├── requirements-dev.txt    # 开发与测试依赖
├── .env.example            # 无凭据的配置模板
├── app/
│   ├── main.py             # FastAPI 和静态资源
│   ├── demo.py             # 样例生成
│   ├── service.py          # SNMP / ping 采集调度
│   ├── core/               # SQLite 与配置
│   ├── collectors/         # SNMP 与 ping
│   ├── modules/            # 五项管理逻辑
│   └── web/                # 页面、样式与交互
├── tests/                  # 业务、接口、部署和启动器测试
├── docs/                   # 作业要求、使用与架构说明
└── deploy/                 # Linux 打包、部署和回退
```

数据目录 `data/` 首次运行时自动创建。数据库、缓存、虚拟环境和 `.env` 不进入 Git。当前 schema 为 **v5**，迁移路径为 v1→v2→v3→v4→v5（v3 加地址与拓扑表，v4 加扫描监听表，v5 加服务协议字段、服务变化表和风险状态事件表），迁移前自动备份旧库；旧样例保留，新样例使用 `demo-v5.sqlite3`。真实旧库迁移仍要求私有 Linux 备份权限。流量统计包含接口方向总量和独立的 iperf3 网元对测试传输量，全部业务的任意主机对归属仍需额外流记录；详见[架构说明](docs/架构与模块说明.md)。
