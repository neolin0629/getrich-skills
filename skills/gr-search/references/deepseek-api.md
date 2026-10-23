# DeepSeek 搜索与抓取 API 参考

> 来源：DeepSeek 官方文档（`api-docs.deepseek.com/zh-cn/guides/search`、`/zh-cn/api/search`、
> `/zh-cn/api/fetch`），2026-10-23 实抓。**改动请求体之前先核对本文件，不要凭记忆写字段名。**

## 在 gr-search 里的角色

- **可选搜索源，需显式启用**：默认 `--source both` 不调用它；`--source all` 或含 `deepseek` 的组合
  才与其他源并行、等权 RRF 融合，缺密钥时报失败。2026-10-23 的 32 题盲评里，固定 15000 预算下
  三源（94.9%）不优于豆包 + Parallel（96.5%），英文文档损失最大，所以不进默认。
- **fetch 兜底**：Parallel Extract 没拿到正文的 URL（`errors[]`、整体失败、正文为空）
  改用 DeepSeek Fetch 补抓。由 `deepseek.fetch_fallback` 控制，默认开。
  `fetch --source deepseek` 可直接抓取，`--source parallel` 可禁用本次补抓；默认 `auto`。

## ⚠️ 最容易踩的坑

1. **未知字段被忽略，不报错**。和豆包一样，字段名写错会被静默丢弃并走默认值；
   Parallel 则返回 422。核对请求体用 `search --dry-run`。
2. **过滤只能写进 query**。没有站点、时间字段，只有搜索语法，而语法与关键词**共用 128 字符**。
   `build_deepseek_query` 按「时间 → 限定站点 → 屏蔽站点 → 关键词」分配，
   放不下的允许站点丢弃并告警（只收窄范围），关键词至少保留 16 字符，截断落在空白处并去掉残缺语法和不成对的引号。
   条件无法如实表达时**跳过本源并报失败**，而不是发一个放宽条件的请求：
   `--sites` 一个都放不下（否则就是全网搜索）、任一 `--block-hosts` 放不下、
   或 `--time-range` 与 `--after-date` 的交集为空。显式时间上限始终保留，包括今天及未来日期。
3. **权威度方向与豆包相反**：DeepSeek `authority` 越大越权威，豆包 `AuthInfoLevel` 1 最权威。
   官方定义 ≥3 为极权威，但实测 ≥3 占 90%，照此映射标签失去区分度，所以只把 4 映射为豆包刻度的 1（非常权威）。
4. **`date` 是 UTC**。映射时转成本地时区，与豆包（+08:00）和落盘时间戳一致，避免日期差一天。
5. **「过滤广告」不是去噪**。官方示例 `DeepSeek -广告` 是排除**含该关键词**的网页，
   不会删除页面里的广告块或导航条。正文清洗仍由 `clean_text` 和渲染层的菜单过滤负责。

## 2026-10-23 实测

本轮关闭本地缓存，固定脚本采集 32 题，每源各 32 次；抓取对照为 10 个固定 URL，
Parallel 走 HTTP 全文模式、每页上限 100000 字符。以下仅描述这一批样本，
上游缓存、调用通路及站点状态会影响耗时，不能据此保证生产 p95 或普遍内容完整率。
原始数据在 `/private/tmp/gr-search-ds-20261023-run1/`，评分流程及结果见仓库 `tests/gr-search/README.md`。

| 项 | 结论 |
| --- | --- |
| `site:a OR site:b` | 一个多站点查询的 10 条结果都在指定的两个站点内 |
| `-site:` | 一个排除查询的 10 条结果均未出现被排除域名及其子域名 |
| `after:` / `before:` | 同日窗口 `2026-10-22..2026-10-22` 返回 10 条，日期均为前一天 16:00Z（北京时间边界当天）；这验证了该样本包含边界，不是官方边界/时区保证 |
| `summary` 长度 | 320 条：p10 132、p50 671、p90 2493 字符；600～800 是典型长度而非硬上限 |
| `authority` | ≥3 为 289/320，最高档 4 为 93/320；当前显示映射是本地展示策略，不能据此证明跨源权威度等价 |
| `date` | 187/320 的结果带日期；同 URL 代表缺日期时沿用其他源日期 |
| Search 延迟 | p50 / p95：DeepSeek 0.395s / 0.545s，豆包 0.393s / 1.312s，Parallel basic 1.942s / 5.729s；32 次样本，p95 用最近秩 |
| Fetch 返回非空正文 | DeepSeek 9/10，Parallel 10/10；维基样本 DeepSeek 404，不据此推断整个域名被拒绝 |
| Fetch 延迟 | 成功样本中位数 DeepSeek 7.80s、Parallel 1.84s；范围分别 0.19～18.10s、1.12～34.54s |
| Fetch 正文 | 9 个 DeepSeek 成功页均无 Markdown 链接；MDN Promise.all 页 5230 字符，Parallel 21249，多个代码示例在前者缺失。火山四页均返回内容，不等于已证实执行 JS |
| `need_content=true` | 两个定向查询均返回非空正文，但 MDN 英文结果仍未包含 Promise.all 代码示例；不能把该字段视为原始网页的无损全文 |

## 通用

| 项 | Search | Fetch |
| --- | --- | --- |
| URL | `POST https://api.deepseek.com/v1/tools/search` | `POST https://api.deepseek.com/v1/tools/fetch` |
| 鉴权 | `Authorization: Bearer <API_KEY>` | 同左 |
| 账号级 QPS | 100 | 25，另有**按目标域名**的限流 |
| 价格 | 5 元 / 千次成功请求 | 5 元 / 千次成功请求 |

只有 HTTP 200 且有实际结果的请求计费（Search 的 `results` 非空、Fetch 返回了正文），
`count` 不影响单价。通过 DeepSeek Harness、Claude Code、Codex 的**服务端工具调用**
在北京时间 2026-11-01 前不计费。本 skill 直接调 API，成本按上表估算。

## Search 请求

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `query` | string | 是 | 1~128 个 Unicode 字符，不能全为空白，支持搜索语法 |
| `count` | integer | 否 | 1~50，默认 10 |
| `ori_question` | string \| null | 否 | 1~128 字符，触发搜索的原始问题，用于理解意图 |
| `localization` | string | 否 | 用于本地化排序的 **IP 地址**。本 skill 不发 |
| `need_content` | boolean | 否 | 默认 false；false 时 `content` 恒为空串 |

gr-search 的取值：`query` = `--q`（缺省用位置参数）+ 过滤语法；`ori_question` = 位置参数，
与 `query` 相同时不发；`need_content` 来自配置 `deepseek.need_content`（默认 false）。

### 搜索语法

| 语法 | 作用 | gr-search 映射 |
| --- | --- | --- |
| `site:a OR site:b` | 限定站点 | `--sites` |
| `-site:x` | 排除站点 | `--block-hosts` |
| `after:YYYY[-MM-DD]` / `before:` | 发布日期下限 / 上限 | `--time-range` 与 `--after-date` 取交集 |
| `lang:zh,en` | 限定语言 | 未映射 |
| `-词` / `-"短语"` / `"短语"` | 排除词、排除短语、精确匹配 | 可直接写在 `--q` 里 |

`--time-range` 的相对区间按天数换算：OneDay=1、OneWeek=7、OneMonth=30、OneYear=365。
区间写法 `A..B` 映射成 `after:A before:B`。官方未说明边界是否包含当天；本轮样本见上表。

## Search 响应

顶层只有 `results`（数组，无匹配时为空）。每项：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `rerank_score` | number | 0~3，≥1.5 为优质。刻度与豆包 `RankScore`(0~1) 不同，**不写入** `Doc.rank_score` |
| `title` / `url` | string | |
| `snippet` | string | 100~200 字，适合前端展示 |
| `summary` | string | 官方称通常 600~800 字、适合模型阅读；本轮中位 671 字符，p90 为 2493 |
| `content` | string | 整页正文；未请求或缺失时为空串 |
| `site_name` / `site_icon` | string \| null | |
| `date` | string \| null | UTC，RFC 3339 |
| `authority` | integer | -1~4，-1 未知，官方定义 ≥3 为极权威；gr-search 只映射 4 |

> **正文字段优先级**：`content` → `summary` → `snippet`。默认不请求 `content`，所以实际用的是 `summary`。
> 打开 `need_content` 后整页正文通常最长，合并同 URL 时会成为代表正文。

## Fetch

请求只有一个字段 `url`：≤8192 字符，必须是带 host 的 HTTP/HTTPS 地址，不能含用户名或密码。
**一次只抓一个 URL**，`deepseek_fetch` 以 4 个并发逐个调用。默认先用 Parallel Extract（超时参数 60 秒）。
整次抓取设 100 秒调度预算：DeepSeek 不重试，请求超时参数压到剩余时间内，
到点仍未开始的 URL 记为「未尝试」。urllib 的 timeout 限制单次 socket 阻塞，并非严格总墙钟上限；
持续慢速响应可能超出预算，外部执行器仍应设置命令超时。单个 URL 的异常只算该 URL 失败。

响应 `{title, content}`，`content` 为 Markdown 正文。官方未说明是否执行 JavaScript、
是否去除导航，也未规定正文最大长度。补抓页没有按目标摘录，`--objective` 存在时由
`render.select_passages` 本地选段，否则从页首截断。

## 错误

错误体兼容 OpenAI：`{"error": {"message", "type", "param": null, "code"}}`。

| HTTP | 含义 | gr-search 处理 |
| --- | --- | --- |
| 400 | 请求头或请求体不合法 | 不重试 |
| 401 | API Key 缺失或无效 | 不重试，提示 `config doctor` |
| 402 | 余额不足 | 不重试，提示充值 |
| 403 | Fetch 被安全策略拒绝 | 记为补抓失败 |
| 404 | Fetch 无可用正文 | 记为补抓失败 |
| 408 / 429 / 500 / 502 / 503 / 504 | 超时、限流、服务端错误 | Search 退避后重试一次（429 等 1.5 秒）；Fetch 兜底不重试 |
| 网络错误 | 连接重置、拒绝 | Search 重试一次。DNS、证书错误和读超时不重试：读超时的 POST 可能已在服务端成功，重试会多计费 |
| 413 | 请求体过大 | 不重试 |
