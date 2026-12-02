---
name: gr-agent-gateway
description: "通过本地串行 MCP 网关（gr-agent-gateway）调度 Codex（Astra 设计/代码审核、Sol 开发）与按需启用的 AGY 独立复核（Claude Opus 5.5），管理跨天批次、定稿约束批准、文件白名单越界检查与累计 Git 差异复审。当用户要求用 gateway 建批次、派 Astra 审设计/审代码、派 Sol 开发、拉 Opus 5.5 深度会审、续接旧批次或开启 Codex fast 加速时使用。"
---

# GR Agent Gateway 调度规范

通过已注册的 `gr-agent-gateway` MCP 工具完成设计、开发和复审闭环。Gateway 负责串行占用、原生会话续接、私有 Git 累计快照和只读沙盒隔离；AGY 主对话负责需求收敛、分级调度、过滤审查噪声与向用户汇报。

## 1. 批次建立与恢复

- **新任务**：调用 `open_batch(project, name)` 建立命名批次（`project` 必须已在本地 `config.toml` 登记）。
- **继续旧任务**：先调 `list_batches(project)` 查清准确名称，再调 `open_batch(project, name, create=false)` 或 `get_batch(batch_id)` 恢复，避免拼错名称静默新建空批次。
- 用 `save_material` 按当前 `expected_version` 保存材料：
  - **约束材料（变动会触发本地重新批准）**：`spec`（定稿，建议固定含 `Closed Decisions` 小节）、`requirements`、`acceptance`、`allowed_paths`（可选，每行一个允许修改的相对路径或 glob）。规则采用区分大小写的 POSIX 路径。目录规则以 `/` 结尾，例如 `tests/` 或 `src/**/`。字面文件路径仅匹配该文件。
  - **证据材料（不触发重批，可用 `audience` 限定接收角色）**：`design_review`、`code_review`、`test_results`、`run_report`。将报告中新采纳的需求变动写回约束材料后再请求批准。

## 2. 分级调度策略

按改动风险决定是否拉起额外评审，避免小改动走重流程：

| 级别 | 触发条件 | 执行链路 |
| --- | --- | --- |
| **轻量模式** | 单模块常规改动、清晰 Bug 修复、无公共接口或并发边界变动 | 主 AGY 直接整理极简 `spec`（含验收条件与可选 `allowed_paths`）→ 提示用户本地批准 → `implementer`（Sol）→ `code_reviewer`（Astra） |
| **标准模式** | 跨模块改动、状态机/存储变更、安全或权限边界调整 | 先派 `design_reviewer`（Astra）只读审设计 → 主 AGY 吸收定稿（写明 `Closed Decisions`）→ 用户本地批准 → `implementer` → `code_reviewer` |
| **深度会审（按需）** | 改公开 API、跨 3+ 模块、高危并发架构，或用户明确要求第二意见 | 在定稿前单轮只读派发 `independent_reviewer`（默认 `claude-opus-5-5-high`，需本地 `allow_agy_subagent = true` 且工作树通过 AGY 预检）。未启用或执行失败（含限流/额度不足）时，自动回退主 AGY + Codex Astra 双审 |

## 3. 定稿批准与文件白名单

- 展示当前定稿标题、版本号、约束范围摘要与 `allowed_paths`（如有），请用户在独立本地终端核对。所有本地管理命令都使用 MCP 注册时指定的同一个受保护 `agent-gateway` 绝对路径。仅当 Gateway 项目与虚拟环境均位于对 Agent 不可写的受保护目录时，才可用 `uv run agent-gateway`。将命令中的大写占位符换成实际值。
  ```sh
  /path/to/protected/bin/agent-gateway show-spec BATCH_ID
  /path/to/protected/bin/agent-gateway approve BATCH_ID SPEC_VERSION
  ```
- 批准完成后，通过 `get_batch(batch_id)` 核实最新范围已获批准，再派发 `implementer`。
- 写回合结束后检查返回结果的 `drift`：若包含 `out_of_scope`（超出 `allowed_paths` 的改动）或 `overlap`（与用户原有未提交改动重叠），第一时间告知用户，视情况续接 `implementer` 收敛或交由 `code_reviewer` 重点核对，**不擅自回滚用户文件**。

## 4. 推理强度与 `fast` 提速策略

- 批次建立时从本地 `config.toml` 初始化 `effort`。每次派发采用当前部署配置的默认 `service_tier`，单轮显式值优先。
- 单轮调整推理强度用 `run_role(..., effort=...)`，调整整个批次用 `set_role_effort`。
- **Codex `fast` 提速（`service_tier="fast"`）消耗双倍额度**：
  - 默认沿用角色配置，不擅自全局开启；
  - 仅在用户明确要求加速，或长任务前经用户确认时传入 `service_tier="fast"`；
  - 若遇限流（429）或配额不足，提示用户并改用 `service_tier="default"` 重试。

## 5. 代码复审与停机线

- 派发 `code_reviewer` 时，Gateway 自动附上批次累计 Git 差异、最近开发报告、人工接手差异与 `out_of_scope` 警告，并要求尊重定稿中的 `Closed Decisions`。
- **外部审查意见当待证线索**：主 AGY 汇总前先核实触发路径与实际影响；吸收真实正确性、并发、安全与未兑现验收缺陷（续接原 `implementer` 修复后再定向复查），过滤凑数 P2/P3 风格建议。
- **收敛停机线**：默认最多定向复核一轮；若修复引入新的设计取舍，回到定稿步骤更新 `spec` 并重新批准。

## 6. 长任务续等、取消与异常处理

- `run_role` 使用稳定 `request_id`。返回 `status == "running"` 时，立即用返回的 `next_cursor` 调用 `wait_run(run_id, after_cursor)` 续等；首次回复丢失时原样重放同一 `run_role` 附着原运行。
- 长任务静默时直接向用户说明事实，可提示另开终端用已注册的受保护 `agent-gateway` 执行 `watch BATCH_ID`。
- 用户按 `Esc` 中断回合后若改变意图，先定位旧运行并调 `cancel_run(run_id)`，确认进入终态后再继续。出现 `needs_reconciliation` 时停止派发，待用户在本地终端核实现场并用已注册的受保护 `agent-gateway` 执行 `resolve RUN_ID`。
