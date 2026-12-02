# AGY 串行工作流

完整调度规范见 [SKILL.md](SKILL.md)。使用前，确认已注册的 Gateway 提供 `open_batch`、`list_batches`、`get_batch`、`save_material`、`set_role_effort`、`run_role`、`wait_run` 和 `cancel_run`。注册与本地批准命令见[安装说明](README.md)。

本地管理命令使用 MCP 注册时指定的同一个受保护 `agent-gateway` 绝对路径。仅当 Gateway 项目与虚拟环境均位于对 Agent 不可写的受保护目录时，才可用 `uv run agent-gateway`。

1. 新任务用 `open_batch` 建立批次。继续旧任务时先用 `list_batches(project)` 查找名称，再用 `open_batch(create=false)` 或 `get_batch(batch_id)` 恢复。用 `save_material` 保存需求、草稿与可选 `allowed_paths`（每行一个允许修改的相对路径或 glob，目录规则以 `/` 结尾）。
2. **分级设计审核**。单模块常规改动可直接定稿。跨模块、状态机/存储或安全边界变更先派 `design_reviewer`（Astra）。改公开 API 或高危架构时可按需单轮派 `independent_reviewer`（默认 `claude-opus-5-5-high`）。未启用或执行失败（含限流/额度不足）时自动回退主 AGY + Codex Astra 双审。定稿 `key: spec` 建议包含 `Closed Decisions` 小节，锁定已拍板取舍。
3. 展示当前批准范围、标题、版本及白名单路径，让用户在独立终端用受保护的 `agent-gateway` 执行 `show-spec BATCH_ID` 核对，再执行 `approve BATCH_ID SPEC_VERSION`（填入实际批次 ID 与版本号）。通过 `get_batch` 确认最新范围已获批准后再派发开发。
4. 派 `implementer` 改代码并运行适用检查。若 `drift` 报告 `out_of_scope` 或 `overlap`，先核查再推进。随后派 `code_reviewer` 对照定稿、累计 Git 差异与人工差异复审；主端过滤凑数 P2/P3，最多定向复核一轮。
5. Codex `fast` 提速（`service_tier="fast"`）会消耗双倍额度，默认沿用角色配置，仅在用户明确要求或确认后单轮开启。四个证据键 `design_review`、`code_review`、`test_results`、`run_report` 不触发重批，可用 `audience` 指定接收角色；新增约束须写回约束材料后再请求批准。

`run_role` 使用稳定的 `request_id`。收到 `running` 和 `run_id` 时立即用 `next_cursor` 调 `wait_run`；首次回复丢失时原样重放 `run_role`。用户在 AGY 按 Esc 后若改变意图，先对旧运行调 `cancel_run` 并确认终态；宿主未传出取消时在另一终端执行本地 `cancel` 与 `watch`。

审查者只查看证据、给出意见。受阻、取消或待核实的运行需要清理或核实后再推进。
