# AGENTS.md · 工作方法

本文件只讲**怎么在这个仓库里干活**：读什么、怎么起、怎么测、改哪里、怎么提交。
项目本身是什么、现在做到哪一步、还缺什么，看[交接文档](交接文档.md)。

面向：接手的队友、以及任何在此仓库里改代码的 agent。

---

## 1. 开工前按顺序读

1. [交接文档](交接文档.md) —— 现状、边界、已知坑。
2. [project/README.md](project/README.md) —— 三种运行模式、DEV 的两种访问方式。
3. [project/docs/架构与模块说明.md](project/docs/架构与模块说明.md) —— 模块职责与限制。
4. [project/接口与数据合同.md](project/接口与数据合同.md) —— API 与数据含义。
5. [project/docs/课程要求逐项对照.md](project/docs/课程要求逐项对照.md) —— 要求 vs 现状 vs 差距。

不要一上来通读 `project/app/main.py`（600+ 行），先用[交接文档](交接文档.md)里的"代码地图"定位到具体文件。

## 2. 目录与放置规则

- 代码、测试、部署脚本、项目文档**全部在 `project/` 里**，不要放仓库根目录。
- 仓库根只保留：`README.md`、`AGENTS.md`、`交接文档.md`、`开题报告/`、`中期汇报/`、`project/`。
- 临时脚本、导出数据、截图草稿：放系统临时目录，或 `project/data/`（已被 `.gitignore` 排除）。不要提交，也不要往仓库里加 `_exec.py`、`tmp_*.py` 这类命令桥。
- 中期汇报、开题材料是**历史快照**，不随代码改动重写；要更新版本就新增日期化的新稿。

## 3. 环境

- Python 3.10+（DEV 上为 Linux CPython 3.10 x86_64）。含二进制扩展的 wheel 不能从 Windows 复制到 Linux。
- 本机 Windows 用 `py -3.14` 建虚拟环境；不要用 `python`、`python3`、裸 `pip`（本机这三者指向不同环境，混用会「装了却 import 不到」）。
- `requirements.txt`（运行，指向 `deploy/requirements-runtime.lock`）与 `requirements-dev.txt`（含 pytest）。`.venv/`、`.env`、`data/`、`__pycache__/` 都不提交。

## 4. 跑起来

**必须 `cd project` 之后再执行**（`run.py` 用相对路径定位 `app/` 与 `data/`）。

| 模式 | 命令 | 数据库 | 能做什么 |
|---|---|---|---|
| `demo`（默认） | `python run.py --port 8001` | `data/demo-v4.sqlite3`（自动生成） | 只读看五项功能；采集/测速/确认等写操作一律 503 |
| `local` | `NMS_API_TOKEN=local-test-only python run.py --mode local --port 8001` | `data/local-test-v4.sqlite3` | 可确认告警/风险、保存基线；仍关闭真实采集 |
| `live` | 配好 `.env` 后 `python run.py --mode live --port 8002` | `NMS_DB` 或 `data/nms.sqlite3` | 真实 SNMP/ping，写操作需管理令牌 |

自检：`curl --noproxy '*' http://127.0.0.1:<port>/api/v1/health`，预期 `database=ok`。
端口号（8000/8001/8002）只表示访问地址，**不代表真实或样例**；模式与数据库才决定数据来源。

## 5. 测试

```bash
cd project
python -m pytest -q          # Python 全量；必须在 project/ 目录下
node --check app/web/app.js
node tests/web_dom_smoke.js
node tests/alert_detail_dom_smoke.js
node tests/auth_dom_smoke.js
node tests/request_timeout_smoke.js
```

- **提交前的底线**：Linux/WSL 上 pytest 全绿 + 4 组前端 DOM 检查通过。当前基线是 120 项 Python 用例。
- `tests/test_deploy.py`、`tests/test_launcher.py`、`tests/test_local_gateway.py` 验证的是 Linux 部署脚本与 Windows 启动器，**Windows 原生跑不全**（临时目录 DACL `WinError 5`、GBK 解码等），这不是代码 bug。要复现就进 WSL 或上 DEV。
- 前端没有构建步骤，改完 JS 直接刷新页面验证。

## 6. 改代码时必须一起改的地方

| 改了什么 | 必须同步 |
|---|---|
| 数据库 schema | `app/core/db.py` 加 `if version < N` 迁移分支 + 抬 `CURRENT_SCHEMA_VERSION`（`app/core/db.py:175`）；样例库按新版本号重新生成；文档里的 schema 号一起改 |
| 新增/改动接口或字段 | `project/接口与数据合同.md`；前端 `app/web/app.js` 的调用与错误处理 |
| 页面/交互 | `index.html`、`views.js`、`app.js`、`style.css` 通常是配套的；改完跑 DOM 冒烟 |
| 版本号 | `app/main.py:136` 的 `version`，以及 `README.md`、`docs/` 里出现的版本与"复核日期" |
| 功能行为 | `project/README.md`、`docs/架构与模块说明.md`、`docs/课程要求逐项对照.md` 至少各看一眼要不要改 |
| 采集/规则阈值 | `docs/使用说明.md` 与对应专题文档（如 `docs/被动扫描监测.md`） |

样例数据必须带 `sample` 标记，且不得进入 `live` 库；`demo`/`local` 的结论不能写成"真实实测"。

## 7. 提交与推送

- 远端走 SSH：`git@github.com:moonshadow-2005/Computer-Network-Management.git`。部分网络下 GitHub 的 HTTPS 会被重置；HTTPS 形式失败**不代表** GitHub 不可用，改用 SSH。
- 提交信息：一句英文祈使句说清做了什么；需要时第二段写原因与影响范围。不要 `--amend` 已推送的历史，不要 force push `main`。
- 提交前 `git status` 只应有预期改动：`data/`、`.venv/`、`.env`、`*.sqlite3`、`__pycache__/`、课程原件都不该出现。
- 本机可能看到 `warning: could not open directory 'project/pytest-cache-files-*'` —— 那是测试残留目录，不是你的改动，别 `git add`。

## 8. 数据与安全红线

- 不提交：DEV 管理令牌、SNMP community、SSH 口令、DPAPI 密文、`deploy/start_windows_loopback_tunnel.ps1` 等本机专用脚本（`.gitignore` 已列，别绕过）。
- 文档里只写"课程说明中的第 2 组口令"，不写明文密码。
- 任何数字都要能追到来源（表名 / 接口 / 采样时间 / 采集轮次）。估算、口算、跨版本借用的数字，要么标注清楚，要么不用。
- 不要把"没有告警"写成"没有问题"，也不要把"确认"写成"修复"——这是本项目文档一贯的表述口径，保持它。

## 9. 本机（Windows）踩过的坑

- 沙箱下 pytest 的 `tmp_path` 会 `PermissionError: [WinError 5]`；这是环境问题，去 WSL 跑。
- `.cmd` / `.bat` 里**只能写 ASCII**，中文会被命令解释器按字节解析错位；`chcp 65001` 救不了。
- 原生命令的中文输出读回来是乱码：先 `cmd /c "X > out.txt"` 落盘，再用 `py -X utf8` 读。
- PATH 是进程启动时的快照：新装的命令行工具当前会话不可见。

## 10. 什么叫"做完了"

能跑、能测、能说清边界。三个条件缺一不可：

1. 本地 demo 能起来、页面能点、健康检查通过；
2. 相应测试通过（前端改动加 DOM 冒烟）；
3. 能在文档里写清楚它**不证明什么**。

只完成 1 和 2、却说成"已实现 XX 能力"的改动，不算完成。
