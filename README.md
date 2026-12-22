# 第 2 组 · 计网管课程设计

本仓库分为首次开题材料和实际项目，两部分在同一个 Git 仓库中维护。

当前仓库版为 **0.7.6（数据库 v5）**。首页将 12 条管理地址登记归并为 11 个逻辑节点，演示模式另有 3 个构造样例。新版分开显示已核实的故障、待观察事件和安全记录，详见[使用说明](project/docs/使用说明.md)。真实服务的版本以其健康检查为准。

网页右上角的[网管助手](project/docs/网管助手.md)支持用个人 OpenAI 或 DeepSeek API Key 查阅监测数据、跟进异常和核对告警。发送问题后可以看到查询进度、实时正文和用时。0.7.2 起支持[按编号或采样时间查明细](project/docs/网管助手.md#核对单条样本)，也能从接口速率追查计算所用的原始计数器。

0.7.4 增加[页面直达](project/docs/网管助手.md#让助手打开页面)。发送“打开接口速率”可以直接切换到图表。想保留当前页面时，在回答中点“新窗口打开”。

0.7.3 增加[测速与重新采集](project/docs/网管助手.md#测速与重新采集)。发送“帮我发起一次主动流量查询”会先生成站内操作卡片。准备卡片不调用模型，也不会产生测试流量。管理员核对参数并点击确认后，网页才会提交任务，随后可以按任务编号或采集轮次解读结果。

早期版本的[图文教程 HTML](project/docs/图文使用教程.html)、[Markdown](project/docs/图文使用教程.md) / [PDF](project/docs/图文使用教程.pdf)可用于了解五项功能，页面布局与新版有所不同。

访问组内真实系统、自己启动 live 采集后台、SSH 转发和配置文件区别，见[项目 README 的真实环境章节](project/README.md)及图文教程第 12 节。组员可直接按[独立开发与只读访问指南](project/docs/组员访问.md)操作。

2026-10-17：新增 IP/掩码与采样拓扑、故障诊断、流量归属和配置风险规则；网页真实 iperf3 已验证。操作截图见[新增功能说明](project/docs/差距补齐与验收说明.md)，完整性与剩余事项见[课程要求逐项对照](project/docs/课程要求逐项对照.md)。

2026-11-16（0.4.0 / schema v4）：安全页新增被动 TCP 端口扫描与持续探测监测、来源证据、监听心跳与采集缺口提示，监听由独立 systemd 服务运行，只覆盖 DEV 的指定本机地址。说明见[被动扫描监测](project/docs/被动扫描监测.md)。

| 目录 | 内容 | 入口 |
|---|---|---|
| [project/](project/) | 网络管理系统代码、依赖、使用说明、架构和作业要求 | [项目 README](project/README.md) |
| [开题报告/](开题报告/) | 首次开题的最终 PPT、PDF、讲稿及组员分工 | [开题材料目录](开题报告/README.md) |

## 下载后运行

安装 Python 3.10 或更新版本，克隆仓库并进入实际项目目录：

```bash
git clone https://github.com/moonshadow-2005/Computer-Network-Management.git
cd Computer-Network-Management/project
python -m pip install -r requirements.txt
python run.py --port 8001
```

已经下载仓库时，在仓库根目录执行 `cd project`，然后安装依赖、启动即可。

浏览器打开 **http://127.0.0.1:8001/**，按 `Ctrl+C` 停止。默认自动生成独立的样例数据库，可以查看五项功能，不需要课程账号、WARP 或实验网络。Ubuntu 上 Python 命令可能需要写为 `python3`。

建议使用虚拟环境，Windows 和 Ubuntu 的具体步骤见[项目使用说明](project/README.md)。真实采集、端口检查和 iperf3 需要另行配置实验环境和授权。

## 继续开发和同步

代码变更在 `project/` 中完成，项目根目录就是本仓库。配置远程仓库后照常使用 `git pull`、`git add`、`git commit` 和 `git push` 同步。运行产生的数据库、依赖、配置凭据和本机资料均由 `.gitignore` 排除。

[课程设计要求](project/docs/课程设计要求.md)保留五项功能和实验环境约束。在 `project` 目录执行 `python tools/start_local_dev.py` 可获得本次开发专用的本机令牌。浏览 DEV 需要获准访问课程网络和 SSH，查看数据无需管理令牌。开题材料反映首次汇报时的计划，当前实现与限制以[实际项目文档](project/docs/架构与模块说明.md)为准。
