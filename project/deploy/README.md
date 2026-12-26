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

已有部署使用更新器，将更新脚本及校验辅助文件与发布包放到同一临时目录，按实际路径执行：

```bash
NMS_RELEASE_SHA256='替换为新包真实摘要'
bash /tmp/nms-update/upgrade_dev_release.sh /tmp/nms-update/nms-team2-release.tar.gz "$NMS_RELEASE_SHA256"
```

更新器校验包，备份代码、unit 和 SQLite，再停止服务并替换代码。新版本需通过 health 和数据库检查；失败时保留失败数据库副本，并在确认服务停止后恢复原代码、unit 和升级前数据库。不能确认停止时保留现状与备份，不替换数据库。配置文件不被覆盖。

备份位于 `/var/lib/nms-team2/deploy-backups/`，由维护者核对后管理。升级前记录 `nms-scan-sensor` 是否运行，并确认没有正在执行的测速或采集。被动传感器会随主服务停止。若此前正在运行，升级或回退后应在主服务和数据库检查通过后执行 `systemctl start nms-scan-sensor`，再从 `/api/v1/security/scan-status` 核对心跳。大库迁移会额外复制一份数据库，需预留磁盘空间，并按实测复制耗时评估更新器的 30 秒健康检查窗口。本地测试包含 mock systemd 的回退逻辑，不等于所有现场失败分支都已演练。

## 4. 日常操作与访问

```bash
systemctl status --no-pager nms-team2
systemctl restart nms-team2
curl --fail http://127.0.0.1:8000/api/v1/health
journalctl -u nms-team2 -n 50 --no-pager
```

需要停止或启动时分别用 `systemctl stop nms-team2`、`systemctl start nms-team2`。浏览器通过本机 SSH 转发访问，具体方法见[实验配置](../docs/实验环境配置.md)。管理服务保持回环监听，数据库升级前停止旧服务并使用支持 Unix 私有权限的文件系统。

## 本机加密自动授权

`local_gateway.py` 使用 Windows 标准 DPAPI 的 CurrentUser 范围加密令牌，密文位于 `%LOCALAPPDATA%\NMS-Team2\admin-token.dpapi`，目录 ACL 只授予当前 Windows 用户访问。加密密钥由 Windows 管理；`store` 子命令只从标准输入接收令牌，`check` 仅报告可解密性，均不输出明文。DPAPI 用法参考 [Microsoft 文档](https://learn.microsoft.com/en-us/windows/win32/seccrypto/example-c-program-using-cryptprotectdata)。

当前维护电脑的真实 DEV 入口按以下链路连接，并在就绪前验证授权：

```text
浏览器 → 127.0.0.1:8000 本机授权代理
       → 127.0.0.1:18080 SSH 转发 → DEV 127.0.0.1:8000
```

网页调用只读 `/api/v1/auth/status` 检查授权；本机代理向固定上游附加 `X-Admin-Token`，页面仅获得 `authenticated=true` 和本机入口标志。浏览器请求只携带非秘密的 `X-NMS-Local-Auth: 1`，不会取得真实令牌。主页和详情页均显示授权状态，刷新、跳转后自动重新检查。

代理严格检查 Host、Origin、Fetch Metadata 和自定义请求头，拒绝跨站、嵌入页面和 CORS 预检；按方法和路径放行受保护的授权及限流读取、指定 POST 操作、PUT 限流设置和 DELETE 基线，限制请求体大小，不记录请求内容。代理和 SSH 均仅监听 `127.0.0.1`。此方式用于可信的个人维护电脑，本机进程仍属于信任范围。

旧入口曾使用不随仓库发布的 `start_windows_loopback_tunnel.ps1`、`stop_windows_loopback_tunnel.ps1`、`open_windows_dashboard.ps1` 以及 WARP 代理。这些文件和脚本仍可能存在于维护者本机，但当前 `.cmd` 已不再调用它们。手工 SSH 转发（见上文 18000 端口链路）和未配置本机网关的电脑继续使用手动令牌。

## Windows 双入口：本机演示与真实 DEV

`project/一键打开网络管理网页.cmd` 与兼容别名 `project/一键打开真实网页.cmd` 都调用 `deploy/open_dashboard.py`；入口不携带实际令牌或课程口令。默认 `--mode both`：

```text
浏览器 → http://127.0.0.1:8080/ 数据来源菜单
       ├─ /demo → http://127.0.0.1:8001/  只读 sample，不连接 DEV
       └─ /dev  → http://127.0.0.1:8000/  本机授权网关
                       → 127.0.0.1:18080 OpenSSH 转发
                       → DEV 127.0.0.1:8000
```

启动流程：核对端口 → `run.py --mode demo` 启动演示并检查 `live_enabled=false` → 读取 `DEV_TOKEN`（环境变量优先，否则仓库根目录 `.env`）→ `ssh -G` 核对 SSH 别名指向课程 DEV → 启动 OpenSSH 转发（`BatchMode=yes`、`ExitOnForwardFailure=yes`、`ServerAliveInterval=20`）→ 在本机 8000 启动 `Gateway` → 检查真实 DEV 的 health 与本地授权 → 打开浏览器。任一阶段失败会在当前窗口保留原因，并清理本次已启动的进程；不会停止占用端口的陌生进程，也不会停止 DEV 后台。

本机演示是只读样例，不能当作真实采集。真实 DEV 仍取决于 DEV 当前部署版本、`DEV_TOKEN` 与功能开关。SSH 别名默认 `dev`，可用 `--ssh-target` 指定；`--mode demo`、`--mode dev` 可只启动一套。改端口用 `--demo-port`、`--dev-port`、`--tunnel-port`、`--menu-port`。关闭窗口或按 `Ctrl+C` 会清理本机演示、SSH 转发、网关和菜单。

自检命令（在 `project` 目录执行）：

```powershell
.\.venv\Scripts\python.exe deploy\open_dashboard.py --check --mode both --no-browser
```

它启动并核对两套入口后立即清理退出；`--no-browser` 不打开浏览器。当前维护电脑已按此验证，并确认 Ctrl+C 后 8080/8001/8000/18080 全部释放。

## 组员网页管理权限

0.6.2 保留原 `NMS_API_TOKEN` 和一键入口。额外的组员令牌仅用于已配置主令牌、启用实时模式的 Linux 服务。每枚令牌都可操作全部网页管理接口，按令牌分别限流。SSH 登录和 GitHub 权限另行管理。管理网页部署在回环端口，组员通过 [SSH 转发](../docs/组员访问.md)访问。

授权清单为 `/etc/nms-team2/admin-tokens.sha256`，由系统管理员维护，建议 `root:nms-team2`、权限 `0640`，禁止其他用户读取或组写入。文件按 ASCII 逐行保存，每行由唯一英文标识、一个空格、该令牌的完整 SHA-256 小写十六进制摘要组成。标识须以小写字母开头，只含小写字母、数字、短横线或下划线，最长 32 个字符。用 `"nms2_" + secrets.token_urlsafe(32)` 为每人生成独立随机值，摘要覆盖包括前缀在内的整枚令牌。只通过私密方式把原值交给本人。禁止将原值写进授权清单、日志、命令行参数或仓库。

如需[单独撤销或轮换凭据](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)，在同目录准备相同权限的新文件，删除对应行或更换该行摘要后原子替换。下一次请求即使用新清单，无需重启。配置文件缺失、包含空行、出现重复标识或摘要、超出 8192 字节、权限不合规或为符号链接时，额外授权均无效，主令牌仍可管理。升级或备份时独立保护该清单，不放进代码发布包。风险历史中的技术来源不等于实名审计。
