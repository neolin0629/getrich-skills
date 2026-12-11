# getrich-skills

一套面向联网搜索、中文内容创作和 Obsidian 文档处理的 AI Skill 集合，适用于 Claude Code、Codex 等支持 Skill 的 Agent。

## 本地 Agent Gateway

仓库还提供一个独立安装的 macOS 命令行工具。你在 AGY 提需求，Astra 审核设计，AGY 汇总并展示定稿。你在本地终端批准后，Sol 开发，另一个 Astra 会话复审代码。后续修改可以续接同一批次，用 `watch` 在另一个终端查看进度。[安装与使用](skills/gr-agent-gateway/README.md) · [AGY 工作流](skills/gr-agent-gateway/AGY.md) · [真机验收记录](skills/gr-agent-gateway/scripts/PROBES.md)

## 安装 Skill

将全部 Skill 全局安装到 Claude Code 和 Codex：

```bash
npx skills add neolin0629/getrich-skills -a claude-code -a codex -g -y
```

只安装其中一个 Skill，用 `--skill` 指定名称：

```bash
npx skills add neolin0629/getrich-skills --skill gr-search -a claude-code -g -y
```

全局安装的文件位于 `~/.agents/skills/<skill-name>/`，再链接到各 Agent 的 Skill 目录。用 `npx skills list -g` 可以查看实际路径。安装完成后，重启对应的 AI 客户端。

后续更新或卸载：

```bash
npx skills update -g
npx skills remove -g --skill gr-search
```

如果只想试用、不安装，可以用 `npx skills use neolin0629/getrich-skills@gr-search` 生成一段使用该 Skill 的提示词。

## Skill 一览

| Skill | 功能 |
| --- | --- |
| `gr-search` | 同时调用豆包搜索和 Parallel（可显式加入 DeepSeek），去重融合后按字符预算选取相关段落，支持图片搜索与正文抓取 |
| `gr-chinese-typography-rules` | 检查或统一中文排版，覆盖中英文空格、标点、引号、数字、日期和金融表达，附机械自检脚本 |
| `gr-content-ai-avoid` | 保留事实与作者风格，按 6 层、39 条规则减少套话，提供脚本候选与人工复核 |
| `gr-content-review` | 按承诺、证据、概念、立场与细节、读者五问评审内容，给最多三个优先项和最小修改；提取候选金句并配合个人文摘库检索复用 |
| `gr-dispatch` | 为跨工作区的工程、投研与内容任务按风险分流，安排并行复核与人工放行 |
| `gr-ob-fix-color-tags` | 用全角括号包裹 Obsidian 笔记中的十六进制颜色代码（`#FFFFFF` → `（#FFFFFF）`），避免被识别为标签；处理前会询问目标目录 |
| `gr-ob-rm-prompts-formatter` | 批量删除 Obsidian 笔记开头的 YAML frontmatter，默认处理 `prompts/` 目录，可指定其他目录 |

安装后，可以直接描述任务，也可以显式指定 Skill 名称。例如：

```text
使用 gr-search 搜索豆包搜索的计费方式
使用 gr-chinese-typography-rules 检查这篇稿子的排版
```

`gr-chinese-typography-rules` 负责排版，`gr-content-ai-avoid` 负责表达，`gr-content-review` 负责内容；创作中文内容时可配合使用。

两个 `gr-ob-*` Skill 依赖 shell 命令批量改写文件，仅支持 macOS / Linux。`gr-ob-rm-prompts-formatter` 是破坏性操作，执行前请确认目标目录已纳入 Git 且工作区干净，或已提前备份。

## 各 Skill 的特点

### gr-search：兼顾信源覆盖和上下文预算

一次调用并行检索豆包和 Parallel：豆包补中文站点、结构化直答和行业过滤，Parallel 补英文与长尾信源。DeepSeek 可按次显式加入或替换组合，并兜底网页正文抓取。各路结果等权融合，按问题选取相关正文段落，避免大段搜索结果占满上下文。全量结果保存在本地 JSON 中，追问时可直接读取未展开的内容。跨 URL 只合并标题与正文完全一致的结果，相似页面之间的版本、条件和措辞差异都会保留，便于核对。

### gr-content-review：只评内容，修改留给作者

按承诺是否兑现、证据能否支撑结论、概念是否界定清晰且前后一致、立场与细节是否保留、读者能否读懂五个问题评审稿件。每轮最多三个优先项，每项写位置、问题、影响和最小修改，另列值得保留的表达与候选金句。配套零依赖文摘库脚本（[skills/gr-content-review/scripts/digest.py](skills/gr-content-review/scripts/digest.py)），以纯 Markdown + YAML frontmatter 在用户指定目录（可直接接入 Obsidian）沉淀金句、文摘与概念卡，支持查重入库、归属校验、按标签/概念/语句检索可复用条目与记录复用历史。本人写作的稿件只给修改方向，不替作者重写、不编造材料，也默认不未经确认写入文摘库。不打分、不预测爆款；排版、格式、去 AI 味、理论溯源和平台风险按问题转交对应 Skill。

### gr-dispatch：跨工作区分流与并行调度

在 AGY、Claude Code 或 Codex 会话中，按目标工作区的 `AGENTS.md` 处理工程开发、量化投研、论文核验和内容生产。用 `E1/E2/R1/R2/C1/C2` 指定候选流程。需要确认时，三行路由卡列出工作区、产物、并行安排、外发材料及其用途和提供方，以及首个停顿与放行条件。[工作流与配方](skills/gr-dispatch/SKILL.md)

### gr-chinese-typography-rules：统一格式时保留原意和技术内容

把中英文空格、标点、数字、日期等常见问题放进同一套检查流程，适合中英文混排的文章、技术文档和数据报告。检查结果区分格式错误、风格建议与语义疑点，原文已有的合法风格优先保留。代码、链接、公式和原文引用受保护；附带脚本定位机械问题，再结合语境复核，每处修改都有依据。

### gr-content-ai-avoid：让表达更具体，同时守住事实和作者风格

从词汇、句法、结构、内容、真实感和格式六个层次检查空泛套话与机械重复，适合文章、社交平台笔记和口播稿。事实、原意和作者风格优先：保留观点力度、限定条件与必要术语，不为增加「真实感」编造经历。39 条规则配合体裁设置、脚本候选和人工复核，只改值得改的段落，合理表达不必为了消除命中而改写。

## gr-search 配置

`gr-search` 只用 Python 标准库，无需 pip 依赖。使用前需要配置搜索源的凭据，只配置其中一个时可以用 `--source doubao` 或 `--source parallel` 单源运行。DeepSeek 是可选源，默认不参与搜索。

下面的命令假设 Skill 已全局安装；如果直接在克隆的仓库里运行，把 `GR` 改成 `skills/gr-search`。

```bash
GR=~/.agents/skills/gr-search
```

**豆包**：在[联网搜索控制台](https://console.volcengine.com/search-infinity/api-key)创建 API Key，然后**由你本人在终端**执行下面的命令写入。密钥不会回显，也不会进入命令行历史。不要把密钥发到对话里让 Agent 代填。

```bash
python3 "$GR/scripts/gr_search.py" config set-key doubao
```

**Parallel**（可选，用于补充信源和抓取网页正文）：

- 安装 CLI：`uv tool install "parallel-web-tools[cli]"`。未安装时会自动改用 HTTP 直连。
- 登录：已安装 Parallel 插件的 Claude Code 可以运行 `/parallel-cli-setup` 走 OAuth 登录；也可以在 [Parallel 控制台](https://platform.parallel.ai/home)获取 API Key，再执行 `python3 "$GR/scripts/gr_search.py" config set-key parallel`。换机器时推荐后者，免去每台机器重新登录。

**DeepSeek**（可选，第三个信源和网页正文抓取兜底）：在 [DeepSeek 开放平台](https://platform.deepseek.com/api_keys)创建 API Key，然后执行：

```bash
python3 "$GR/scripts/gr_search.py" config set-key deepseek
```

搜索默认只用豆包 + Parallel；`--source all` 加入 DeepSeek，`--source doubao,deepseek` 按次替换组合。
32 题盲评里固定预算下三源不优于两源，所以 DeepSeek 不进默认。
抓取默认由 Parallel 主抓、DeepSeek 补抓；`fetch URL --source deepseek` 可直接使用 DeepSeek，
`--source parallel` 则只用 Parallel。DeepSeek 在实测技术文档中会丢失部分链接和代码示例，暂不替换默认抓取通路。

配置完成后检查各个源是否可用：

```bash
python3 "$GR/scripts/gr_search.py" config doctor
```

配置文件位于 `~/.config/gr-search/config.json`。从旧版本升级时，已保存的旧配置会覆盖新版默认值，可以先预览再应用迁移：

```bash
python3 "$GR/scripts/gr_search.py" config migrate-defaults
python3 "$GR/scripts/gr_search.py" config migrate-defaults --apply
```

各 Skill 的具体用法和限制以对应目录内的 `SKILL.md` 为准。

## 目录结构

```text
.
├── .claude-plugin/
│   └── marketplace.json      # Skill 清单
├── docs/agent-gateway-plan.md # Gateway 原始设计与验收计划
├── skills/                   # 分发给 Agent 的 Skill 与工具
│   ├── gr-agent-gateway/     # 本地 MCP 服务、终端命令和独立测试
│   ├── gr-chinese-typography-rules/
│   ├── gr-content-ai-avoid/
│   ├── gr-content-review/
│   ├── gr-dispatch/
│   ├── gr-ob-fix-color-tags/
│   ├── gr-ob-rm-prompts-formatter/
│   └── gr-search/
├── tests/                    # 测试，不随 Skill 分发
│   ├── gr-chinese-typography-rules/
│   ├── gr-content-ai-avoid/
│   ├── gr-content-review/
│   ├── gr-dispatch/
│   └── gr-search/
└── prompts/                  # 个人提示词库，与 Skill 无关
```

## 开发与测试

各 Skill 的测试维护在根目录 `tests/` 下，与分发给 Agent 的 `skills/` 解耦。使用 `npx skills add` 安装时只会打包对应的 `skills/<skill-name>` 目录，测试代码不会进入用户的 Agent 目录。

Gateway 的测试随子项目分发，在仓库根目录执行 `uv run --directory skills/gr-agent-gateway --locked pytest -q`。

在仓库根目录运行 Skill 测试（无需安装项目依赖，由 `uv` 临时拉取 pytest）：

```bash
uv run --python "$(which python3)" --with pytest --with click pytest tests/ -q
```

带 `perf` 标记的用例断言墙钟耗时，机器负载高时可能偶发失败；可以用 `-m 'not perf'` 排除。

运行变异自检，验证测试用例能否捕获注入的缺陷（会自动排除 `perf` 用例）：

```bash
uv run --python "$(which python3)" --with pytest --with click python tests/gr-search/mutants.py
```

## 感谢

`gr-content-ai-avoid` 借鉴了：

- [lieflat-less-ai-tone](https://github.com/larashero3-dotcom/lieflat-less-ai-tone)
- [humanizer](https://github.com/blader/humanizer)
- [Humanizer-zh](https://github.com/op7418/Humanizer-zh)

`gr-chinese-typography-rules` 借鉴了：

- [document-style-guide](https://github.com/ruanyf/document-style-guide)
- [chinese-style-guide](https://github.com/RightCapitalHQ/chinese-style-guide)

## License

MIT
