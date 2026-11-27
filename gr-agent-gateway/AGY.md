# AGY 串行工作流

使用前，在 AGY 的工具列表中确认已注册的 Gateway 提供 `open_batch`、`list_batches`、`get_batch`、`save_material`、`set_role_effort`、`run_role`、`wait_run` 和 `cancel_run`。注册与本地批准命令见[安装说明](README.md)。

1. 新任务用 `open_batch` 建立批次。继续旧任务时先用 `list_batches(project)` 查找名称，再用 `open_batch(create=false)` 或 `get_batch(batch_id)` 恢复。根据返回的材料版本，用 `save_material` 保存需求和草稿。
2. 用 `run_role` 派 `design_reviewer`。AGY 根据审查结果完成定稿。以 `key: spec` 保存，并向用户展示内容、标题和版本。
3. 展示当前批准范围、标题和版本，让用户在独立终端执行 `agent-gateway approve BATCH_ID SPEC_VERSION`。终端会显示全部约束及摘要，用户核对后输入 yes。通过 `get_batch` 确认最新范围已获批准后再派发开发。向用户提供的命令应填入实际的批次 ID 和定稿版本。
4. 派 `implementer` 改代码并运行适用检查，成功后派 `code_reviewer` 对照定稿和批次累计 Git 差异，并单列人工接手差异。向用户汇报结论、证据和限制。
5. 有新要求时，沿用该批次并使用新请求标识。约束材料变更后重新确认。审查意见、实际测试结果、运行报告分别使用 `design_review`、`code_review`、`test_results`、`run_report`，可用 `audience` 指定需要阅读的角色 ID。这四类报告仅作证据。将报告中的需求调整写入约束材料后再请求批准。原生角色会话由 Gateway 恢复。本版暂停 `independent_reviewer` 派发，批次的 `effective_roles.independent_reviewer.blocked_reason` 说明 Carbon 的 MCP 初始化限制。

`run_role` 使用稳定的 `request_id`。一次调用通常等待到终态。收到 `running` 和 `run_id` 时，立即用返回的 `next_cursor` 调用 `wait_run`；如果首次回复丢失，原样重放 `run_role`。告知用户长时间静默的事实即可。用户在 AGY 按 Esc 后若改变意图，先定位旧运行并用 `cancel_run` 停止，确认终态后再编辑或派发。若宿主没有传出取消，可在另一个终端使用本地 `cancel` 和 `watch`。

审查者只查看证据、给出意见。受阻、取消或待核实的运行需要清理或核实后再推进。
