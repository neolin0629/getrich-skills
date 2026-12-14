# AGY 串行工作流（速查）

完整调度规范、分级链路、白名单与异常处理细则以 [SKILL.md](SKILL.md) 为唯一真源；安装与本地终端管理命令见 [README.md](README.md)。

## 串行主线

1. **建批 / 续批**：`open_batch(project, name)` 建批；续批先 `list_batches(project)` 再 `open_batch(..., create=false)` 或 `get_batch(batch_id)`。用 `save_material` 维护约束材料（`spec` / `requirements` / `acceptance` / `allowed_paths`）与证据材料（`design_review` / `code_review` / `test_results` / `run_report`）。
2. **分级审设计**：单模块常规改动可直接定稿；跨模块/存储/安全变更先派 `design_reviewer`；高危公开契约可按需单轮派 `independent_reviewer`（默认 `claude-opus-5-5-high`，需本机显式开启）。定稿 `spec` 记录 `Closed Decisions`。
3. **本地终端批准**：展示批次 ID、版本号、范围摘要与 `allowed_paths`，待用户在独立终端执行 `show-spec` 与 `approve`，再调 `get_batch` 核实已批准。
4. **开发与累计复审**：派 `implementer` 开发并检查 `drift`（`out_of_scope` / `overlap`），随后派 `code_reviewer` 对照定稿与累计 Diff 复审；主端过滤纯风格噪声，默认最多定向复核一轮。
5. **续等与取消**：`run_role` 使用稳定 `request_id`；返回 `running` 时立即用 `next_cursor` 调 `wait_run`；Esc 中断后若改意图，先 `cancel_run` 并确认终态，遇 `needs_reconciliation` 停手等待本地 `resolve`。
