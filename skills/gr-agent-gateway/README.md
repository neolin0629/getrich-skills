# GR Agent Gateway

AGY 通过本地 MCP 串行派发设计审核、开发与代码复审角色，实际模型以批次为准。SQLite 保存批次、批准、会话和运行结果。已完成的批次可从另一条 AGY 对话继续。正在执行的子进程由发起它的 stdio 连接管理。

## 第一次运行

Gateway 注册在 AGY 主端，子角色使用已登录的 Codex CLI。每个批次为设计审核、开发和代码复审分别保存原生会话。默认先开放只读审核，写入需要验证本机权限边界并逐次批准新的定稿范围。

安装完成后，可以在 AGY 输入下面这段话。将 `demo` 换成配置文件中登记的项目名。

> 在 demo 项目新建名为“导出报表”的批次。先整理需求和验收条件，再让设计审核角色检查方案。把定稿、批次 ID 和定稿版本发给我，等我在终端批准后再开发。

下一次打开 AGY 时，告诉它项目名和批次名即可继续。角色的默认模型与推理强度在 TOML 中设置；已有批次可用 `set_role_effort` 调整某个角色，单次派发也可指定 `effort`。[配置示例](config.example.toml) · [AGY 工作流](AGY.md)

## 安装

需要 macOS、Git、Python 3.12+、uv，以及已登录的 Codex CLI 与 AGY CLI。从克隆后的仓库根目录开始执行。

```sh
cd skills/gr-agent-gateway
uv sync --locked
install -d -m 700 "$HOME/Library/Application Support/gr-agent-gateway"
cp -n config.example.toml "$HOME/Library/Application Support/gr-agent-gateway/config.toml"
```

在复制出的 `config.toml` 中，把 `[projects]` 下的 `demo` 设为已有 Git 工作树的绝对路径。将下方的 `GATEWAY_BIN` 设为受保护安装中的 `agent-gateway` 绝对路径，再将服务注册到 AGY。

```sh
GATEWAY_BIN=/path/to/protected/bin/agent-gateway
agy mcp add gr-agent-gateway "$GATEWAY_BIN" serve
```

新开 AGY 对话，按 [AGY 工作流](AGY.md) 发起设计审核。状态目录须在 AGY、Codex 子角色以及所有登记工作树的可写范围之外。保留终端沙盒，避免永久放行能修改 Gateway 配置、执行入口或状态的命令。正式安装时，服务源码、虚拟环境及其父目录同样需要对 Agent 保持不可写。如果当前工作树包含本项目源码，在项目目录执行 `uv tool install .`，将 MCP command 换成受保护位置的 `agent-gateway` 绝对路径。离线测试使用临时夹具。

## 批准、旁观和接手

本版通过独立终端批准。先在目标机器验证主 AGY 的 shell 无法修改 Gateway 配置和状态、无法自行登记批准，且开发角色只能向获准目录写入。验证通过后，在受保护配置中设置 `local_boundary_verified = true`。该字段是操作者对已验证边界的声明。本机 AGY 1.5.18 的临时测试中，配置逐次 Ask 后仍出现无人点击就写入批准的情况。Gateway 因此取消了 MCP 批准入口，旧的 `approval_mode = "agy_ask"` 配置也回退到本地批准。

在管理终端将 `GATEWAY_BIN` 设为注册 MCP 时使用的同一个受保护绝对路径。仅当 Gateway 项目与虚拟环境均位于对 Agent 不可写的受保护目录时，才可用 `uv run agent-gateway` 执行本地管理命令。

```sh
"$GATEWAY_BIN" list-batches --project demo
"$GATEWAY_BIN" show-spec BATCH_ID
"$GATEWAY_BIN" approve BATCH_ID SPEC_VERSION
"$GATEWAY_BIN" watch BATCH_ID
"$GATEWAY_BIN" diff BATCH_ID --cumulative
"$GATEWAY_BIN" cancel RUN_ID
```

`show-spec` 展示定稿、需求、验收条件等当前约束的正文、撤销记录及合并摘要。修改任一约束会触发重批。四个证据键 `design_review`、`code_review`、`test_results`、`run_report` 可以在已有批准下持续更新。这些报告可用 `save_material.audience` 指定角色 ID。保存时按角色校验 256 KB 材料预算。继续已有工作可用 `open_batch(create=false)`，拼错名称会提示重新查找。

升级已有状态库时先结束各窗口的运行并关闭旧版 Gateway，再启动新版本。首次可写连接自动升级 SQLite，保留已有批次、运行、材料与原生会话。旧版批准仅覆盖定稿，新版使用前需重新核对并批准当前约束。

`cancel` 先登记停止请求。通过 watch 确认终态及现场再修改代码。若 Gateway 崩溃后留下 `needs_reconciliation`，先核实进程和改动，再运行 `"$GATEWAY_BIN" resolve RUN_ID`。人工接手先执行 `"$GATEWAY_BIN" handoff begin BATCH_ID implementer`，取得占用及会话 ID。结束原生会话后执行 `"$GATEWAY_BIN" handoff end BATCH_ID`，登记人工差异并释放占用。放弃交接时关闭人工会话，再执行 `"$GATEWAY_BIN" handoff abort BATCH_ID`，核实现场后用 `resolve RUN_ID` 解除占用。角色原生会话无法恢复时，用户可通过 `reset-session BATCH_ID ROLE_ID` 保留历史并开启新会话。

代码复审会收到从批次首次写入前至最近写回合结束的累计净差异，以及最近的开发报告与各次人工差异。累计净差异与人工差异合计分别限 128 KB。超过任一上限时，自动复审返回原因，完整累计差异仍可用 `diff BATCH_ID --cumulative` 查看。

### 长任务怎么观察

另开终端，用相同的受保护路径设定 `GATEWAY_BIN` 后运行 `"$GATEWAY_BIN" watch BATCH_ID`。`last_activity` 是子角色的最近活动，`heartbeat_age_seconds` 表示 Gateway 距上次更新心跳已有多久。持续有心跳且长时间没有新活动时，子角色可能正在等模型或运行测试。按 Esc 后工作树仍可能在宽限期内发生变化，默认宽限为 45 秒。需要立即停止时，使用 watch 返回的 `run_id` 执行 `cancel`，观察到 `cancelled` 后再接手；出现 `needs_reconciliation` 时先核实进程与文件。

## 验证

```sh
uv run --locked pytest -v
uv run --locked pytest -q -s -k pairwise_warm_overhead
```

需要验证已登录的执行端时，在本项目目录运行以下真机探针。工作流探针的 `--private-parent` 指向系统临时目录外的私有父目录，脚本会在其中创建并清理一次性状态库和工作树。探针只对自身建立的临时批次模拟一次本地终端确认。各项证据和测试范围见[真机验收记录](scripts/PROBES.md)。

```sh
uv run --locked python scripts/probe_codex_isolation.py
uv run --locked python scripts/probe_workflow.py --agy --private-parent "$HOME/Library/Application Support/gr-agent-gateway"
uv run --locked python scripts/check_host_wait.py --seconds 1200
uv run --locked python scripts/check_host_wait.py --seconds 1200 --silent
```

初始软等待为 20 秒。日常任务预计持续数分钟时，可在 AGY 受保护的 MCP 配置中为 Gateway 条目设 `"timeoutSeconds": 1260`，同时在 Gateway 的 TOML 设 `soft_wait_seconds = 1200`。本机在该宿主时限下，成功完成一次开启进度通知的 20 分钟 MCP 等待探针。通常只需一次派发，超过软窗口时用同一个 `run_id` 续等。宿主时限未知时保留初始短窗口。

Codex 角色支持在部署配置或单次 `run_role` 中设置 `service_tier`（`default` / `fast`）。`gpt-6.3-astra` 未指定推理强度和档位时使用 `high` 和 `fast`，其他模型保留原默认值。快速档会增加额度消耗，可显式选择 `default`。角色启用状态和默认档位按 Gateway 当前加载的部署配置生效。写回合和人工接手在开始时固定其材料版本的 `allowed_paths`。每行填写一个区分大小写的 POSIX 相对路径或 glob，目录规则以 `/` 结尾。越界路径记录在 `drift.out_of_scope` 并自动提示给 AGY 与 `code_reviewer`。

`independent_reviewer` 默认关闭，默认模型为 AGY 内置的 `claude-opus-5-5-high`（也可配置为 `gemini-4-neon-high`）。因 AGY（已在 1.5.18 及 1.5.30 实测复现）初始化时仍会启动发现到的 MCP 服务，且其权限引擎暂不拦截 `search_web` 等工具，需由操作者确认本机全局 MCP 及目标代码库均受信任后，在配置中显式设置 `allow_agy_subagent = true` 与 `roles.independent_reviewer.enabled = true` 方可开启。Gateway 拒绝 `mcp(*)`、`write_file(*)`、`command(*)`、`read_url(*)`、`execute_url(*)`、`download_url(*)`，拦截 `.agents`、`.agent`、`_agents`、`_agent` 及其 `plugins/*/` 下的 `mcp_config.json` 和 `hooks.json` 以及 `.gemini/` 下的 `settings.json`、`mcp_config.json` 和 `hooks.json`，并对同一工作树的 AGY 运行与自动写回合、人工接手实施双向互斥。

### 本机试跑记录

Codex CLI 0.177.4 与 AGY CLI 1.5.30 已于 2026-12-14 在一次性工作区完成复测。真实 AGY 1.5.30 派发默认 `gpt-6.3-astra (high, fast)` 的设计审核、两轮开发续接与代码复审，四轮均成功；`implementer` 保留原生会话，最终复审与 AGY 汇总覆盖两轮开发改动及人工接手改动，原有脏文件保持原样。Codex 的用户、项目和插件 MCP 隔离与 AGY 1.5.30（`gemini-4-neon-high`）启动边界均已通过正反对照；交互式 Esc 取消与 20 分钟长等待见 1.5.18 历史基线。详细数据见[真机验收记录](scripts/PROBES.md)。
