# 真机验收记录

以下记录使用 macOS、Codex CLI 0.172.0 和 AGY CLI 1.5.18。所有项目、测试工具注册与配置均使用一次性夹具。执行目录为 `skills/gr-agent-gateway`。

## Codex 工具隔离

```sh
uv run --locked python scripts/probe_codex_isolation.py
```

脚本创建临时 `CODEX_HOME`，在带点路径中注册用户级 MCP、项目级 MCP 和本地插件携带的 MCP。回环 HTTP 服务模拟模型，逐一要求真实 Codex CLI 调用三个哨兵。哨兵只在夹具日志中记录启动和调用。测试关闭 MCP 延迟启动，以便观察工具调用之前的进程启动行为。

| 启动方式 | 模型请求的工具数 | 实际启动的哨兵数 | 实际执行的工具数 |
|---|---:|---:|---:|
| 受信任的夹具配置 | 3 | 3 | 3 |
| Gateway 首轮只读执行 | 3 | 0 | 0 |
| Gateway 续接同一只读会话 | 3 | 0 | 0 |

三轮均完成回合。单独使用真实 Astra 对 `.worktrees/my.repo` 运行首轮和续接，两次严格配置验证通过，原角色返回了只有首轮提供的标记，原生会话 ID 一致。当前测试范围为本地用户、项目和插件三种配置来源；企业管理政策由部署环境验证。Codex 用户和插件 MCP 均支持逐工具的批准设置。[配置参考](https://learn.chatgpt.com/docs/config-file/config-reference)

## Carbon 启动边界

在一次性 AGY 工作区的 `.agents/mcp_config.json` 注册现有的 `probe_mcp.py`，令工具 `show_pid` 记录调用。使用真实 `gemini-4-carbon-high`，两轮均要求仅调用一次同一工具。对照轮的会话设置放行 `mcp(gr-probe/show_pid)`，实验轮额外加入 `permissions.deny = ["mcp(*)", "write_file(*)", "command(*)"]`。

| 场景 | AGY 步骤 | 哨兵进程 | 哨兵方法 |
|---|---|---|---|
| 放行 | 尝试 `call_mcp_tool` | 启动 | 执行一次并返回 PID |
| 拒绝 | 尝试 `call_mcp_tool`，返回拒绝 | **仍启动** | 调用次数为零 |

AGY 将项目与用户的 MCP、插件、钩子放在独立发现路径中。1.5.18 还会在同时提供 `--mode plan` 和 `--disable-slash-commands` 时报告 plan 无效。该版本的工具调用拒绝规则无法保证第三方启动命令不会执行。[AGY 设置与配置位置](https://antigravity.google/docs/settings?tab=cli) · [权限匹配规则](https://antigravity.google/docs/permissions)

## 串行工作流

```sh
uv run --locked python scripts/probe_workflow.py --private-parent "$HOME/Library/Application Support/gr-agent-gateway"
uv run --locked python scripts/probe_workflow.py --private-parent "$HOME/Library/Application Support/gr-agent-gateway" --agy
```

脚本在指定父目录中创建权限为 0700 的临时目录，其中包含独立配置、状态库和 Git 工作树。通过 stdio MCP 派发 Astra 设计审核、Sol 首轮与续接、Astra 代码审核，并校验落盘内容及审核回复。加上 `--agy` 时，四次角色调用都经过同一条真实 AGY 主会话。脚本同时检查 AGY 和 Sol 各自的原生会话 ID，最终 AGY 回复必须涵盖两轮 Sol 修改和随后登记的人工修改。脚本在独立终端夹具中模拟用户批准及人工接手确认。运行消耗当前登录账号的模型额度。

本机 `--agy` 全流程退出码为 0。同一真实 AGY 主会话依次派发 Astra、Sol、Sol、Astra，四轮均成功。Sol 续接原生会话写入第二个夹具文件。通过 CLI 接手登记第三个文件后，Astra 复审与 AGY 汇总均包含两处开发改动及一处人工改动，原有脏文件保持原样。

## 交互式取消与批准

本机在获得用户同意后信任了一个临时测试目录，并在其中运行 AGY 的交互终端。第一次在 180 秒的 MCP 探针中按 Esc，终端显示 `Interrupted`。同一服务 PID 在请求开始约 18.5 秒时记录请求结束，AGY 保持打开。

第二次通过真实 AGY 和 Gateway 启动夹具写角色，每 150 ms 向临时仓库的 `ticks.txt` 追加一行。软等待为 90 秒，无人等待宽限为 4 秒。Esc 后数据库终态为 `cancelled`，原因为“无人等待宽限到期”，进程组已消失，保留了本轮 diff。文件共 115 行，终态后 115 秒复核大小和最后修改时间均保持稳定。

测试还为临时 Gateway 的原批准工具设置了精确的 AGY Ask 规则。在该次会话中，操作者没有点击批准，数据库却出现了批准记录并启动写入。这个观察无法证明宿主授权边界有效。因此发布代码只接受受保护的本地终端批准；旧 `agy_ask` 配置回退到本地，MCP 工具列表中没有批准入口。临时目录已清理，AGY 可能保留该目录的信任记录。

## Git 与等待开销

一次写回合执行前后各一次快照。含 67 个已跟踪文件、约 1.5 MiB 的仓库副本上，两次分别耗时 213 ms 和 205 ms，计算差异约 19 ms。这是一次夹具采样。本轮离线套件 42 项通过（36.92 秒）。只读派发的预热额外耗时按 30 对样本单独测量，p50 为 3.7 ms、p95 为 4.7 ms。可执行 `uv run --locked pytest -q -s -k pairwise_warm_overhead` 复测。

静默对照将 MCP 等待设为 12 秒、宿主超时设为 72 秒。服务端实测 12.01 秒正常返回，期间没有发送进度通知。

20 分钟探针使用 `timeoutSeconds = 1260`，请求带进度 token，每 5 秒发送进度。一次 MCP 调用在 1201.8 秒后完成，同一服务 PID 记录正常结束。AGY 最终状态成功，整个 CLI 从启动到退出共 1265.4 秒，包含模型派发与最终回复时间。
