# 个人文摘库规范与脚本说明

个人文摘库是作者的长期内容资产，与 `getrich-skills` 仓库本身解耦（个人文摘不存放在 Skill 分发目录中），建议建在 Obsidian Vault 的**专用子目录**下（例如 `~/Obsidian/Notes/文摘库`），避免与已有 Vault 根目录的 `INDEX.md` 或 `README.md` 冲突。

## 路径解析优先级

`scripts/digest.py` 按以下顺序确定文摘库目录：

1. 命令行参数 `--dir <path>`
2. 环境变量 `GR_DIGEST_DIR`
3. 配置文件 `~/.config/gr-content-review/config.json` 中的 `digest_dir`（可通过 `digest.py config set-dir <path>` 写入；支持 `--config` 或 `GR_CONTENT_REVIEW_CONFIG` 覆盖配置文件位置）

三者均未配置时，脚本返回退出码 `2` 并提示配置方式，不会静默写入当前仓库。

## 目录结构与文件格式

```text
<digest_dir>/
├── README.md              # 目录说明与字段约定
├── INDEX.md               # 自动生成的总览表（Obsidian 可直接点击跳转）
└── entries/
    └── dq-20261207-001.md # 单条金句 / 文摘 / 概念卡（唯一真相源）
```

单条文件采用标准 Markdown + YAML frontmatter：

```markdown
---
id: dq-20261207-001
kind: quote
attribution: self
author: 本人
source_title: 稿件标题
source_ref: drafts/example.md
tags:
  - 写作
  - 判断
concepts:
  - 核心被稀释
scenarios:
  - 开头立论
created_at: 2026-12-07
reuse_count: 0
last_used_at: ""
fingerprint: 0123456789abcdef
---

> 原文内容（逐字保留，不改写）

## 摘录理由

为什么值得留存、表达亮点或适用前提。

## 复用记录

<!-- 确认在稿件中使用后，通过 digest.py mark-used 记录 -->
```

### 关键约束

- **索引与手工编辑保护**：
  - `init`、`add`、`mark-used` 与 `rebuild-index` 只刷新带本工具标记（`<!-- gr-content-review:digest-index -->`）的 `INDEX.md`；若目标目录已存在手写或非本工具生成的 `INDEX.md`，脚本直接拒绝覆盖并退出（不创建半成品目录），保护原有 Vault 首页。
  - `mark-used` 仅原地更新 `reuse_count`、`last_used_at` 与 `## 复用记录` 小节，逐字保留你在 Obsidian 中添加的自定义属性（如 `aliases`）、零缩进列表与自定义正文小节（如 `## 我的批注`）。
  - 写命令通过库级文件锁（`.digest.lock`）串行化，避免并发 `add` 或 `mark-used` 互相覆盖；若卡片已写入但刷新 `INDEX.md` 失败，错误结果会标明已完成步骤并提示运行 `rebuild-index`，避免重复执行造成重复累计。
- **路径与改名安全**：
  - 校验 `entries/` 及卡片文件的真实路径位于文摘库目录内，拒绝越界符号链接。
  - 若在 Obsidian 中手工重命名了卡片文件，`INDEX.md`、`get`、`mark-used` 仍能按 `frontmatter.id` 定位并附带文件名不一致提醒。
- **真相源单一**：手工在 Obsidian 中编辑 `entries/*.md` 后，运行 `rebuild-index` 即可无损刷新 `INDEX.md`。
- **归属严格区分**：
  - `attribution` 仅限 `self`（本人原创）或 `external`（外部引用）。外部引用入库必须同时提供真实原作者（`--author` 不能留空或填「本人」「我」「self」）以及至少一项可追溯出处（`--source-title` 或 `--source-ref`）。
  - 若手工编辑导致 `attribution` 缺失、非法，或外部引用缺少原作者/出处，读取时标为 `unverified`（待确认）并暂停参与 `search` 推荐，同时在结果中返回 `skipped_unverified` 提醒人工修复。
- **去重机制**：
  - 精确去重：按当前正文实时计算指纹（不再依赖可能过期的旧 `fingerprint`），保留比较与数值语义符号（`< > = + - * / % . ≠ ≤ ≥ ≈`），防止含义相反的概念卡（如 `收益 > 0` 与 `收益 < 0`）碰撞；重复时拦截并返回退出码 `1`。
  - 近似去重：综合字符 2-gram Jaccard 与序列相似度（阈值 `0.78`，保留比较符号）提示已有相近条目并返回退出码 `1`；确需保留为独立条目时可显式加 `--allow-near-dup`。
- **多稿件复用标识**：`--target` 与 `--exclude-target` 建议优先传入稳定的稿件相对路径（如 `drafts/post.md`），无路径时传统一标题；标题中的 `|` 在落盘时自动可逆转义为 `\|`，检索排除时保持一致匹配。

## 常用命令

以下命令中 `$SKILL` 代表 `gr-content-review` 的绝对路径。所有命令均支持 `--json` 输出。

```bash
# 1. 设置默认文摘库目录并初始化（例如放在 Obsidian Vault 下）
python3 "$SKILL/scripts/digest.py" config set-dir "~/Obsidian/Notes/文摘库"
python3 "$SKILL/scripts/digest.py" init

# 2. 查看当前配置与状态
python3 "$SKILL/scripts/digest.py" config show
python3 "$SKILL/scripts/digest.py" stats

# 3. 入库一条金句（长文本或含特殊引号时建议用 --text-file - 从 stdin 传入）
python3 "$SKILL/scripts/digest.py" add \
  --text-file - \
  --kind quote \
  --attribution self \
  --source-title "稿件标题" \
  --source-ref "drafts/post.md" \
  --tags "写作,方法论" \
  --concepts "复利" \
  --scenarios "结尾收束" \
  --why "一句讲清长期积累的前提，适合收尾定调" <<'EOF'
这里粘贴逐字金句原文。
EOF

# 4. 评审新稿前检索可复用文摘（--exclude-target 优先传稿件相对路径，排除本篇已用或同源条目）
python3 "$SKILL/scripts/digest.py" search \
  --query "核心判断或关键词" \
  --tags "写作" \
  --concepts "复利" \
  --exclude-target "drafts/new-post.md" \
  --limit 3 \
  --json

# 5. 作者确认在新稿中复用某条文摘后，记录复用历史（--target 优先传同一稳定路径）
python3 "$SKILL/scripts/digest.py" mark-used dq-20261207-001 \
  --target "drafts/new-post.md" \
  --note "第二小节用于强化判断"

# 6. 手工编辑 entries/*.md 后重建总览索引
python3 "$SKILL/scripts/digest.py" rebuild-index
```

## 退出码与 JSON 字段

- `0`：执行成功
- `1`：精确重复或近似重复被拦截（`--json` 中包含 `duplicate_type` 与已有条目 ID）
- `2`：参数错误、未配置目录、文摘库未初始化、手写索引冲突、文件读写/编码错误或归属校验失败（`--json` 下始终输出合法 JSON 错误对象；若卡片已落盘但索引刷新失败，会附带 `completed_steps` 与 `recovery: "rebuild-index"`）

`search --json` 返回 `results` 与 `skipped_unverified`（归属待确认而被暂停推荐的条目列表）；每条结果包含：

| 字段 | 说明 |
| --- | --- |
| `score` | 相关性综合分（标签/概念/场景/关键词/中文 2-gram 重合，高频或冷却期内温和降权） |
| `match_reasons` | 命中的具体标签、概念、关键词或语义片段 |
| `warnings` | 冷却期提醒（默认 30 天内已复用）与高频提醒（已复用 ≥ 3 次） |
| `citation_note` | 外部引用时的署名提醒 |
| `entry` | 条目完整元数据与正文 |
