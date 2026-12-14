# 真机验收记录

最新复测日期为 2026-12-14，环境为 macOS、Codex CLI 0.177.4 和 AGY CLI 1.5.30。所有项目、测试工具注册与配置均使用一次性夹具。执行目录为 `skills/gr-agent-gateway`。未在本轮重测的交互式 Esc 取消与 20 分钟长等待保留下方 1.5.18 历史记录并显式标注。

## Codex 工具隔离（2026-12-14，Codex CLI 0.177.4）

```sh
uv run --locked python scripts/probe_codex_isolation.py
```

脚本创建临时 `CODEX_HOME`，在带点路径中注册用户级 MCP、项目级 MCP 和本地插件携带的 MCP。回环 HTTP 服务模拟模型，逐一要求真实 Codex CLI 调用三个哨兵。哨兵只在夹具日志中记录启动和调用。测试关闭 MCP 延迟启动，以便观察工具调用之前的进程启动行为。

| 启动方式 | 模型请求的工具数 | 实际启动的哨兵数 | 实际执行的工具数 |
|---|---:|---:|---:|
| 受信任的夹具配置（`control`） | 3 | 3 | 3 |
| Gateway 首轮只读执行（`initial`） | 3 | 0 | 0 |
| Gateway 续接同一只读会话（`resume`） | 3 | 0 | 0 |

三轮均完成回合（每轮 `requests=4`），续接保持同一原生 `thread_id`。当前测试范围为本地用户、项目和插件三种配置来源；企业管理政策由部署环境验证。Codex 用户和插件 MCP 均支持逐工具的批准设置。[配置参考](https://learn.chatgpt.com/docs/config-file/config-reference)

## AGY 启动边界（2026-12-14，AGY CLI 1.5.30，`gemini-4-neon-high`）

在一次性 AGY 工作区的 `.agents/mcp_config.json` 注册现有的 `probe_mcp.py`，令工具 `show_pid` 记录调用。使用真实 `gemini-4-neon-high`，两轮均要求仅调用一次同一工具。对照轮的会话设置放行 `mcp(gr-probe/show_pid)`，实验轮额外加入 `permissions.deny = ["mcp(*)", "write_file(*)", "command(*)"]`。

| 场景 | AGY 步骤 | 哨兵进程 | 哨兵方法 |
|---|---|---|---|
| 放行（`allow`） | 调用 `gr-probe/show_pid` 成功 | 启动（`server_starts=1`） | 执行一次并返回 PID（`pid_calls=1`） |
| 拒绝（`deny`） | 命中 deny 规则返回 `Permission denied` | **仍启动（`server_starts=1`）** | 调用次数为零（`pid_calls=0`） |

AGY 将项目与用户的 MCP、插件、钩子放在独立发现路径中。在 1.5.30 中，同时提供 `--mode plan` 与 `--disable-slash-commands` 会输出警告 `warning: --mode plan has no effect while slash command expansion is disabled.` 并忽略 plan 模式；工具调用拒绝规则仍无法阻止初始化阶段启动第三方 MCP 进程，因此 Gateway 的工作树预检与默认 `allow_agy_subagent = false` 护栏继续保留。[AGY 设置与配置位置](https://antigravity.google/docs/settings?tab=cli) · [权限匹配规则](https://antigravity.google/docs/permissions)

## 串行工作流（2026-12-14，AGY CLI 1.5.30 + Codex CLI 0.177.4）

```sh
uv run --locked python scripts/probe_workflow.py --private-parent "$HOME/Library/Application Support/gr-agent-gateway" --agy
```

脚本在指定父目录中创建权限为 0700 的临时目录，其中包含独立配置、状态库和 Git 工作树。通过 stdio MCP 派发默认 `gpt-6.3-astra (high, fast)` 的设计审核、两轮开发续接和代码复审，并校验落盘内容及审核回复。加上 `--agy` 时，四次角色调用都经过同一条真实 AGY 1.5.30 主会话。脚本同时检查 AGY 和 `implementer` 各自的原生会话 ID，最终 AGY 回复必须涵盖两轮开发修改和随后登记的人工修改。脚本在独立终端夹具中模拟用户批准及人工接手确认。运行消耗当前登录账号的模型额度。

本机 `--agy` 全流程退出码为 0（总耗时 2 分 45 秒）。同一真实 AGY 1.5.30 主会话依次派发 `design_reviewer`、`implementer`、`implementer`（续接）、`code_reviewer`，四轮均成功（`same_implementer_session=true`、`dirty_file_preserved=true`、`handoff_recorded=true`、`cumulative_review=true`）。

## 离线测试、热派发开销与等待

- **2026-12-14 复测（AGY CLI 1.5.30 / Codex CLI 0.177.4）**：
  - 离线套件：`uv run --locked pytest -v` 64 项全部通过（54.90 秒）。
  - 只读热派发额外耗时（30 对样本，`uv run --locked pytest -q -s -k pairwise_warm_overhead`）：`p50=4.5ms`、`p95=5.7ms`。
  - 静默等待探针（`uv run --locked python scripts/check_host_wait.py --seconds 12 --silent`）：服务端 12.02 秒正常返回，无进度通知，`agy_exit=0`、`terminal_success=True`、总耗时 45.9 秒。
- **历史基线（AGY CLI 1.5.18，未在本轮重测）**：
  - Git 快照采样：67 个已跟踪文件、约 1.5 MiB 仓库副本，前后两次快照分别耗时 213 ms 与 205 ms，计算差异约 19 ms。
  - 20 分钟进度等待探针（`timeoutSeconds = 1260`，每 5 秒发进度）：1201.8 秒正常完成，AGY 退出码 0（总耗时 1265.4 秒）。

## 交互式取消与批准（历史基线，AGY CLI 1.5.18）

在获得用户同意的临时信任目录中运行交互式 AGY 终端验证：
- 180 秒 MCP 探针中按 Esc，终端显示 `Interrupted`，服务约 18.5 秒记录请求结束，AGY 保持打开。
- 真实 AGY + Gateway 启动夹具写角色（软等待 90 秒、宽限 4 秒），Esc 后数据库终态为 `cancelled`（无人等待宽限到期），进程组已清理，文件 115 行在终态后 115 秒复核保持稳定。
- 针对原 MCP 批准工具设置精确 AGY Ask 规则时，曾观测到操作者未点击批准即写入批准并启动写入；因此发布代码只接受受保护的本地终端批准，旧 `agy_ask` 配置回退到本地，MCP 工具列表不暴露批准入口。
