# Changelog

本仓库采用双层语义化版本（SemVer）：

- **单 Skill 版本**：写在各 `skills/<skill>/SKILL.md` frontmatter 的顶层 `version` 字段中，各 Skill 独立递增（`BREAKING CHANGE` 升 Major、`feat` 升 Minor、`fix`/`docs`/`refactor` 升 Patch），无改动不陪跑。
- **仓库聚合版本**：写在 `.claude-plugin/marketplace.json` 的 `metadata.version` 中，记录整仓里程碑发布。

## [1.0.0] - 2026-12-17

统一全仓库 8 个 Skill 的顶层 `version` 字段与聚合清单版本（`marketplace.json` `0.1.0` → `1.0.0`）。

### 当前各 Skill 版本

| Skill | 版本 | 本次变更摘要 |
| --- | --- | --- |
| `gr-agent-gateway` | `1.0.0` | 支持 `fast` 加速、受控 Opus 独立复核、`allowed_paths` 越界检测；全角色默认对齐 Astra 6.3 并重跑 AGY 1.5.30 探针；同步 `pyproject.toml` 与 `uv.lock` 至 `1.0.0` |
| `gr-content-review` | `1.1.0` | 新增概念检查、候选金句提取与复用、零依赖个人文摘库 `scripts/digest.py` 及对应验收测试 |
| `gr-dispatch` | `1.0.1` | 新增跨工作区 E1/E2/R1/R2/C1/C2 调度与并行配方；E2 二审对齐 Astra 6.3；明确指定工作流与目标时免路由卡直启 |
| `gr-search` | `1.3.1` | 从 `1.3.0` 升级：拆分 `references/usage.md` 精简入口说明，消除时效测试日期依赖；`version` 迁至 frontmatter 顶层 |
| `gr-content-ai-avoid` | `1.3.1` | 重写重叠匹配去重与词表降误报（`patterns.json` 1.3），拆出 `references/script.md`，收紧触发条件（仅明确要求或渠道规则要求时触发） |
| `gr-ob-rm-prompts-formatter` | `1.0.1` | 优化触发描述，已明确目标目录时直接预览后再确认删除 |
| `gr-chinese-typography-rules` | `1.2.1` | 版本号保持 `1.2.1`，`version` 字段由 `metadata.version` 统一迁至 frontmatter 顶层 |
| `gr-ob-fix-color-tags` | `1.0.0` | 补齐基线版本号 `1.0.0` |
