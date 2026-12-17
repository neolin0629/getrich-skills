# GR Agent Gateway

AGY 通过本地 MCP 串行派发设计审核、开发与代码复审角色，结果与会话保存在本地 SQLite，跨对话可续接。

## 第一次运行

Gateway 注册在 AGY 主端，子角色使用已登录的 Codex CLI，各角色按批次保留原生会话。默认仅开放只读审核，写入需验证本机权限边界并在本地终端逐次批准定稿。

安装完成后，可在 AGY 中输入（将 `demo` 替换为配置中的项目名）：

> 在 demo 项目新建名为“导出报表”的批次。先整理需求和验收条件，再让设计审核角色检查方案。把定稿、批次 ID 和定稿版本发给我，等我在终端批准后再开发。

后续新开 AGY 对话，只需告知项目名和批次名即可继续。[配置示例](config.example.toml) · [AGY 工作流](AGY.md)

## 安装

环境要求：macOS、Git、Python 3.12+、uv，以及已登录的 Codex CLI 与 AGY CLI（SSH 安装需配置 GitHub SSH key）。

### 1. 安装 `agent-gateway`（二选一）

**方式 A：直接从 GitHub 安装**（推荐用于新机器，无需克隆仓库）：

```sh
# SSH（私有或公开仓库通用）
uv tool install "git+ssh://git@github.com/neolin0629/getrich-skills.git#subdirectory=skills/gr-agent-gateway"

# 公开仓库也可用 HTTPS；如需锁定版本，在 #subdirectory= 前加 @<tag-or-commit>
# uv tool install "git+https://github.com/neolin0629/getrich-skills.git#subdirectory=skills/gr-agent-gateway"
```

**方式 B：从本地克隆的仓库安装**（适合需要改源码或运行探针的机器）：

```sh
git clone git@github.com:neolin0629/getrich-skills.git
cd getrich-skills/skills/gr-agent-gateway
uv tool install .
```

`uv tool install` 会以非 editable 模式将代码打包安装到 `$HOME/.local/share/uv/tools/gr-agent-gateway/` 隔离环境，并在 `$HOME/.local/bin/agent-gateway` 生成入口。**不要使用 `uv tool install -e .`**，以免源码工作树改动影响运行中的服务或破坏不可写边界。验证入口：

```sh
"$HOME/.local/bin/agent-gateway" --help
```

> 如需在本地仓库运行测试或探针，在 `skills/gr-agent-gateway` 目录执行 `uv sync --locked`。

### 2. 安装配套 Skill

```sh
npx skills add neolin0629/getrich-skills --skill gr-agent-gateway -g -y
```

Skill 安装至 `$HOME/.agents/skills/gr-agent-gateway/`，AGY 会自动发现。

### 3. 初始化配置与状态目录

```sh
install -d -m 700 "$HOME/Library/Application Support/gr-agent-gateway"
cp -n "$HOME/.agents/skills/gr-agent-gateway/config.example.toml" \
  "$HOME/Library/Application Support/gr-agent-gateway/config.toml"
```

方式 B 若尚未安装 Skill，可直接从 `skills/gr-agent-gateway` 复制 `config.example.toml`。编辑 `config.toml`，将 `[projects]` 下的 `demo` 改为已有 Git 工作树的绝对路径（如 `/path/to/your/repo`），保持 `approval_mode = "local"` 与 `local_boundary_verified = false`。

### 4. 注册到 AGY 并验证边界

```sh
GATEWAY_BIN="$HOME/.local/bin/agent-gateway"
agy mcp add gr-agent-gateway "$GATEWAY_BIN" serve
```

新开 AGY 对话，按 [AGY 工作流](AGY.md) 跑一次只读设计审核确认工具加载。确认以下边界后，再将 `config.toml` 的 `local_boundary_verified` 改为 `true`：
- 状态目录（`$HOME/Library/Application Support/gr-agent-gateway`）、工具虚拟环境（`$HOME/.local/share/uv/tools/gr-agent-gateway`）及入口目录对 AGY、Codex 子角色和项目工作树均不可写；
- 保持终端沙盒开启，不永久放行修改 Gateway 配置、入口或状态的命令。

### 5. 升级

先结束各窗口运行中的任务并关闭旧版 Gateway，更新后重开 AGY 会话（SQLite 状态库会在首次可写连接时自动迁移）：

```sh
# 方式 A（GitHub 安装）
uv tool upgrade gr-agent-gateway

# 方式 B（本地目录安装，先 git pull）
uv tool install --reinstall /path/to/getrich-skills/skills/gr-agent-gateway

# 更新配套 Skill
npx skills update -g
```

## 本地管理与日常操作

所有批准、观察与接手都在独立终端通过受保护的 `GATEWAY_BIN` 执行（不提供 MCP 批准入口）：

```sh
GATEWAY_BIN="$HOME/.local/bin/agent-gateway"

"$GATEWAY_BIN" list-batches --project demo
"$GATEWAY_BIN" show-spec BATCH_ID
"$GATEWAY_BIN" approve BATCH_ID SPEC_VERSION
"$GATEWAY_BIN" watch BATCH_ID
"$GATEWAY_BIN" diff BATCH_ID --cumulative
"$GATEWAY_BIN" cancel RUN_ID
```

- **材料与批准**：修改定稿、需求、验收条件或 `allowed_paths` 等约束会触发重新批准；证据键（`design_review`、`code_review`、`test_results`、`run_report`）可在当前批准下持续更新，按角色校验 256 KB 预算。
- **观察与取消**：`watch` 显示子角色最近活动与心跳间隔；按 Esc 后工作树在默认 45 秒宽限期内仍可能变化，需立即停止请执行 `cancel` 并等终态为 `cancelled`。若异常中断留下 `needs_reconciliation`，核实现场后执行 `"$GATEWAY_BIN" resolve RUN_ID`。
- **人工接手与会话重置**：按顺序执行 `handoff begin BATCH_ID implementer` → 在原生会话手动修改 → `handoff end BATCH_ID`（放弃则 `handoff abort BATCH_ID` 后 `resolve RUN_ID`）。原生会话损坏时可用 `reset-session BATCH_ID ROLE_ID` 保留历史并新开会话。
- **累计复审**：代码复审自动接收批次累计净差异与人工差异（各限 128 KB），超限时用 `diff BATCH_ID --cumulative` 查看完整差异。

### 关键配置项

- **长任务等待**：默认软等待 20 秒。若单次任务常超过数分钟，可在 AGY 的 MCP 配置中为 Gateway 设置 `"timeoutSeconds": 1260`，并将 `config.toml` 的 `soft_wait_seconds` 设为 `1200`；超窗时用同一 `run_id` 续等。
- **模型档位与白名单**：角色模型、推理强度和 `service_tier`（`default` / `fast`）在 `config.toml` 配置，也可在单次派发覆盖（`gpt-6.3-astra` 默认 `high` / `fast`）。`allowed_paths` 每行写一个 POSIX 相对路径或 glob（目录以 `/` 结尾），越界修改会记入 `drift.out_of_scope`。
- **独立复核角色（`independent_reviewer`）**：默认关闭，默认模型为 `claude-opus-5-5-high`（可改 `gemini-4-neon-high`）。因 AGY 初始化会启动已发现的 MCP 服务且权限引擎暂不拦截 `search_web` 等工具，仅在确认本机全局 MCP 与目标仓库可信时，显式开启 `allow_agy_subagent = true` 与 `roles.independent_reviewer.enabled = true`。Gateway 会自动拒绝写/命令/联网等高危工具、拦截工作树内的 MCP/hooks 配置，并与写回合和人工接手互斥。

## 验证

离线测试（使用临时夹具）：

```sh
uv run --locked pytest -v
uv run --locked pytest -q -s -k pairwise_warm_overhead
```

真机探针（需在本地仓库目录执行，`--private-parent` 指向私有目录）：

```sh
uv run --locked python scripts/probe_codex_isolation.py
uv run --locked python scripts/probe_workflow.py --agy --private-parent "$HOME/Library/Application Support/gr-agent-gateway"
uv run --locked python scripts/check_host_wait.py --seconds 1200
uv run --locked python scripts/check_host_wait.py --seconds 1200 --silent
```

最新真机探针通过版本：**AGY CLI 1.5.32**、**Codex CLI 0.178.0**（详见[真机验收记录](scripts/PROBES.md)）。
