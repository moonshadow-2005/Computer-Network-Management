# Linux 离线部署

0.4.0 的被动 TCP 扫描监听使用独立的 `nms-scan-sensor.service`，首次安装/升级主服务不会自动启用监听。发布包附带 unit 和配置模板；按[被动扫描监测](../docs/被动扫描监测.md)核实本机地址后单独启用。网页服务仍以原权限运行。

普通本机演示直接运行 `python run.py`，无需这里的系统安装步骤。本目录用于在授权的 Linux DEV 上运行单进程 systemd 服务。

## 1. 准备与构建

在 `project` 根目录，使用与目标 DEV 一致的 Linux CPython 3.10 x86_64 环境准备依赖。包含二进制扩展的 wheel 不能从 Windows 环境直接复制到 Linux。

```bash
python3 -m pip install --target data/vendor -r requirements.txt
bash deploy/build_dev_bundle.sh
python3 -I -S deploy/smoke_release.py data/nms-team2-release.tar.gz
sha256sum data/nms-team2-release.tar.gz
```

默认 vendor 为 `data/vendor`，可用 `NMS_VENDOR_SOURCE=/path/to/vendor` 覆盖。换依赖版本时使用新的空目录，避免混入旧发行包。发布包包含 `app/`、运行依赖、版本锁及安装/更新辅助脚本，不含数据库、课程原件、凭据或 `.env`。

构建规范归档顺序、时间和所有者；相同内容可重复得到相同摘要。冒烟校验归档路径、运行依赖的完整名称版本清单，以及在临时库中的五功能 API、页面资源和 JSON/CSV；实际数量以当前锁文件为准。此检查不监听端口，也不代表真实设备采集。

离线构建机可先在同平台联网机下载：

```bash
python3 -m pip download --only-binary=:all: -r requirements.txt -d data/wheelhouse
python3 -m pip install --no-index --find-links data/wheelhouse --target data/vendor -r requirements.txt
```

## 2. 首次安装

将发布包及 `install_dev_release.sh`、`verify_release.py`、`systemd_state.sh` 通过已核实的 SSH 连接放到 DEV 同一临时目录。DEV 上以 root 执行，摘要使用构建机记录的真实 64 位 SHA-256：

```bash
NMS_RELEASE_SHA256='替换为构建机记录的64位摘要'
bash /tmp/nms-install/install_dev_release.sh /tmp/nms-install/nms-team2-release.tar.gz "$NMS_RELEASE_SHA256"
```

安装器拒绝已有部署、路径穿越、链接和不完整归档。成功后创建服务账户、私有数据库目录和受控环境文件；管理令牌在 DEV 本机生成。安装失败时先确认服务已停，再清理本轮创建的内容。

| 位置 | 用途 |
|---|---|
| `/opt/nms-team2` | 代码和 vendor |
| `/etc/nms-team2/nms.env` | systemd 读取的受控配置 |
| `/var/lib/nms-team2/nms.sqlite3` | 实验数据库 |
| `nms-team2.service` | 单 worker、回环监听服务 |

首次启动的实时采集、轮询、端口检查和 iperf3 均关闭。按[实验配置](../docs/实验环境配置.md)准备后逐项启用。

## 3. 更新与回退

已有部署使用更新器。将 `upgrade_dev_release.sh`、`verify_release.py`、`restore_dev_database.py`、`systemd_state.sh` 与发布包放到同一临时目录。以下命令中的路径和摘要应与实际文件一致。

```bash
NMS_RELEASE_SHA256='替换为新包真实摘要'
bash /tmp/nms-update/upgrade_dev_release.sh /tmp/nms-update/nms-team2-release.tar.gz "$NMS_RELEASE_SHA256"
```

更新器校验包，备份代码、unit 和 SQLite，再停止服务并替换代码。新版本需通过 health 和数据库检查；失败时保留失败数据库副本，并在确认服务停止后恢复原代码、unit 和升级前数据库。不能确认停止时保留现状与备份，不替换数据库。配置文件不被覆盖。

备份位于 `/var/lib/nms-team2/deploy-backups/`，由维护者核对后管理。升级前记录 `nms-scan-sensor` 是否运行，并确认没有正在执行的测速或采集。升级脚本记住被动传感器的运行状态。原先运行的传感器随主服务停止，升级或回退时由脚本一并启动并检查心跳。原先关闭的传感器保持关闭。完成后可通过 `/api/v1/security/scan-status` 复核。大库迁移会额外复制一份数据库，需预留磁盘空间，并按实测复制耗时评估更新器的 30 秒健康检查窗口。本地测试包含 mock systemd 的回退逻辑，不等于所有现场失败分支都已演练。

## 4. 日常操作与访问

```bash
systemctl status --no-pager nms-team2
curl --fail http://127.0.0.1:8000/api/v1/health
curl --fail 'http://127.0.0.1:8000/api/v1/iperf/coverage?source=live'
journalctl -u nms-team2 -n 50 --no-pager
```

上述检查只读取状态和历史。2026-12-28 六方向测速验收时，DEV 为 0.13.1，数据库为 v5。健康响应的 `data.iperf3_allowed_devices` 列出服务配置的端点，覆盖响应的 `data.covered` 与 `data.total` 显示有成功记录的方向数与总方向数。当日 R1、R6、R9 之间六个方向各完成一次 1 秒、2 Mbit/s 的短测。仅重新部署代码不会给新机器配置端点 SSH 授权。

升级前在 **运行 → 系统健康** 核对数据库所在分区的可用空间。建议预留值按两份数据库逻辑大小加当前 WAL 估算，分别供新备份和回退副本使用。另需给系统、代码和后续增长留空间。若余量偏低，先由维护者异地归档旧备份并验证可恢复性。不要直接删除正在使用的 SQLite 文件、WAL、SHM 或采集历史。

升级到 0.13.4 后，核对健康检查中的版本和数据库结构 v5。重新打开“计费 → 接口流量”，选有历史观测的时段，点击“统计流量”。检查[月度套餐比较](../docs/流量矩阵与模拟账单.md#月度套餐比较与预算预测)中的账月、实测覆盖率和估算量。若只显示样本外推，请检查月度查询。此项复验只读历史，无需发起测速或启用采集。

如需手动重启，先确认当前任务已结束并记录传感器状态，再执行 `systemctl restart nms-team2`，复核原先运行的服务及其心跳。需要停止或启动时分别用 `systemctl stop nms-team2`、`systemctl start nms-team2`。浏览器通过本机 SSH 转发访问，具体方法见[实验配置](../docs/实验环境配置.md)。管理服务保持回环监听，数据库升级前停止旧服务并使用支持 Unix 私有权限的文件系统。

## 本机加密自动授权

`local_gateway.py` 使用 Windows 标准 DPAPI 的 CurrentUser 范围加密令牌，密文位于 `%LOCALAPPDATA%\NMS-Team2\admin-token.dpapi`，目录 ACL 只授予当前 Windows 用户访问。加密密钥由 Windows 管理；`store` 子命令只从标准输入接收令牌，`check` 仅报告可解密性，均不输出明文。DPAPI 用法参考 [Microsoft 文档](https://learn.microsoft.com/en-us/windows/win32/seccrypto/example-c-program-using-cryptprotectdata)。

当前维护电脑的启动脚本按以下链路启动，并在就绪前验证授权：

```text
浏览器 → 127.0.0.1:8000 本机授权代理
       → 127.0.0.1:18080 SSH 转发 → DEV 127.0.0.1:8000
```

网页调用只读 `/api/v1/auth/status` 检查授权；本机代理向固定上游附加 `X-Admin-Token`，页面仅获得 `authenticated=true` 和本机入口标志。浏览器请求只携带非秘密的 `X-NMS-Local-Auth: 1`，不会取得真实令牌。主页和详情页均显示授权状态，刷新、跳转后自动重新检查。

代理严格检查 Host、Origin、Fetch Metadata 和自定义请求头，拒绝跨站、嵌入页面和 CORS 预检；按方法和路径放行受保护的授权及限流读取、指定 POST 操作、PUT 限流设置和 DELETE 基线，限制请求体大小，不记录请求内容。代理和 SSH 均仅监听 `127.0.0.1`。此方式用于可信的个人维护电脑，本机进程仍属于信任范围。

本机既有 `start_windows_loopback_tunnel.ps1 -UseCoursePassword -Detached` 现在会读取密文并启动代理和 SSH；`stop_windows_loopback_tunnel.ps1` 会识别本项目进程后关闭二者。两个脚本及课程认证材料仍属于本地配置，不包含在公开仓库。重启 Windows 后再次运行启动脚本即可；DEV 改变令牌时，需重新取得令牌并写入本机密文，再重启连接。直接 SSH 访问和未配置本机凭据的电脑继续使用手动令牌。

## Windows 一键打开网页

`open_windows_dashboard.ps1` 是已有本机连接的启动入口，`project/一键打开真实网页.cmd` 调用它并在失败时保留窗口。维护者外层的 `计网管/一键打开网络管理网页.cmd` 也调用同一脚本。入口不携带实际令牌或课程口令。

启动流程：用互斥锁避免重复建立连接 → 核对本机 8000 的进程归属 → 已就绪则复用 → 校验加密凭据 → 确认现有 WarpProxy / 40000 模式并连接 WARP → 必要时重建本项目失效的通路 → 检查 health、自动授权和回环监听 → 打开默认浏览器。占用端口的其他进程不会被停止。模式不符时提示处理，不自动切换全局网络。

诊断时可运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File deploy/open_windows_dashboard.ps1 -NoBrowser`，只启动和检查，不打开浏览器。仍需本机已有的 start/stop 脚本、固定主机密钥和课程资料；这些私有资料不随仓库提供。

2026-11-10 本机迁移修复：未安装 WARP 时，启动器检查 DEV 的 IPv6 SSH 直连，并向本机 start 脚本传入 `-Direct`；有 WARP 时继续沿用原代理模式。当前账户缺少或无法解密 DPAPI 凭据时，传入 `-InitializeAuthorization`，通过严格主机密钥校验的 SSH 读取 DEV 现有令牌，先验证只读授权接口，再加密保存到当前账户。过程不修改 DEV 配置，不显示令牌，也不生成明文凭据文件。公开启动器与私有 start 脚本须配套更新；旧版 start 脚本不支持这两个参数。

## 组员网页管理权限

0.6.2 保留原 `NMS_API_TOKEN` 和一键入口。额外的组员令牌仅用于已配置主令牌、启用实时模式的 Linux 服务。每枚令牌都可操作全部网页管理接口，按令牌分别限流。SSH 登录和 GitHub 权限另行管理。管理网页部署在回环端口，组员通过 [SSH 转发](../docs/组员访问.md)访问。

授权清单为 `/etc/nms-team2/admin-tokens.sha256`，由系统管理员维护，建议 `root:nms-team2`、权限 `0640`，禁止其他用户读取或组写入。文件按 ASCII 逐行保存，每行由唯一英文标识、一个空格、该令牌的完整 SHA-256 小写十六进制摘要组成。标识须以小写字母开头，只含小写字母、数字、短横线或下划线，最长 32 个字符。用 `"nms2_" + secrets.token_urlsafe(32)` 为每人生成独立随机值，摘要覆盖包括前缀在内的整枚令牌。只通过私密方式把原值交给本人。禁止将原值写进授权清单、日志、命令行参数或仓库。

如需[单独撤销或轮换凭据](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)，在同目录准备相同权限的新文件，删除对应行或更换该行摘要后原子替换。下一次请求即使用新清单，无需重启。配置文件缺失、包含空行、出现重复标识或摘要、超出 8192 字节、权限不合规或为符号链接时，额外授权均无效，主令牌仍可管理。升级或备份时独立保护该清单，不放进代码发布包。风险历史中的技术来源不等于实名审计。

## 授权流记录

0.9.0 可选读取已有 NetFlow / IPFIX 导出的规范化 CSV。默认不配置。只启用相邻链路和接口计数无需额外服务。确认组内所有只读访问者均获准查看这些方向汇总后，在服务端 `/etc/nms-team2/nms.env` 中指定文件，例如下行。

```dotenv
NMS_FLOW_CSV=/var/lib/nms-team2/exports/flows.csv
```

- 指向已有的普通文件绝对路径，不使用符号链接。导出进程负责写入并原子替换文件，服务账户 `nms-team2` 只需读取。不要把原始流记录放进静态资源、发布包或仓库。
- 使用 UTF-8 CSV，最多 32 MiB、200,000 行数据。需要 `start,end,src,dst,bytes`，也接受 `flowStartMilliseconds,flowEndMilliseconds,sourceIPv4Address,destinationIPv4Address,octetDeltaCount`。可附 `flow_id`，用于重复检查。时间须带时区或使用 13 位毫秒时间戳。示例见[计费说明](../docs/流量矩阵与模拟账单.md)。
- 端点使用可唯一对应逻辑节点的已登记 IPv4 地址、设备 ID 或节点 ID。未知端点及同一逻辑节点的内部传输单独计数。使用同一观测边界，先在导出端完成必要的采样修正与去重。
- 在计划内重启服务加载环境变量。后续替换同一路径的文件无需重启。通过“计费 → 流量矩阵 → 授权流记录”核对文件时间和各类计数。无文件配置时返回未接入，格式或编号冲突时停止统计。
- 本功能按查询读取导出文件，不新增 UDP 监听器，不修改设备导出配置。通过 `run.py` 启动 demo 和 local 时会清空该项。

## 0.10.0 部署边界

在单进程服务中，`NMS_COLLECTOR_RECOVERY=1` 只对已经停止的本项目周期采集线程开放管理员预览和确认。需要同时启用实时采集且轮询间隔大于零。默认关闭。保持 `NMS_AUTO_RECOVER_COLLECTOR=0`，只在有额外授权时考虑启用自动恢复。正式服务请勿设置 `NMS_REMEDIATION_LAB`。部署后通过 `GET /api/v1/remediation` 核实 `lab=false`、`auto=false`、`targets` 只有一个采集线程。旧版本机网关仍可能阻止新的处置请求，更新网关代码后需重新启动该入口。

仅在获得导出方和观测范围授权后才使用独立实网归档。配置 `NMS_FLOW_ARCHIVE` 后不再同时汇入原 CSV。回放专用的 `NMS_FLOW_REPLAY` 可以留空，网页会在内存解析演示报文。见[流量归档与复验](../docs/流量归档与复验_0.10.0.md)。

本次更新保留两个现有服务单元和 SQLite v5，新增三张处置记录表。升级前需要独立的代码与在线数据库备份，确认校验通过、最近一次定时采集成功结束且无运行中或待处理任务，再在下一轮开始之前切换。保留代码回切能力。撤销新增开关时请保留原有的授权配置。不要直接将早于当前采集轮次的备份覆盖到工作库。
