# 实验网络管理系统

FastAPI + SQLite + 原生网页实现故障、配置、性能、计费和安全五项管理功能。前端无需 Node.js 构建。

- [作业要求](docs/课程设计要求.md)
- [课程要求与当前交付逐项对照](docs/课程要求逐项对照.md)
- [图文使用教程（含实际页面截图）](docs/图文使用教程.md) · [独立 HTML](docs/图文使用教程.html) · [PDF](docs/图文使用教程.pdf)
- [五项功能使用说明](docs/使用说明.md)
- [被动扫描监测：检测规则、覆盖范围与部署](docs/被动扫描监测.md)
- [新增探测、诊断与流量归属的操作和验收](docs/差距补齐与验收说明.md)
- [架构、代码模块和当前限制](docs/架构与模块说明.md)
- [实验环境与配置](docs/实验环境配置.md)
- [API 和数据合同](接口与数据合同.md)
- [Agent 只读 CLI 与技能文档](skills/nms/SKILL.md)
- [Linux 离线部署](deploy/README.md)

## 先选择使用方式

2026-12-15 更新（0.6.0，新增只读 agent 接口；schema 仍 v5）：新增 `tools/nmsctl.py` 与 `skills/nms/SKILL.md`，提供 37 条只读命令、`brief`/`risk` 复合查询与 JSON/CSV 输出；只复用现有 GET，不新增服务端接口，不读取管理令牌，也不提供确认、保存、采集、探测或 iperf3 写命令。确认、保存、采集、测速仍在网页完成。新增 `tests/test_nmsctl.py` 16 项用例，Python 基线合计 148 项。

2026-12-08 更新（0.6.0，写接口限流；schema 仍 v5）：管理令牌校验之后，七类写请求（告警确认、风险确认、基线保存/删除、端口探测、iperf3、采集、限流配置）按“范围 + 令牌”做滑动窗口计数，默认分别为每分钟 30、30、20、6、6、6、10 次，可逐类启用并调整次数与窗口；超限返回 `429`、`error.code=RATE_LIMITED` 和 `Retry-After`。配置保存在数据库 `metadata`，运维页新增“写操作限流”卡片，计数在内存、重启或更换令牌后清零。`?v=` 与 `/api/v1/health` 的版本同步抬到 0.6.0，新增 `tests/test_write_limits.py` 并在 DOM 冒烟里覆盖配置保存。限流只降低误操作与暴力重试的影响，不证明令牌本身安全，也不替代网络层访问控制。

2026-12-08 更新（0.5.1，仅界面与版本号；schema 仍 v5）：配置页拆成“设备 / 接口地址 / 发现 / 路由 / 拓扑与快照”六个分区 tab，支持 `#config/<分区>` 深链与刷新保持当前分区；故障页诊断表只列本轮取得诊断样本的设备，没有样本的设备折叠列出并注明“不代表设备正常”；性能页空图不再画空坐标系、卡片缩高；窄屏导航改为单行横向滚动，宽表在容器超宽时给出左右滑动提示。因静态资源 `?v=` 缓存一年，`index.html` / `alert-detail.html` 与 `/api/v1/health` 的版本同步抬到 0.5.1，新增 `tests/views_nav_smoke.js` 锁定分区切换与回退。数据来源与接口口径不变。

2026-11-30 更新（0.5.0 / schema v5）：安全页把风险记录置顶并支持设备/状态/时间筛选，新增“服务变化记录”和“规则与判定口径”卡片；风险创建、确认、解除写入 `risk_events`（写入方只标 `token`/`local-gateway`/`system`，不是实名），风险详情页显示状态时间线；服务基线与检查增加 `protocol` 字段（当前只支持 TCP），并支持删除基线（`DELETE /api/v1/service-baselines/{设备}/{端口}`）；新增只读 `GET /api/v1/security/policy`。服务变化只记录已登记基线端口在两次检查之间的状态变化，不表示发现未登记的新服务。

2026-11-28 更新（界面与响应安全）：所有响应增加 CSP、`X-Content-Type-Options`、`Referrer-Policy`、`Permissions-Policy`、`X-Frame-Options`；静态资源带 `?v=0.4.0` 缓存一年，HTML/API 为 `no-store`，超过 1 KB 的响应启用 gzip。前端改用设计变量、压缩顶栏、表头吸顶与数字右对齐，短时间窗的图表横轴显示到秒；概览页改为仪表盘，同屏显示运行状态、最近 5 条告警与未解除风险，替代原先重复的六个入口卡片。数据来源、扫描覆盖与接口口径不变。

2026-11-15 更新（0.4.0 / schema v4）：安全页新增入站 TCP 端口扫描与持续探测监测、来源/目标证据、监听心跳和采集缺口提示。被动监听是独立 Linux 服务，覆盖指定本机地址；不表示全网覆盖，也不确认攻击者身份。操作与验证见上面的被动扫描监测说明；原图文教程截图保留此前版本。

2026-10-20 界面更新：主页改为概览与功能切换，长表分页，地址最新结果与历史分开，支持 30 秒自动刷新、北京时间窗口、本机加密自动授权和独立告警详情。[使用说明](docs/使用说明.md)与[图文教程](docs/图文使用教程.md)（含 HTML/PDF）已同步。

2026-10-17 更新：新增接口 IP/掩码采样、带来源的逻辑拓扑、故障诊断依据、接口/子网流量归属、网元对测试传输统计，以及默认 SNMP 访问等风险规则。使用步骤与实测边界见上面的新增功能说明。

| 目的 | 入口 | 本机是否需要启动项目 |
|---|---|---|
| 练习页面、确认和保存操作 | 下文“测试确认、保存等按钮”，使用 local 模式 | 需要，示例端口 8001 |
| 查看或操作组内已部署的真实 DEV | 下文“方式 A：访问已有 DEV” | 无需再启动，建立 SSH 转发即可 |
| 在能访问实验内网的 Linux 上运行自己的采集后台 | 下文“方式 B：自己启动 live 后台” | 需要，示例端口 8002 |

端口只是访问地址：8000、8001、8002 都不固定代表真实或样例。模式、数据库和网络配置决定数据来源。图文教程第 12 节完整演示真实环境的访问与启动。

## 当前维护电脑：一键打开真实网页

在 Windows 文件资源管理器中双击 `计网管\一键打开网络管理网页.cmd`，或本目录的 [一键打开真实网页.cmd](一键打开真实网页.cmd)。启动器会连接已配置的 WARP 代理、建立本机 SSH/自动授权通路，验证就绪后打开 **http://127.0.0.1:8000/**。已有正常连接时直接复用，不重复启动；成功后可以关闭启动窗口。

该入口打开组内已有 DEV，后台继续在 DEV 运行；无需在 WSL 另外执行 `python run.py`。重启电脑后再次双击即可。启动器需要本机已有的 WARP 代理模式（端口 40000）、Windows Python/OpenSSH、课程连接资料与当前账户的加密凭据。新克隆仓库的电脑需先按下文“方式 A”完成连接配置。

出错时窗口会保留原因。端口被其他程序占用时先处理占用；本机凭据失效时更新加密凭据。启动器只使用现有代理模式，不切换全局网络模式。更多说明见 [一键打开真实网页](docs/使用说明.md#一键打开真实网页)。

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

打开 `http://127.0.0.1:8001/`，在导航“运行 → 管理令牌”填 `local-test-only`。这是本机测试示例令牌，不用于真实部署。告警确认、风险确认和保存基线可以修改独立测试库；刷新或重启后结果保留。具体检查步骤见[使用说明](docs/使用说明.md#本地交互测试)。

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
py -3.14 tools\nmsctl.py --help
```

```bash
python3 tools/nmsctl.py --help
```

```bash
python3 tools/nmsctl.py health
python3 tools/nmsctl.py brief --since 24h
python3 tools/nmsctl.py export traffic --interface sample-router:1 --from 2026-11-01T00:00:00+08:00 --to 2026-11-01T01:00:00+08:00 --out traffic.csv
```

只读边界由 CLI 结构保证：命令表中没有确认、保存、采集、端口检查、iperf3 测试等写命令，也没有通用 `api` 透传；不提供 MCP、SSE 或审计留痕；不读取、不打印 `NMS_API_TOKEN`。这些写操作仍在网页完成，例如【故障管理 → 告警、确认与恢复】【安全管理 → 服务基线】【运行与采集 → 执行一轮只读采集】。

输出信封、分页的 `has_more` 与退出码 0–7 等细节见 [Agent 技能说明](skills/nms/SKILL.md)，agent 侧的数据可信口径也在该文。

## 真实环境 live：访问与启动

### 方式 A：访问已有 DEV

本组已有 DEV 后台，由 systemd 运行；组员电脑只需 SSH 和浏览器。

| 第 2 组连接信息 | 当前值 |
|---|---|
| DEV SSH 入口 | `240a:a019::100`，TCP/22 |
| SSH 用户 | `root` |
| SSH 密码 | 课程说明中“第 2 组”的登录口令 |
| DEV 内网地址 | `192.168.0.100` |
| DEV 网页监听 | `127.0.0.1:8000` |

1. 使用上表的第二组账号。当前这台电脑已验证的通路经过 Windows WARP SOCKS5 `127.0.0.1:40000`；继续沿用已有代理和固定主机密钥配置。
2. 在本机 WSL / Bash 建立转发。下面已填好本组账号和入口，本机使用 18000，避免占用已有的 8000/8001：

   ```bash
   ssh -N -T -o ExitOnForwardFailure=yes \
     -o ServerAliveInterval=20 \
     -L 127.0.0.1:18000:127.0.0.1:8000 \
     root@240a:a019::100
   ```

   这条命令适用于本机 IPv6 已可达或 SSH 已配置 ProxyCommand 的环境。需要代理时，保留已验证的 ProxyCommand 和固定主机密钥配置；仅在 Windows 打开 WARP 的 SOCKS5 端口，不会让裸 `ssh` 自动使用它。新电脑先打通到上述 DEV 入口的连接，再建立转发。
3. 保持 SSH 终端运行，浏览器打开 **http://127.0.0.1:18000/**。这台电脑原先已有的 8000 转发仍可继续使用，无需重复建立。
4. 在“运行与采集”填写 **DEV 服务的管理令牌**。由蒋天乐提供，或按下文登录 DEV 读取；它与 SSH 登录口令、SNMP community、本地练习令牌分别配置。
5. 点击“执行一轮只读采集”，等本轮结束后再执行下一轮。查看新增运行编号、采样时间和 `live` 来源，然后选择真实主机及接口查看性能和流量。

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

预期 `database=ok`、`live_enabled=true`、`snmp_configured=true`。然后填管理令牌并手动采集。全新实验库最初只有文档候选清单，实际接口和历史要等采集成功后才出现。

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

查找 `NMS_API_TOKEN=`，只复制等号后面的值（不包含包裹值的引号），填入网页“管理令牌”，按 `q` 退出查看。查看现有值无需重启服务；没有读取权限的使用者向维护者取得令牌。仓库模板不含实际值，`local-test-only` 仅适用于前文的本地练习。

**本机加密自动授权：**当前维护者电脑已配置 Windows DPAPI 存储，凭据保存在 `%LOCALAPPDATA%\NMS-Team2\admin-token.dpapi`，由当前 Windows 账户加密保护。运行本机的 `deploy/start_windows_loopback_tunnel.ps1 -UseCoursePassword -Detached` 后，继续访问 `http://127.0.0.1:8000/`；顶部显示“本机管理员已连接”时，主页和详情页均不必填写令牌。

此入口由 `deploy/local_gateway.py` 在本机解密并向固定 DEV 通路附加授权，浏览器只读取授权状态，不接收或持久保存真实令牌。重启电脑后重新打开 WARP 并运行原启动脚本即可。密文不随仓库发布；其他电脑需各自初始化本机凭据，也可沿用上面的手动授权。若 DEV 令牌变更，需更新本机密文后重新启动连接。实现与边界见[部署说明](deploy/README.md#本机加密自动授权)。

### 真实环境中的功能边界

| 功能 | 条件 |
|---|---|
| SNMP 接口/路由、计数、速率、流量报表 | live 开启、正确 community、内网可达、足够的有效采样 |
| DEV 到主机的 ping 延迟与丢包 | live 开启、DEV 能执行 ping 并到达登记主机 |
| 确认告警、确认风险、保存基线 | 正确管理令牌 |
| 指定端口检查 | live 与 `NMS_ENABLE_SERVICE_PROBE=1`、已配置目标端口基线 |
| 网页 iperf3 | live 与 `NMS_ENABLE_IPERF3=1`，以及服务账户到两端的专用 SSH 认证、固定主机密钥和工具 |

两端 SSH 认证属于 DEV 服务账户的统一配置，访问网页的每台电脑只需配置自己的 DEV 连接。2026-10-17 已完成两端受限认证及网页真实测试：host-1→host-2 接收约 9.94 Mbit/s；DEV 的 iperf3 当前启用并限制前两台，host-3 未配置专用授权。实际任务、拓扑与统计截图见[新增功能说明](docs/差距补齐与验收说明.md)。配置项和排障细节见[实验环境配置](docs/实验环境配置.md)。

## 开发验证

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Python 测试包含 Linux 部署脚本的验证，完整套件在 Linux/WSL 中运行；当前基线 148 项（含 `nmsctl` 16 项）。安装 Node.js 的开发环境还可运行前端交互检查：

```bash
node --check app/web/app.js
node --check app/web/views.js
node tests/web_dom_smoke.js
node tests/views_nav_smoke.js
node --check app/web/alert-detail.js
node tests/alert_detail_dom_smoke.js
node tests/auth_dom_smoke.js
node tests/request_timeout_smoke.js
```

`views_nav_smoke.js` 用最小 DOM 桩加载 `views.js`，覆盖七个分区切换、`#config/<分区>` 深链、未知哈希回退；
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
