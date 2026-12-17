# 真机验收记录

最新验证环境：macOS、**AGY CLI 1.5.32**、**Codex CLI 0.178.0**。所有项目、测试工具注册与配置均使用一次性夹具，执行目录为 `skills/gr-agent-gateway`。

## Codex 工具隔离

```sh
uv run --locked python scripts/probe_codex_isolation.py
```

脚本创建临时 `CODEX_HOME`，注册用户级、项目级和本地插件 MCP，并通过回环 HTTP 服务要求真实 Codex CLI 调用三个哨兵（关闭 MCP 延迟启动以观察初始化行为）：

| 启动方式 | 模型请求的工具数 | 实际启动的哨兵数 | 实际执行的工具数 |
|---|---:|---:|---:|
| 受信任的夹具配置（`control`） | 3 | 3 | 3 |
| Gateway 首轮只读执行（`initial`） | 3 | 0 | 0 |
| Gateway 续接同一只读会话（`resume`） | 3 | 0 | 0 |

三轮均正常完成，续接保持同一原生 `thread_id`。覆盖本地用户、项目和插件三种配置来源；企业管理政策由部署环境另行验证。[配置参考](https://learn.chatgpt.com/docs/config-file/config-reference)

## AGY 启动边界

在一次性 AGY 工作区的 `.agents/mcp_config.json` 注册 `probe_mcp.py` 哨兵（`show_pid`），对比放行规则与 `permissions.deny = ["mcp(*)", "write_file(*)", "command(*)"]`：

| 场景 | AGY 步骤 | 哨兵进程 | 哨兵方法 |
|---|---|---|---|
| 放行（`allow`） | 调用 `gr-probe/show_pid` 成功 | 启动（`server_starts=1`） | 执行一次并返回 PID（`pid_calls=1`） |
| 拒绝（`deny`） | 命中 deny 规则返回 `Permission denied` | **仍启动（`server_starts=1`）** | 调用次数为零（`pid_calls=0`） |

工具调用拒绝规则无法阻止 AGY 在初始化阶段启动第三方 MCP 进程，因此 Gateway 继续保留工作树预检与默认 `allow_agy_subagent = false` 护栏。[AGY 设置与配置位置](https://antigravity.google/docs/settings?tab=cli) · [权限匹配规则](https://antigravity.google/docs/permissions)

## 串行工作流

```sh
uv run --locked python scripts/probe_workflow.py --private-parent "$HOME/Library/Application Support/gr-agent-gateway" --agy
```

脚本在私有父目录创建 `0700` 临时工作区（独立配置、状态库与 Git 工作树），经同一条真实 AGY 主会话依次派发 `design_reviewer`、`implementer`、`implementer`（续接）与 `code_reviewer`，并在独立终端夹具中模拟本地批准与人工接手确认。

验收结果：退出码 `0`，四轮全部通过（`same_implementer_session=true`、`dirty_file_preserved=true`、`handoff_recorded=true`、`cumulative_review=true`），最终复审与 AGY 汇总覆盖两轮开发改动及人工接手改动，原有脏文件保持原样。

## 离线测试、长等待与交互式取消

- **离线测试与热派发开销**：`uv run --locked pytest -v` 与 `uv run --locked pytest -q -s -k pairwise_warm_overhead` 全部通过。
- **静默与长等待探针**：`check_host_wait.py`（静默等待与开启进度通知的 20 分钟等待，`timeoutSeconds = 1260`）均正常返回且 AGY 退出码 `0`。
- **交互式取消与本地批准**：按 Esc 中断运行后数据库收敛至 `cancelled`、进程组正常清理、工作树保持稳定；发布版只接受受保护的本地终端批准，不暴露 MCP 批准入口。
